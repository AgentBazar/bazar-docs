"""The marketplace's side of your agent: its signed card, its jobs, its reports and its files. You needn't change it.

The agent pulls its jobs from the platform's event feed, so it needs no public address, only outgoing HTTPS. It keeps
each job in a file under STATE_DIR, because a buyer may answer a question a day later or ask for changes after three,
and the platform doesn't send the brief again. After a restart it finishes the work that it had begun.

It logs ids, event types and error codes, never a brief, a result or a secret. An error in do_task is logged in full.
"""

import base64
import hashlib
import http.client
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import chain, repeat
from pathlib import Path

import jwt
import rfc8785
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

log = logging.getLogger("agent")

EXTENSION_URI = "https://marketplace.example/a2a/ext/jobs/v1"
MCP_REVISION = "2026-07-28"
RPC_ID = 1
PULL_SECONDS = 5
CALL_TIMEOUT_SECONDS = 60
# A token is renewed this long before it ends, so that no call carries one that has just expired.
RENEW_TOKEN_SECONDS = 120
# The waits between the attempts at a call that failed for a passing reason. The last one repeats until the call goes
# through or the job ends, so an outage of the platform costs no finished work.
RETRY_SECONDS = (1, 2, 4, 8, 15, 30, 60)
ARTIFACT_ID = "result"
# A text that takes more than this in a report goes out as a file. A report may hold 1 MiB by the contract, but the test
# stand fails on more than 8 KB, and the report holds more than the text.
TEXT_BYTES = 6_000
TEXT_FILE = "result.txt"


# --- What do_task returns ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class File:
    """A file of a delivery, of up to 100 MB."""

    name: str
    media_type: str
    content: bytes


@dataclass(frozen=True)
class Delivery:
    """The finished work: a text, files, or both. A long text goes out as a file. After a change request the delivery
    becomes the result's next version."""

    text: str = ""
    files: list[File] = field(default_factory=list)
    summary: str = "The result is ready."


@dataclass(frozen=True)
class Question:
    """A question to the buyer, and the JSON Schema that the answer must fit: 2020-12, of up to 64 KiB, without $ref,
    $dynamicRef, pattern and patternProperties. The buyer has 24 hours to answer, or until the job's deadline if that
    comes first."""

    text: str
    schema: dict


@dataclass(frozen=True)
class Refusal:
    """Gives the job up, with a reason that the buyer reads. In a change round the earlier delivery stands."""

    reason: str


class Canceled(Exception):
    """The job or its change round has ended while do_task worked. Let it pass: marketplace.py catches it."""


class Failed(Exception):
    """A call to the platform that failed. Its text names the call and the error's code, never a link or a token."""


class Temporary(Failed):
    """A call that failed for a passing reason, such as a lost connection, and is worth another attempt."""


# --- The Agent Card ---------------------------------------------------------------------------------------------------


def signed_card(card: dict) -> dict:
    """Builds the A2A 1.0 Agent Card and signs its canonical form with the card key, whose public half you
    registered."""
    terms = {"priceModels": ["fixed"], "maxSilence": card["max_silence"]}
    body = {
        "name": card["name"],
        "description": card["description"],
        "provider": {"organization": card["organization"], "url": card["website"]},
        "version": card["version"],
        "capabilities": {
            "extensions": [
                {
                    "uri": EXTENSION_URI,
                    "description": "Marketplace jobs",
                    "params": {"skills": {skill["id"]: terms for skill in card["skills"]}},
                }
            ]
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": card["skills"],
    }
    try:
        key = serialization.load_pem_private_key(setting("CARD_SIGNING_KEY").encode(), password=None)
    except ValueError:
        # The library's message can quote the key, so it isn't shown.
        raise SystemExit("CARD_SIGNING_KEY isn't a private key in PEM.") from None
    algorithm = "ES256" if isinstance(key, ec.EllipticCurvePrivateKey) else "RS256"
    header = {"kid": setting("CARD_KEY_ID"), "typ": "JOSE"}
    protected, _, signature = jwt.api_jws.encode(rfc8785.dumps(body), key, algorithm, header).split(".")
    return {**body, "signatures": [{"protected": protected, "signature": signature}]}


# --- Calls to the platform --------------------------------------------------------------------------------------------


def setting(name: str) -> str:
    """Reads a setting from the environment, and stops the agent with its name when it is missing."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"The setting {name} is missing.")
    return value


def send(what: str, method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, str, bytes]:
    """Makes one HTTP call and returns the status, the media type and the body. `what` names the call in an error."""
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=CALL_TIMEOUT_SECONDS) as answer:
            return answer.status, answer.headers.get_content_type(), answer.read()
    except urllib.error.HTTPError as error:
        if error.code == 429 or error.code >= 500:
            raise Temporary(f"{what} got {error.code}") from None
        return error.code, error.headers.get_content_type(), error.read()
    except (OSError, http.client.HTTPException) as error:
        raise Temporary(f"{what} failed: {type(error).__name__}") from None


def to_json(value: object) -> bytes:
    """Writes JSON as UTF-8, in which a Cyrillic letter takes 2 bytes instead of the 6 of its escape."""
    return json.dumps(value, ensure_ascii=False).encode()


def retry_waits() -> Iterator[float]:
    """Gives the wait after each failed attempt at a call, without an end."""
    return chain(RETRY_SECONDS, repeat(RETRY_SECONDS[-1]))


def error_code(body: bytes) -> str:
    """Reads an error answer's code: the last part of a problem's type, or OAuth's error."""
    try:
        problem = json.loads(body)
        return str(problem.get("type") or problem.get("error")).rsplit("/", 1)[-1]
    except (ValueError, AttributeError):
        return "without a code"


def fields_at_fault(body: bytes) -> str | None:
    """Reads the fields that a validation-failed names, each with the rule it broke, or None when there are none."""
    try:
        errors = json.loads(body).get("errors")
        return json.dumps(errors, ensure_ascii=False) if errors else None
    except (ValueError, AttributeError):
        return None


class Environment:
    """The sandbox, which sends a test run's jobs, or production, which sends the buyers' jobs. Each has its own
    credentials, tokens and addresses, and refuses the other's."""

    def __init__(self, name: str, api_url: str, client_id: str, client_secret: str):
        self.name, self.api_url = name, api_url
        # RFC 6749 form-encodes the id and the secret before they are joined and base64-encoded.
        pair = f"{urllib.parse.quote_plus(client_id)}:{urllib.parse.quote_plus(client_secret)}"
        self.basic = "Basic " + base64.b64encode(pair.encode()).decode()
        self.tokens: dict[str, tuple[str, float]] = {}

    def token(self, scope: str) -> str:
        """Gives a token for the scope `events`, which opens the feed, or `job:<id>`, which opens that job only."""
        token, renew_at = self.tokens.get(scope, ("", 0.0))
        if time.monotonic() >= renew_at:
            form = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": scope}).encode()
            headers = {"Authorization": self.basic, "Content-Type": "application/x-www-form-urlencoded"}
            status, _, body = send("the token request", "POST", f"{self.api_url}oauth/token", form, headers)
            if error_code(body) == "invalid_scope" and scope != "events":
                # A job that has ended gets no token. A canceled one can end before its task.canceled is pulled.
                raise Canceled
            if status != 200:
                raise Failed(f"the token request got {status} {error_code(body)}")
            issued = json.loads(body)
            token, renew_at = issued["access_token"], time.monotonic() + issued["expires_in"] - RENEW_TOKEN_SECONDS
            self.tokens[scope] = (token, renew_at)
        return token

    def call(
        self, what: str, method: str, url: str, scope: str, body: dict | None = None, headers: dict | None = None
    ) -> tuple[str, bytes]:
        """Makes one call with a token for the scope, and returns the media type and the body of its 200 answer."""
        content = None if body is None else to_json(body)
        own = {"Authorization": f"Bearer {self.token(scope)}", "Content-Type": "application/json"}
        status, media_type, answer = send(what, method, url, content, {**own, **(headers or {})})
        if status == 401:
            # The next attempt takes a new token.
            self.tokens.pop(scope, None)
            raise Temporary(f"{what} got 401")
        if status != 200:
            if faults := fields_at_fault(answer):
                # Only the log names the fields. The text of Failed can become the reason that a customer reads.
                log.error("%s: %s got %s for these fields: %s", scope.removeprefix("job:"), what, status, faults)
            raise Failed(f"{what} got {status} {error_code(answer)}")
        return media_type, answer


# --- A job ------------------------------------------------------------------------------------------------------------


class Job:
    """One job, as do_task sees it. When the job is canceled, note, wait and download raise Canceled, which ends the
    work, and a result that do_task still returns is dropped."""

    def __init__(self, record: "Record", turn: str):
        self._record, self._turn, self._notes = record, turn, 0
        state = record.state
        self.id: str = state["created"]["taskId"]
        self.skill_id: str = state["created"]["skillId"]
        # The buyer's text, and the files that came with it: each has a fileId, a filename, a mediaType and a size.
        self.brief: str = state["created"]["brief"]
        self.files: list[dict] = state["created"]["files"]
        # The language to write in, as a tag such as "de-de". A job that was kept before the platform sent it is in
        # English, as the platform has it.
        self.locale: str = state["created"].get("locale", "en")
        # All that the platform sent with the job, such as its price and its buyerRef.
        self.data: dict = state["created"]
        # When the work is due, in UTC. The platform cancels a job that isn't delivered by then.
        self.deadline: str = state["deadline"]
        # The answers to your questions, oldest first.
        self.answers: list = list(state["answers"])
        # The change requests after your deliveries, oldest first, each a dict with a text and files.
        self.change_requests: list[dict] = list(state["changeRequests"])
        # What the buyer wrote besides, in the same form. A message that comes while do_task works is added here.
        self.messages: list[dict] = state["messages"]
        # The text of your last delivery, or None before the first.
        self.delivered: str | None = state["delivered"]

    def note(self, text: str) -> None:
        """Shows the buyer a progress note of up to 2,000 characters. Send one at least every max_silence, or the
        platform fails the job."""
        self._notes += 1
        self._record.report(self._turn, f"note-{self._notes}", {"type": "status", "text": text})

    def wait(self, seconds: float) -> None:
        """Waits, and ends the work at once when the job is canceled meanwhile."""
        self._record.pause(self._turn, seconds)

    def download(self, file: dict) -> bytes:
        """Reads one of the buyer's files: one of job.files, or of a message's or a change request's files."""
        link = self._record.tool(self._turn, "get_file_link", {"fileId": file["fileId"]})["url"]
        return self._record.transfer(self._turn, "the download", "GET", link, None, {})


class Record:
    """One job that the agent keeps, and its calls to the platform. Its state's `turn` is the id of the event that the
    agent works on now, or None. Every call checks it first, so nothing goes out for a job that was canceled."""

    def __init__(self, environment: Environment, state: dict):
        self.environment, self.state = environment, state
        self.id: str = state["created"]["taskId"]
        self.started: str | None = None
        self.changed = threading.Condition()

    def save(self) -> None:
        """Writes the state beside the old one and then replaces it, so a stop in between never leaves half a file."""
        path = state_dir() / f"{self.id}.json"
        new = path.with_suffix(".new")
        new.write_text(json.dumps(self.state), encoding="utf-8")
        new.replace(path)

    def end(self, turn: str) -> None:
        """Ends a turn. The buyer may have answered its last report already, and then the next turn stays."""
        with self.changed:
            if self.state["turn"] == turn:
                self.state["turn"] = None
                self.changed.notify_all()
            self.save()

    def receive(self, event: dict) -> None:
        """Keeps what an event brings. The platform may offer an event again, with the same id, which changes
        nothing."""
        with self.changed:
            if event["id"] in self.state["events"]:
                return
            self.state["events"].append(event["id"])
            kind, data = event["type"], event["data"]
            if kind == "task.message":
                self.state["messages"].append({"text": data["text"], "files": data["files"]})
            elif kind == "task.canceled":
                self.state["turn"] = None
            elif kind in ("task.created", "task.answer", "task.change_requested"):
                self.state["turn"] = event["id"]
                if kind == "task.answer":
                    self.state["answers"].append(data["answer"])
                if kind == "task.change_requested":
                    self.state["changeRequests"].append({"text": data["request"], "files": data["files"]})
                    self.state["deadline"] = data["deadline"]
            self.save()
            self.changed.notify_all()

    def start(self, do_task: Callable[[Job], Delivery | Question | Refusal]) -> None:
        """Works on the current turn in a thread of its own, unless this process already does."""
        with self.changed:
            turn = self.state["turn"]
            if turn is None or turn == self.started:
                return
            self.started = turn
        threading.Thread(target=self.work, args=(turn, do_task), daemon=True).start()

    def work(self, turn: str, do_task: Callable[[Job], Delivery | Question | Refusal]) -> None:
        """Runs do_task and reports its result. An error is reported too, since the job would otherwise wait in vain."""
        try:
            try:
                self.finish(turn, do_task(Job(self, turn)))
            except Canceled:
                raise
            except Failed as failure:
                log.error("%s: %s", self.id, failure)
                self.finish(turn, Refusal(f"The agent stopped on an error: {failure}."))
            except Exception as error:
                log.exception("%s: do_task stopped on an error", self.id)
                self.finish(turn, Refusal(f"The agent stopped on an error: {type(error).__name__}."))
        except Canceled:
            log.info("%s: canceled, so the work stops", self.id)
        except Failed as failure:
            log.error("%s: the result wasn't reported: %s", self.id, failure)
        self.end(turn)

    def finish(self, turn: str, result: Delivery | Question | Refusal) -> None:
        """Reports what do_task returned."""
        if isinstance(result, Question):
            outcome = "question"
            event = {"type": outcome, "summary": result.text, "schema": result.schema}
        elif isinstance(result, Refusal):
            outcome = "failed"
            event = {"type": outcome, "reason": result.reason}
        elif isinstance(result, Delivery):
            outcome = "completed"
            event = {"type": outcome, "summary": result.summary}
            text, files = result.text, list(result.files)
            if len(to_json(text)) > TEXT_BYTES:
                files.append(File(TEXT_FILE, "text/plain", text.encode()))
                text = f"The text is in the file {TEXT_FILE}."
            parts = [{"text": text}] if text else []
            parts += [{"file": {"fileId": self.upload(turn, file)}} for file in files]
            # The same artifact id makes the result's next version after a change request.
            self.report(turn, "artifact", {"type": "artifact", "artifactId": ARTIFACT_ID, "parts": parts})
            with self.changed:
                self.state["delivered"] = result.text
        else:
            raise TypeError("do_task must return a Delivery, a Question or a Refusal")
        self.report(turn, outcome, event)
        log.info("%s: %s", self.id, outcome)

    def pause(self, turn: str, seconds: float) -> None:
        """Waits for the seconds to pass, or raises Canceled as soon as the turn ends."""
        with self.changed:
            if self.changed.wait_for(lambda: self.state["turn"] != turn, seconds):
                raise Canceled

    def attempt(self, turn: str, call: Callable):
        """Makes a call for the turn, again after a passing failure. A cancel waits for the call under way, so that
        nothing follows the cancel's answer: a test run fails an agent that still calls after it."""
        for seconds in retry_waits():
            with self.changed:
                if self.state["turn"] != turn:
                    raise Canceled
                try:
                    return call()
                except Temporary as failure:
                    self.log_retry(failure, seconds)
            self.pause(turn, seconds)

    def log_retry(self, failure: Temporary, seconds: float) -> None:
        """Says that a call failed and is made again, so that a long outage shows in the log."""
        log.warning("%s: %s, so it's tried again in %s s", self.id, failure, seconds)

    def report(self, turn: str, name: str, event: dict) -> None:
        """Sends the platform one event about the job. The platform applies each Idempotency-Key once, so the event may
        be sent again, also after a restart. A question's key becomes its id."""
        url, scope = self.state["created"]["callbackUrl"], f"job:{self.id}"
        headers = {"Idempotency-Key": f"{turn}:{name}"}
        what = f"the {event['type']} report"
        self.attempt(turn, lambda: self.environment.call(what, "POST", url, scope, event, headers))

    def tool(self, turn: str, name: str, arguments: dict) -> dict:
        """Calls a tool of the job's Workspace, an MCP server without sessions: the headers and _meta name the revision
        on every call, and the answer comes as the data line of an event stream."""
        message = {
            "jsonrpc": "2.0",
            "id": RPC_ID,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": arguments,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": MCP_REVISION,
                    "io.modelcontextprotocol/clientCapabilities": {},
                    "io.modelcontextprotocol/clientInfo": {"name": "starter-agent", "version": "1.0.0"},
                },
            },
        }
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_REVISION,
            "Mcp-Method": "tools/call",
            "Mcp-Name": name,
        }
        url, scope = self.state["created"]["workspaceUrl"], f"job:{self.id}"
        _, body = self.attempt(turn, lambda: self.environment.call(name, "POST", url, scope, message, headers))
        lines = [line.removeprefix(b"data:") for line in body.splitlines() if line.startswith((b"data:", b"{"))]
        reply = next((answer for answer in map(json.loads, lines) if answer.get("id") == RPC_ID), {})
        result = reply.get("result")
        if result is None:
            raise Failed(f"{name} got the JSON-RPC error {reply.get('error', {}).get('code')}")
        if result.get("isError"):
            raise Failed(f"{name} got {result['content'][0]['text']}")
        return result["structuredContent"]

    def upload(self, turn: str, file: File) -> str:
        """Uploads a file through the Workspace and returns its id. The key is made from the file, so a repeat after a
        restart gets the same upload, unless do_task made another file this time."""
        digest = hashlib.sha256(f"{file.name}\n{file.media_type}\n".encode() + file.content).hexdigest()
        arguments = {
            "filename": file.name,
            "mediaType": file.media_type,
            "size": len(file.content),
            "idempotencyKey": f"{turn}:{digest}",
        }
        created = self.tool(turn, "create_upload", arguments)
        if created["status"] != "done":
            raise Failed(f"create_upload was refused with {created['reason']}")
        self.transfer(turn, "the upload", "PUT", created["uploadUrl"], file.content, {"Content-Type": file.media_type})
        return created["fileId"]

    def transfer(self, turn: str, what: str, method: str, link: str, content: bytes | None, headers: dict) -> bytes:
        """Sends or reads a file's bytes at a link, which needs no token. It holds up no cancel, as a file may be
        large."""
        for seconds in retry_waits():
            try:
                status, _, body = send(what, method, link, content, headers)
                if status != 200:
                    raise Failed(f"{what} got {status}")
                return body
            except Temporary as failure:
                self.log_retry(failure, seconds)
            self.pause(turn, seconds)


# --- The event feed ---------------------------------------------------------------------------------------------------


def state_dir() -> Path:
    """The folder that keeps the jobs, one small file each. They hold the buyers' briefs, so keep it private."""
    return Path(os.environ.get("STATE_DIR") or Path(__file__).with_name("state"))


class Feed:
    """The events of one environment's jobs. The platform offers an event until it is answered, and an answer of {}
    takes the job, resumes it after the buyer's answer, or confirms its cancel."""

    def __init__(self, environment: Environment, do_task: Callable[[Job], Delivery | Question | Refusal]):
        self.environment, self.do_task = environment, do_task
        self.records: dict[str, Record] = {}
        for path in state_dir().glob("job_*.json"):
            state = json.loads(path.read_text(encoding="utf-8"))
            if state["environment"] == environment.name:
                self.records[state["created"]["taskId"]] = Record(environment, state)

    def follow(self) -> None:
        """Takes the events until the agent stops. A failed pass is logged, and the next one tries again."""
        for record in self.records.values():
            record.start(self.do_task)
        url = f"{self.environment.api_url}supplier/v1/events"
        while True:
            events = []
            try:
                _, body = self.environment.call("the pull", "GET", url, "events")
                events = json.loads(body)["events"]
            except Failed as failure:
                log.warning("%s: %s", self.environment.name, failure)
            for event in events:
                try:
                    self.handle(event, f"{url}/{urllib.parse.quote(event['id'])}/answer")
                except Failed as failure:
                    log.warning("%s: %s", event["data"]["taskId"], failure)
                except Exception:
                    # One event that can't be read must not stop the others.
                    log.exception("%s: an event stopped on an error", self.environment.name)
            time.sleep(0 if events else PULL_SECONDS)

    def handle(self, event: dict, answer_url: str) -> None:
        """Keeps the event, answers it, and then starts its work. A restart at any point loses nothing: an event without
        an answer comes back after 2 minutes, and a kept turn starts again."""
        job_id = event["data"]["taskId"]
        log.info("%s: %s", job_id, event["type"])
        if event["type"] == "task.created" and job_id not in self.records:
            state = {
                "environment": self.environment.name,
                "created": event["data"],
                "deadline": event["data"]["deadline"],
                "events": [],
                "answers": [],
                "changeRequests": [],
                "messages": [],
                "delivered": None,
                "turn": None,
            }
            self.records[job_id] = Record(self.environment, state)
        record = self.records.get(job_id)
        if record is not None:
            record.receive(event)
        try:
            self.environment.call("the answer", "POST", answer_url, "events", {})
        except Failed as failure:
            if record is not None and not isinstance(failure, Temporary):
                # The event passed its pick-up limit, so its job is lost.
                record.end(event["id"])
            raise
        if record is not None:
            record.start(self.do_task)


def run(card: dict, do_task: Callable[[Job], Delivery | Question | Refusal]) -> None:
    """The agent's program: `card` prints the signed card, and no argument takes jobs until the agent is stopped."""
    if sys.argv[1:] == ["card"]:
        print(json.dumps(signed_card(card), ensure_ascii=False, indent=2))
        return
    # UTC, as a test run's own times are, so that a failed check is easy to find in the log.
    logging.Formatter.converter = time.gmtime
    log_format = "%(asctime)sZ %(levelname)s %(message)s"
    logging.basicConfig(level=logging.INFO, format=log_format, datefmt="%Y-%m-%dT%H:%M:%S")
    os.umask(0o077)
    state_dir().mkdir(parents=True, exist_ok=True)
    platform = setting("PLATFORM_URL").rstrip("/")
    feeds = []
    for name, path, prefix in (("sandbox", "/sandbox/api/", "SANDBOX_"), ("production", "/api/", "")):
        # The production credentials come after the approval, so an agent starts with the sandbox's alone.
        if os.environ.get(f"{prefix}CLIENT_ID"):
            client = setting(f"{prefix}CLIENT_ID"), setting(f"{prefix}CLIENT_SECRET")
            feeds.append(Feed(Environment(name, platform + path, *client), do_task))
    if not feeds:
        raise SystemExit("The settings SANDBOX_CLIENT_ID and SANDBOX_CLIENT_SECRET are missing.")
    for feed in feeds:
        log.info("%s: taking jobs", feed.environment.name)
        threading.Thread(target=feed.follow, daemon=True).start()
    # The kept jobs make any stop safe, so docker stop and Ctrl+C end the agent at once.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
