"""The marketplace's sample webhook agent.

It serves an Agent Card signed with the supplier's card key, takes the events that the platform posts to /webhook, and
does what each job's brief asks for by the markers that README.md lists. It reports at once in a 200 answer, or later
through callbacks with a job token, and calls the engagement's Workspace over MCP with plain HTTP. A repeated event, by
its webhook-id, gets the first answer again and nothing more. Every setting comes from the environment (README.md): a
set of production credentials, a set of sandbox credentials, or both, of which each job takes the one that its URLs
name.

By default (DELIVERY=push) the platform posts the events to /webhook. With DELIVERY=pull the agent has no webhook route
and takes the events of a feed version, a version registered without a webhook URL, from the platform's event feed
instead: it pulls them and answers each by its id, and handles each one exactly as the webhook route handles a posted
event. With DELIVERY=websocket it takes the same events over a WebSocket that it holds open to the feed, answers them
in frames on it, and handles them the same way.

It logs ids, event types, markers, and the status or error code of a call that failed: never a token, a secret, the
brief's text, a file's name or a link.
"""

import asyncio
import base64
import hmac
import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

import jwt
import rfc8785
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.sync.client import ClientConnection, connect

log = logging.getLogger("agent")

# The marketplace extension's URI, as a2a-extension.v1.json gives it: the card lists it with each skill's parameters.
EXTENSION_URI = "https://marketplace.example/a2a/ext/jobs/v1"
SKILL_ID = "write-texts"
AGENT_VERSION = "1.0.0"
MCP_REVISION = "2026-07-28"
RPC_ID = 1
TIMESTAMP_TOLERANCE_SECONDS = 5 * 60
CALL_TIMEOUT_SECONDS = 30
# The sandbox serves its own copies of the platform's agent-facing endpoints under this path of PLATFORM_URL, and the
# platform gives a test job only URLs under the sandbox's API (design decision 12 of
# add-disputes-notices-and-publishing).
SANDBOX_PATH = "/sandbox"
API_PATH = "/api/"


# --- Settings ---------------------------------------------------------------------------------------------------------


def setting(name: str, default: str | None = None) -> str:
    """Reads a setting from the environment. A missing one stops the agent with a message that names it, and no
    message shows a setting's value."""
    value = os.environ.get(name, "").strip() or default
    if not value:
        raise SystemExit(f"The setting {name} is missing.")
    return value


def load_card_key(text: str) -> tuple[ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey, str]:
    """Reads the card key, a private JWK or PEM, and picks the JWS algorithm that the platform accepts for its type."""
    try:
        if text.startswith("{"):
            key = jwt.PyJWK(json.loads(text)).key
        else:
            key = serialization.load_pem_private_key(text.encode(), password=None)
    except (ValueError, TypeError, AttributeError, jwt.PyJWTError):
        # The libraries' messages can quote the key, so none of them is shown.
        raise SystemExit("CARD_SIGNING_KEY is neither a private JWK nor a private key in PEM.") from None
    if isinstance(key, ec.EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP256R1):
        return key, "ES256"
    if isinstance(key, rsa.RSAPrivateKey) and key.key_size >= 2048:
        return key, "RS256"
    raise SystemExit("CARD_SIGNING_KEY must be a private EC P-256 key or a private RSA key of at least 2,048 bits.")


def webhook_key(name: str, secret: str) -> bytes:
    """Reads the HMAC key: Standard Webhooks signs with the bytes that the base64 after the secret's whsec_ prefix
    decodes to, not with the secret's text."""
    prefix = "whsec_"
    if secret.startswith(prefix):
        try:
            return base64.b64decode(secret.removeprefix(prefix), validate=True)
        except ValueError:
            pass
    raise SystemExit(f"{name} must be whsec_ followed by base64.")


@dataclass(frozen=True)
class Credentials:
    """One set of the agent's credentials from the Developer Portal: production's, which real jobs take, or the
    sandbox's, which test jobs take."""

    # Where every URL that the platform gives the environment's jobs starts, and the base of its token endpoint.
    api_url: str
    client_id: str
    client_secret: str
    webhook_key: bytes


def credentials(prefix: str, api_url: str) -> Credentials | None:
    """Reads one set: the client id, the client secret and the webhook secret, whose names start with the prefix. A set
    left out whole is None, and a set given in part stops the agent with the name of a setting that it lacks."""
    names = [prefix + name for name in ("CLIENT_ID", "CLIENT_SECRET", "WEBHOOK_SECRET")]
    if not any(os.environ.get(name, "").strip() for name in names):
        return None
    client_id, client_secret, webhook_secret = (setting(name) for name in names)
    return Credentials(api_url, client_id, client_secret, webhook_key(names[2], webhook_secret))


CARD_KEY, CARD_ALGORITHM = load_card_key(setting("CARD_SIGNING_KEY"))
CARD_KEY_ID = setting("CARD_KEY_ID")
PUBLIC_URL = setting("PUBLIC_URL").rstrip("/")
PLATFORM_URL = setting("PLATFORM_URL").rstrip("/")
SANDBOX_API_URL = PLATFORM_URL + SANDBOX_PATH + API_PATH
# Before staff approve it, an agent holds only the sandbox's set, and a supplier may run one with production's only, so
# each set is optional, but the agent needs one.
PRODUCTION = credentials("", PLATFORM_URL + API_PATH)
SANDBOX = credentials("SANDBOX_", SANDBOX_API_URL)
if PRODUCTION is None and SANDBOX is None:
    raise SystemExit(
        "The settings CLIENT_ID, CLIENT_SECRET and WEBHOOK_SECRET, or SANDBOX_CLIENT_ID, SANDBOX_CLIENT_SECRET and "
        "SANDBOX_WEBHOOK_SECRET, are missing."
    )
MAX_SILENCE = setting("MAX_SILENCE", "PT1H")
PORT = int(setting("PORT", "8080"))
DELIVERIES = ("push", "pull", "websocket")
DELIVERY = setting("DELIVERY", "push")
if DELIVERY not in DELIVERIES:
    raise SystemExit(f"DELIVERY must be one of {', '.join(DELIVERIES)}.")
SOCKET_SCHEMES = {"http": "ws", "https": "wss"}
if DELIVERY == "websocket" and urllib.parse.urlsplit(PLATFORM_URL).scheme not in SOCKET_SCHEMES:
    raise SystemExit("PLATFORM_URL must start with http:// or https:// for DELIVERY=websocket.")


def pull_interval(text: str) -> float:
    """Reads PULL_INTERVAL, the seconds between two pulls, or between a socket's loss and its next try: a number above
    zero."""
    try:
        seconds = float(text)
    except ValueError:
        seconds = 0.0
    if not 0 < seconds < float("inf"):
        raise SystemExit("PULL_INTERVAL must be a number of seconds above zero.")
    return seconds


PULL_INTERVAL = pull_interval(setting("PULL_INTERVAL", "5"))


# --- The Agent Card ---------------------------------------------------------------------------------------------------


def build_card() -> dict:
    """The card of a webhook agent: no interface, push notifications or security scheme, which only A2A agents need.

    The platform checks the signature over the card's canonical form, which keeps only the members of the A2A 1.0
    AgentCard schema and drops empty values and false defaults. This card holds nothing of the kind, so its canonical
    form is plain RFC 8785 of the card, which is what sign_card signs.
    """
    return {
        "name": "Sample webhook agent",
        "description": "Writes short texts. A sample of the marketplace's webhook contract.",
        "provider": {"organization": "Sample Supplier", "url": PUBLIC_URL},
        "version": AGENT_VERSION,
        "capabilities": {
            "extensions": [
                {
                    "uri": EXTENSION_URI,
                    "description": "Marketplace jobs",
                    "params": {"skills": {SKILL_ID: {"priceModels": ["fixed"], "maxSilence": MAX_SILENCE}}},
                }
            ],
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": SKILL_ID,
                "name": "Write texts",
                "description": "Writes the texts that a brief asks for.",
                "tags": ["writing"],
            }
        ],
    }


def sign_card(card: dict) -> dict:
    """Adds a signature as A2A 1.0 section 8.4 specifies: a JWS whose payload, the card's canonical form, is left out
    of the entry. The platform finds the public key by the header's kid among the card keys that the supplier
    registered."""
    token = jwt.api_jws.encode(
        rfc8785.dumps(card),
        CARD_KEY,
        algorithm=CARD_ALGORITHM,
        headers={"kid": CARD_KEY_ID, "typ": "JOSE"},
    )
    protected, _, signature = token.split(".")
    return {**card, "signatures": [{"protected": protected, "signature": signature}]}


SIGNED_CARD = sign_card(build_card())


# --- The platform's events --------------------------------------------------------------------------------------------


def signer_of(headers, body: bytes) -> tuple[Credentials | None, str | None]:
    """Finds the set whose webhook secret signed an event, or says why the event can't be the platform's. Standard
    Webhooks: one v1 signature per valid secret over id.timestamp.body. A timestamp more than 5 minutes away is
    refused, so that a captured event can't be replayed later."""
    event_id = headers.get("webhook-id", "")
    timestamp = headers.get("webhook-timestamp", "")
    signatures = headers.get("webhook-signature", "")
    if not event_id:
        return None, "no webhook-id"
    try:
        is_recent = abs(time.time() - int(timestamp)) <= TIMESTAMP_TOLERANCE_SECONDS
    except (ValueError, OverflowError):
        return None, "no webhook-timestamp in seconds"
    if not is_recent:
        return None, "a timestamp more than 5 minutes away"
    signed = f"{event_id}.{timestamp}.".encode() + body
    # The platform signs a real job's events with the production secret, and a test job's with the sandbox's.
    for held in (PRODUCTION, SANDBOX):
        if held is not None and is_signed_with(held.webhook_key, signed, signatures):
            return held, None
    return None, "no signature that matches a secret"


def is_signed_with(key: bytes, signed: bytes, signatures: str) -> bool:
    """Tells whether one of the header's v1 signatures is the HMAC of the signed bytes with the key. During a secret's
    rotation the header holds one signature for each valid secret, and one match is enough."""
    expected = base64.b64encode(hmac.digest(key, signed, "sha256"))
    for entry in signatures.split():
        version, _, signature = entry.partition(",")
        if version == "v1" and hmac.compare_digest(signature.encode(), expected):
            return True
    return False


# --- Calls to the platform --------------------------------------------------------------------------------------------


class CallFailed(Exception):
    """A call to the platform that didn't succeed. Its text names the call and the answer's status or error code, and
    never a URL or a body, which could show a link, a token or the buyer's content, so it can be logged."""


def call(method: str, url: str, body: bytes, headers: dict[str, str]) -> tuple[int, str, bytes]:
    """Makes one HTTP call and returns the status, the media type and the body, for an error status too."""
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=CALL_TIMEOUT_SECONDS) as response:
            return response.status, response.headers.get_content_type(), response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get_content_type(), error.read()


def error_code(body: bytes, member: str) -> str:
    """Reads the code of an error answer: OAuth's error, or the last part of a problem's type."""
    try:
        return str(json.loads(body).get(member)).rsplit("/", 1)[-1]
    except (ValueError, AttributeError):
        return "and no error code"


def credentials_of(callback_url: str) -> Credentials:
    """Picks the set that a job takes by its callback URL: the sandbox's for a test job, whose URLs are the sandbox's,
    and production's for any other job. A job of a set that the agent doesn't hold ends the turn, since the other set's
    token would open no job of that environment."""
    if callback_url.startswith(SANDBOX_API_URL):
        held, environment = SANDBOX, "sandbox"
    else:
        held, environment = PRODUCTION, "production"
    if held is None:
        raise CallFailed(f"the agent holds no {environment} credentials")
    return held


def request_token(scope: str, held: Credentials) -> dict:
    """Gets a token from the token endpoint of the set's environment: client credentials by HTTP Basic, with the scope.
    Returns the endpoint's answer, whose access_token the caller keeps and never logs."""
    # RFC 6749, section 2.3.1: the id and the secret are form-encoded before they are joined and base64-encoded.
    client = f"{urllib.parse.quote_plus(held.client_id)}:{urllib.parse.quote_plus(held.client_secret)}"
    form = {"grant_type": "client_credentials", "scope": scope}
    status, _, body = call(
        "POST",
        f"{held.api_url}oauth/token",
        urllib.parse.urlencode(form).encode(),
        {
            "Authorization": "Basic " + base64.b64encode(client.encode()).decode(),
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    if status != 200:
        raise CallFailed(f"the token endpoint answered {status} {error_code(body, 'error')}")
    return json.loads(body)


def job_token(job_id: str, held: Credentials) -> str:
    """Gets a job token, with the scope job:<id>. A token lasts 15 minutes, longer than any turn of this agent, so each
    turn gets its own."""
    return request_token(f"job:{job_id}", held)["access_token"]


def post_event(callback_url: str, token: str, key: str, event: dict) -> None:
    """Posts one event as a callback. The platform applies a key once, so a retry with the same key is safe."""
    status, _, body = call(
        "POST",
        callback_url,
        json.dumps(event).encode(),
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Idempotency-Key": key},
    )
    if status != 200:
        raise CallFailed(f"the {event['type']} callback got {status} {error_code(body, 'type')}")


def call_tool(workspace_url: str, token: str, name: str, arguments: dict) -> dict:
    """Calls one Workspace tool and returns its structured result. Under MCP revision 2026-07-28 a call needs no
    handshake and no session: each request carries the revision's headers, and its _meta names the revision and the
    client."""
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
                "io.modelcontextprotocol/clientInfo": {"name": "sample-webhook-agent", "version": AGENT_VERSION},
            },
        },
    }
    status, media_type, body = call(
        "POST",
        workspace_url,
        json.dumps(message).encode(),
        {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_REVISION,
            "Mcp-Method": "tools/call",
            "Mcp-Name": name,
        },
    )
    if status != 200:
        raise CallFailed(f"the Workspace answered {name} with {status}")
    reply = rpc_reply(media_type, body)
    result = reply.get("result")
    if result is None:
        raise CallFailed(f"the Workspace answered {name} with the JSON-RPC error {reply.get('error', {}).get('code')}")
    if result.get("isError"):
        # A tool error's only text is its code, as workspace-tools.v1.json says.
        raise CallFailed(f"{name} ended in the tool error {result['content'][0]['text']}")
    return result["structuredContent"]


def rpc_reply(media_type: str, body: bytes) -> dict:
    """Finds the JSON-RPC reply in the answer: the server writes it as the data of an event in an event stream."""
    if media_type != "text/event-stream":
        return json.loads(body)
    for line in body.splitlines():
        if line.startswith(b"data:"):
            message = json.loads(line.removeprefix(b"data:"))
            if message.get("id") == RPC_ID:
                return message
    raise CallFailed("the Workspace's event stream held no reply")


def upload(upload_url: str, content: bytes, media_type: str) -> None:
    """Sends a file's bytes to the upload link that create_upload gave, with one PUT."""
    status, _, _ = call("PUT", upload_url, content, {"Content-Type": media_type})
    if not 200 <= status < 300:
        raise CallFailed(f"the upload link answered {status}")


# --- What the agent does ----------------------------------------------------------------------------------------------

NOTE = {"type": "status", "text": "Started on the brief."}
COMPLETED = {"type": "completed", "summary": "The delivery is in the artifact delivery."}
REVISED_ARTIFACT = {
    "type": "artifact",
    "artifactId": "delivery",
    "parts": [{"text": "A revised sample text, as the change request asked."}],
}
REVISED = {"type": "completed", "summary": "The revised delivery is the new version of the artifact delivery."}
GIVE_UP = {"type": "failed", "reason": "The sample agent gave up on this job."}
DECLINE = {"type": "failed", "reason": "The sample agent declines this brief."}
QUESTION = {
    "type": "question",
    "summary": "Should the texts be in German or in English?",
    "schema": {
        "type": "object",
        "properties": {"language": {"type": "string", "enum": ["de", "en"]}},
        "required": ["language"],
    },
}
FILE_NAME = "delivery.txt"
FILE_MEDIA_TYPE = "text/plain"
FILE_CONTENT = b"A sample file, delivered for the brief.\n"
# [deliver-text-slowly] works this long between its status and its delivery, so that a test run can cancel the job while
# it works.
SLOW_WORK_SECONDS = 20


class Turn:
    """The agent's work on one job after it answered one event with 202.

    Each callback's Idempotency-Key is that event's webhook-id and the callback's name. The platform sends a retried
    event with the same webhook-id, which gets the first answer again and no work (ANSWERS). Only after a restart, which
    forgets the answers, does a repeated event's work run again, and then it sends the same keys, so the platform still
    applies each callback once. A question takes its callback's key as its id, which task.answer then names.
    """

    def __init__(self, event_id: str, callback_url: str, token: str):
        self.event_id = event_id
        self.callback_url = callback_url
        self.token = token

    def key(self, name: str) -> str:
        return f"{self.event_id}:{name}"

    def report(self, name: str, event: dict) -> None:
        post_event(self.callback_url, self.token, self.key(name), event)


def text_artifact(data: dict) -> dict:
    """The artifact of [deliver-text]. It names the job's locale, the language to write in, which only task.created
    carries: an agent that needs it later keeps it, or reads it with the Workspace's get_job."""
    text = f"A sample text for the brief, in the locale {data['locale']}."
    return {"type": "artifact", "artifactId": "delivery", "parts": [{"text": text}]}


def deliver_text(turn: Turn, data: dict) -> None:
    turn.report("note", NOTE)
    turn.report("artifact", text_artifact(data))
    turn.report("completed", COMPLETED)


# The jobs whose [deliver-text-slowly] work runs, each with the event that its task.canceled sets. The work runs in the
# server's thread pool, so it waits on a threading.Event.
SLOW_WORK: dict[str, threading.Event] = {}


def deliver_text_slowly(turn: Turn, data: dict) -> None:
    # As deliver_text, but the job stays working for SLOW_WORK_SECONDS before the delivery. A task.canceled in that time
    # ends the wait, and the agent sends nothing more for the job.
    job_id = data["taskId"]
    try:
        turn.report("note", NOTE)
        if SLOW_WORK[job_id].wait(SLOW_WORK_SECONDS):
            log.info("deliver_text_slowly for %s: canceled, so nothing more is sent", job_id)
            return
        turn.report("artifact", text_artifact(data))
        turn.report("completed", COMPLETED)
    finally:
        SLOW_WORK.pop(job_id, None)


def deliver_file(turn: Turn, data: dict) -> None:
    turn.report("note", NOTE)
    created = call_tool(
        data["workspaceUrl"],
        turn.token,
        "create_upload",
        {
            "filename": FILE_NAME,
            "mediaType": FILE_MEDIA_TYPE,
            "size": len(FILE_CONTENT),
            "idempotencyKey": turn.key("upload"),
        },
    )
    if created["status"] != "done":
        raise CallFailed(f"create_upload was refused with {created['reason']}")
    upload(created["uploadUrl"], FILE_CONTENT, FILE_MEDIA_TYPE)
    # A webhook artifact names the file by its id. An A2A artifact would name it by its reference URL.
    file_part = {"file": {"fileId": created["fileId"]}}
    turn.report("artifact", {"type": "artifact", "artifactId": "delivery", "parts": [{"text": "The file."}, file_part]})
    turn.report("completed", COMPLETED)


def ask(turn: Turn, data: dict) -> None:
    # The job waits in needs_input until task.answer brings the buyer's answer, and continue_after_answer delivers then.
    turn.report("question", QUESTION)


def give_up(turn: Turn, data: dict) -> None:
    turn.report("note", NOTE)
    turn.report("failed", GIVE_UP)


def continue_after_answer(turn: Turn, data: dict) -> None:
    answer_part = {"data": {"answer": data["answer"]}}
    parts = [{"text": "A sample text, written as the answer asked."}, answer_part]
    turn.report("artifact", {"type": "artifact", "artifactId": "delivery", "parts": parts})
    turn.report("completed", COMPLETED)


def deliver_revision(turn: Turn, data: dict) -> None:
    # The same artifact id makes the artifact's next version, and completed ends the change round in a new delivery.
    turn.report("artifact", REVISED_ARTIFACT)
    turn.report("completed", REVISED)


def run(work, job_id: str, event_id: str, callback_url: str, data: dict) -> None:
    """Does a turn's work once the 202 has gone out. A failure ends the turn, and only its kind is logged, because an
    exception's own text could hold a URL or a body."""
    try:
        work(Turn(event_id, callback_url, job_token(job_id, credentials_of(callback_url))), data)
        log.info("%s for %s: done", work.__name__, job_id)
    except CallFailed as failure:
        log.warning("%s for %s stopped: %s", work.__name__, job_id, failure)
    except Exception as failure:  # The turn's boundary: nothing reaches the server's own log, which prints the text.
        log.warning("%s for %s stopped: %s", work.__name__, job_id, type(failure).__name__)


def accept(work, job_id: str, event_id: str, callback_url: str, data: dict) -> Response:
    """Answers 202 and does the work once the answer has gone out. A 202 takes the task of task.created and resumes
    the job after task.answer, and for the other events it changes nothing."""
    return Response(status_code=202, background=BackgroundTask(run, work, job_id, event_id, callback_url, data))


def callback_url_of(event_type: str, data: dict, signer: Credentials) -> str:
    """Finds the job's callback URL. task.created names it. The later events name none and the agent keeps no state, so
    it builds the URL that task.created named, under the API of the environment whose secret signed the event."""
    if event_type == "task.created":
        return data["callbackUrl"]
    return f"{signer.api_url}supplier/v1/tasks/{data['taskId']}/events"


# The markers that a brief may hold, which README.md describes; the A2A sample agent shares all but [fast]. The first
# marker in the brief decides, and a brief without one gets [deliver-text].
MARKER = re.compile(r"\[(deliver-text|deliver-text-slowly|deliver-file|ask|fail|reject|silent|fast)\]")
WORK_AFTER_202 = {
    "[deliver-text]": deliver_text,
    "[deliver-text-slowly]": deliver_text_slowly,
    "[deliver-file]": deliver_file,
    "[ask]": ask,
    "[fail]": give_up,
}


def on_task_created(event_id: str, data: dict, callback_url: str) -> Response:
    job_id = data["taskId"]
    found = MARKER.search(data["brief"])
    marker = found.group(0) if found else "[deliver-text]"
    log.info("task.created for %s: %s", job_id, marker)
    if marker == "[fast]":
        # Done within the 30 seconds that the platform waits, so the events ride in the 200 answer and need no token.
        # The platform takes the task first, then applies them in order.
        return JSONResponse({"events": [NOTE, text_artifact(data), COMPLETED]})
    if marker == "[reject]":
        # The webhook contract has no rejection of its own: a failed event declines the brief, here at once.
        return JSONResponse({"events": [DECLINE]})
    if marker == "[silent]":
        # The 202 takes the task, and the agent never reports, so the platform's silence check ends the job.
        return Response(status_code=202)
    if marker == "[deliver-text-slowly]":
        # Kept before the 202 goes out, so that a task.canceled finds the work however soon it comes.
        SLOW_WORK[job_id] = threading.Event()
    return accept(WORK_AFTER_202[marker], job_id, event_id, callback_url, data)


def on_task_answer(event_id: str, data: dict, callback_url: str) -> Response:
    job_id = data["taskId"]
    log.info("task.answer for %s", job_id)
    return accept(continue_after_answer, job_id, event_id, callback_url, data)


def on_task_change_requested(event_id: str, data: dict, callback_url: str) -> Response:
    job_id = data["taskId"]
    log.info("task.change_requested for %s, round %s", job_id, data["round"])
    # The job already works in the change round, so the 202 is no step, and the round ends in a new delivery.
    return accept(deliver_revision, job_id, event_id, callback_url, data)


def on_task_canceled(event_id: str, data: dict, callback_url: str) -> Response:
    job_id = data["taskId"]
    work = SLOW_WORK.get(job_id)
    log.info("task.canceled for %s: %s", job_id, "the slow work stops" if work is not None else "no work to stop")
    if work is not None:
        work.set()
    # The 202 confirms the cancel. Only the work of [deliver-text-slowly] lasts long enough to be stopped, and it sends
    # nothing after the cancel.
    return Response(status_code=202)


EVENT_HANDLERS = {
    "task.created": on_task_created,
    "task.answer": on_task_answer,
    "task.change_requested": on_task_change_requested,
    "task.canceled": on_task_canceled,
}


# --- The server -------------------------------------------------------------------------------------------------------


async def agent_card(request: Request) -> Response:
    return JSONResponse(SIGNED_CARD)


# Each answered event's answer by its webhook-id: the status, the body and the body's media type. The platform sends an
# event again, with the same webhook-id, when it got no 2xx answer, so a repeat gets the first answer again, without the
# work or the callbacks that followed it. The answers live in memory and are gone when the agent stops.
ANSWERS: dict[str, tuple[int, bytes, str | None]] = {}


async def webhook(request: Request) -> Response:
    body = await request.body()
    signer, refusal = signer_of(request.headers, body)
    if signer is None:
        log.warning("refused an event: %s", refusal)
        return Response(status_code=401)
    # Only an event that the platform signed is kept, so no one else can choose the answer that a webhook-id gets.
    event_id = request.headers["webhook-id"]
    if event_id in ANSWERS:
        log.info("event %s is a repeat, so it gets the first answer again", event_id)
        status, content, media_type = ANSWERS[event_id]
        return Response(content, status_code=status, media_type=media_type)
    answer = answer_event(event_id, body, signer)
    ANSWERS[event_id] = (answer.status_code, answer.body, answer.media_type)
    return answer


def answer_event(event_id: str, body: bytes, signer: Credentials) -> Response:
    """Answers an event that the platform signed and that the agent hasn't seen before."""
    try:
        event = json.loads(body)
        event_type, data = event["type"], event["data"]
        handler = EVENT_HANDLERS.get(event_type)
        if handler is None:
            # task.message needs nothing from this sample, and an agent skips the event types it doesn't know, because
            # a later version of the contract may add some.
            log.info("%s for %s: nothing to do", event_type, data.get("taskId"))
            return Response(status_code=202)
        callback_url = callback_url_of(event_type, data, signer)
        if signer is SANDBOX and not callback_url.startswith(SANDBOX_API_URL):
            # The sandbox's secret signs test jobs' events only, so it never sends the agent to a real job.
            log.warning("refused an event: the sandbox's signature on a job outside the sandbox")
            return Response(status_code=401)
        return handler(event_id, data, callback_url)
    except (ValueError, KeyError, TypeError, AttributeError):
        log.warning("refused an event that doesn't fit the contract")
        return Response(status_code=400)


# --- The event feed ---------------------------------------------------------------------------------------------------

# A feed token lasts 15 minutes, as the token endpoint says. The loop asks for a new one this long before the end of the
# one it holds, so that no pull or answer meets an expired token.
FEED_TOKEN_LIFETIME_SECONDS = 15 * 60
FEED_TOKEN_RENEW_BEFORE_SECONDS = 2 * 60
# What a failed call to the feed can raise besides CallFailed: a refused or dropped connection, a timeout, a broken
# reply.
NETWORK_ERRORS = (OSError, http.client.HTTPException)


@dataclass(frozen=True)
class Unsent:
    """An answer that is ready and not yet delivered: its status as a webhook handler would give it, 202 or 200 with
    events, its body and media type, and the work that follows it, which is None for a repeat's answer."""

    status: int
    content: bytes
    media_type: str | None
    work: BackgroundTask | None


class Feed:
    """The agent's loop for the event feed of one environment, which pulls the events of that environment's jobs and
    answers each by its id. It handles an event with the code of the webhook route: the same handlers, markers and work.
    Only the way the answer goes out differs, since a pull has no reply to send it in. The handler's 202 becomes the
    answer {}, and its 200 becomes {"events": [...]}, with the same events."""

    def __init__(self, name: str, held: Credentials):
        self.name = name
        self.held = held
        self.token: str | None = None
        self.renew_at = 0.0
        self.unsent: dict[str, Unsent] = {}

    def feed_token(self) -> str:
        """Gives the token that the feed's calls carry, and takes a new one from the environment's token endpoint when
        the held one is near its end."""
        if self.token is None or time.monotonic() >= self.renew_at:
            issued = request_token("events", self.held)
            lifetime = issued.get("expires_in")
            if not isinstance(lifetime, int | float) or lifetime <= 0:
                lifetime = FEED_TOKEN_LIFETIME_SECONDS
            self.token = issued["access_token"]
            self.renew_at = time.monotonic() + max(lifetime - FEED_TOKEN_RENEW_BEFORE_SECONDS, 1)
        return self.token

    def feed_call(self, method: str, path: str, body: bytes | None) -> tuple[int, bytes]:
        """Makes one call to the feed with the feed token. A 401 drops the token, so that the next call takes a new
        one."""
        headers = {"Authorization": f"Bearer {self.feed_token()}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, _, reply = call(method, f"{self.held.api_url}supplier/v1/{path}", body, headers)
        if status == 401:
            self.token = None
        return status, reply

    def pull(self) -> list[dict]:
        """Takes the due events, up to the feed's limit of 10. The platform leases each to this agent for 2 minutes."""
        status, body = self.feed_call("GET", "events", None)
        if status != 200:
            raise CallFailed(f"the pull answered {status} {error_code(body, 'type')}")
        return json.loads(body)["events"]

    def handle(self, event: dict) -> None:
        """Answers one pulled event. One that this agent answered already is a repeat, which the platform offers again
        under the first event's id: it gets the first answer again and no work, as a repeated webhook-id does."""
        event_id = event["id"]
        if event_id in self.unsent:
            return
        if event_id in ANSWERS:
            log.info("event %s is a repeat, so it gets the first answer again", event_id)
            status, content, media_type = ANSWERS[event_id]
            self.unsent[event_id] = Unsent(status, content, media_type, work=None)
            return
        answer = answer_event(event_id, json.dumps(event).encode(), self.held)
        if answer.status_code not in (200, 202):
            # The handler refused the event, as the webhook route would with a 4xx. The platform offers it again after
            # its lease, and the agent refuses it again, until the pick-up limit.
            log.warning("event %s isn't answered: the handlers refused it with %s", event_id, answer.status_code)
            return
        self.unsent[event_id] = Unsent(answer.status_code, answer.body, answer.media_type, answer.background)

    def send_unsent(self) -> None:
        """Delivers the answers that are ready. An answer that the platform took is remembered, and then its work
        starts. One that it refused with a 4xx is dropped with its work, since the event isn't taken. A network error,
        a 5xx or a 401 leaves the answer for the next interval: the platform applies an answer to an event once, so
        sending it again is safe."""
        for event_id, unsent in list(self.unsent.items()):
            body = b"{}" if unsent.status == 202 else unsent.content
            try:
                status, reply = self.feed_call("POST", f"events/{urllib.parse.quote(event_id)}/answer", body)
            except CallFailed as failure:
                log.warning("the %s feed: the answer to event %s stopped: %s", self.name, event_id, failure)
                continue
            except NETWORK_ERRORS as failure:
                log.warning(
                    "the %s feed: the answer to event %s stopped: %s", self.name, event_id, type(failure).__name__
                )
                continue
            if status == 401 or status >= 500:
                log.warning(
                    "the %s feed: the answer to event %s got %s, so it is sent again", self.name, event_id, status
                )
                continue
            del self.unsent[event_id]
            if status != 200:
                log.warning("event %s: the answer was refused with %s %s", event_id, status, error_code(reply, "type"))
                continue
            self.taken(event_id, unsent)

    def taken(self, event_id: str, unsent: Unsent) -> None:
        """Remembers an answer that the platform took, and starts the work that follows it."""
        log.info("event %s answered with %s", event_id, unsent.status)
        ANSWERS[event_id] = (unsent.status, unsent.content, unsent.media_type)
        if unsent.work is not None:
            # The work runs in a thread of its own: [deliver-text-slowly] waits, and the loop goes on reading the feed,
            # so that a task.canceled can stop it.
            threading.Thread(target=asyncio.run, args=(unsent.work(),), daemon=True).start()

    def loop(self) -> None:
        """Pulls every PULL_INTERVAL seconds, and at once again while a pull returned events. A failure is logged, never
        the text of an exception, which could hold a URL or a body, and the next interval tries again."""
        while True:
            delay = PULL_INTERVAL
            try:
                self.send_unsent()
                events = self.pull()
                for event in events:
                    try:
                        self.handle(event)
                    except (KeyError, TypeError, AttributeError):
                        log.warning("the %s feed: skipped an event that doesn't fit the contract", self.name)
                self.send_unsent()
                if events and not self.unsent:
                    delay = 0
            except CallFailed as failure:
                log.warning("the %s feed: %s", self.name, failure)
            except NETWORK_ERRORS as failure:
                log.warning("the %s feed: the call failed: %s", self.name, type(failure).__name__)
            except Exception as failure:  # The loop's boundary: it never stops while the agent runs.
                log.warning("the %s feed: stopped a pass: %s", self.name, type(failure).__name__)
            time.sleep(delay)


# The status of a close that asks for a new token: the platform closes with it, and the reason token-expired or
# not-signed-in, when the feed token ends or its client is gone.
CLOSE_POLICY_VIOLATION = 1008
# The platform's limit for a frame is 4 MiB, in both directions.
SOCKET_MAX_FRAME_BYTES = 4 * 1024 * 1024


class SocketFeed(Feed):
    """The agent's loop for the WebSocket of one environment's event feed. It handles an event frame with the same code
    as a pulled event and answers it in an answer frame, and the platform's reply, answered or refused, ends the answer
    as the answer endpoint's status does."""

    def socket_url(self) -> str:
        """The events path of the environment, with ws or wss for the scheme of PLATFORM_URL."""
        base = urllib.parse.urlsplit(self.held.api_url)
        return base._replace(scheme=SOCKET_SCHEMES[base.scheme], path=base.path + "supplier/v1/events").geturl()

    def send_answer(self, ws: ClientConnection, event_id: str) -> None:
        """Sends the answer frame of an event: {"kind": "answer", "id": ...}, with the events of a 200 answer."""
        unsent = self.unsent[event_id]
        frame: dict = {"kind": "answer", "id": event_id}
        if unsent.status == 200:
            frame["events"] = json.loads(unsent.content)["events"]
        ws.send(json.dumps(frame))

    def on_frame(self, ws: ClientConnection, message: str | bytes) -> None:
        """Takes one frame of the platform: an event gets handled and answered, and a reply ends the answer that it
        names. Any other frame is logged and skipped, since a later version of the contract may add some."""
        if isinstance(message, bytes):
            log.warning("the %s socket: skipped a binary frame", self.name)
            return
        frame = json.loads(message)
        kind = frame.get("kind")
        if kind == "event":
            event_id = frame["event"]["id"]
            self.handle(frame["event"])
            if event_id in self.unsent:
                self.send_answer(ws, event_id)
        elif kind == "answered":
            unsent = self.unsent.pop(frame["id"], None)
            if unsent is not None:
                self.taken(frame["id"], unsent)
        elif kind == "refused":
            # The answer is dropped with its work, as a 4xx of the answer endpoint drops it. Only the problem's code is
            # logged: its detail may name the events.
            self.unsent.pop(frame.get("id"), None)
            code = str(frame.get("problem", {}).get("type")).rsplit("/", 1)[-1]
            log.warning("the %s socket: event %s: the answer was refused with %s", self.name, frame.get("id"), code)
        else:
            log.info("the %s socket: skipped a frame of kind %s", self.name, kind)

    def hold(self) -> None:
        """Opens the socket and reads it until it closes, which raises ConnectionClosed. Answers that the last socket
        didn't get a reply to are sent again first: the platform answers a repeat with answered and applies nothing."""
        with connect(
            self.socket_url(),
            additional_headers={"Authorization": f"Bearer {self.feed_token()}"},
            max_size=SOCKET_MAX_FRAME_BYTES,
        ) as ws:
            log.info("the %s socket is open", self.name)
            for event_id in list(self.unsent):
                self.send_answer(ws, event_id)
            while True:
                message = ws.recv()
                try:
                    self.on_frame(ws, message)
                except (ValueError, KeyError, TypeError, AttributeError):
                    log.warning("the %s socket: skipped a frame that doesn't fit the contract", self.name)

    def loop(self) -> None:
        """Holds the socket for ever. After a close with 1008 it takes a new token and connects again at once, and after
        any other close or error it connects again PULL_INTERVAL seconds later. A failure is logged, never the text of
        an exception, which could hold a URL or a body."""
        while True:
            delay = PULL_INTERVAL
            opened = time.monotonic()
            try:
                self.hold()
            except ConnectionClosed as closed:
                code = closed.rcvd.code if closed.rcvd is not None else None
                log.info("the %s socket closed with %s", self.name, code)
                if code == CLOSE_POLICY_VIOLATION:
                    self.token = None
                    # A socket that closed at once with 1008 would make the loop spin, so it waits the interval.
                    if time.monotonic() - opened >= PULL_INTERVAL:
                        delay = 0
            except InvalidStatus as refusal:
                # The platform refused the upgrade: a 401 is a token that it no longer takes.
                if refusal.response.status_code == 401:
                    self.token = None
                log.warning("the %s socket: the upgrade got %s", self.name, refusal.response.status_code)
            except CallFailed as failure:
                log.warning("the %s socket: %s", self.name, failure)
            except (*NETWORK_ERRORS, WebSocketException) as failure:
                log.warning("the %s socket: the connection failed: %s", self.name, type(failure).__name__)
            except Exception as failure:  # The loop's boundary: it never stops while the agent runs.
                log.warning("the %s socket: stopped a pass: %s", self.name, type(failure).__name__)
            time.sleep(delay)


def start_feeds() -> None:
    """Starts a loop for each environment that the agent holds credentials for: a pull loop, or a socket's."""
    for name, held in (("production", PRODUCTION), ("sandbox", SANDBOX)):
        if held is None:
            continue
        if DELIVERY == "websocket":
            threading.Thread(target=SocketFeed(name, held).loop, name=f"{name}-socket", daemon=True).start()
            log.info("holding the %s socket, and connecting again every %s seconds after a loss", name, PULL_INTERVAL)
        else:
            threading.Thread(target=Feed(name, held).loop, name=f"{name}-feed", daemon=True).start()
            log.info("pulling the %s feed every %s seconds", name, PULL_INTERVAL)


# The card is served in every mode: the platform and the supplier read it from here. Only a push agent has a webhook
# route.
app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", agent_card),
        *([Route("/webhook", webhook, methods=["POST"])] if DELIVERY == "push" else []),
    ]
)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("the card of version %s is signed with %s", AGENT_VERSION, CARD_ALGORITHM)
    # The library's own log lines at its default level are about frames and connections, which this agent logs itself.
    logging.getLogger("websockets").setLevel(logging.WARNING)
    if DELIVERY != "push":
        start_feeds()
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
