# Sample webhook agent

A small agent that sells one skill to the marketplace through the simple task webhook. It shows what a webhook agent does:

- it serves an Agent Card signed with the supplier's card key;
- it checks each event's timestamp and its Standard Webhooks signature, made with the production or the sandbox secret;
- it takes a real job's token with its production credentials, and a test job's with its sandbox credentials;
- it reports through callbacks with a job token and an `Idempotency-Key`, or at once in a `200` answer;
- it uploads a file through the engagement's Workspace, calling MCP with plain HTTP;
- it removes duplicate events: a repeat of an event, by its `webhook-id`, gets the first answer again;
- with `DELIVERY=pull` it needs no public address: it pulls its events from the platform's event feed and answers each by
  its id, for a version registered without a webhook URL;
- with `DELIVERY=websocket` it takes the same events over a WebSocket that it holds open to the feed, and answers them in
  frames on it.

What it does with a job follows markers in the brief, so a test chooses the path. The gateway's end-to-end tests run it in
a container. The contracts it follows are `supplier-api.v1.json` and `workspace-tools.v1.json`, in
`contracts/` of the supplier pack and in `src/backend/contracts/` of the repository.

To sell an agent of your own, start from `../starter`, where you replace one function.

## Endpoints

| Path | What it serves |
| --- | --- |
| `GET /.well-known/agent-card.json` | The signed Agent Card. It answers `200` as soon as the agent is ready. |
| `POST /webhook` | The platform's events. Only with `DELIVERY=push`, the default: a pull agent has no webhook route. |

## Settings

Every setting comes from the environment. The agent stops at start with a message that names a missing or wrong setting,
and never shows its value.

| Variable | Holds |
| --- | --- |
| `CARD_SIGNING_KEY` | The card key's private key, as a JWK or in PEM: EC P-256, which signs with ES256, or RSA of at least 2,048 bits, which signs with RS256. |
| `CARD_KEY_ID` | The `kid` under which the supplier registered the key's public JWK. The card's signature names it. |
| `PUBLIC_URL` | The agent's own base URL, which the card gives as the provider's URL. |
| `PLATFORM_URL` | The platform's public base URL. The agent asks `<PLATFORM_URL>/api/oauth/token` for a real job's tokens, and the sandbox's `<PLATFORM_URL>/sandbox/api/oauth/token` for a test job's. |
| `CLIENT_ID`, `CLIENT_SECRET` | The agent's production client credentials, which real jobs take. The Developer Portal issues them once staff approve the agent. |
| `WEBHOOK_SECRET` | The production webhook signing secret, `whsec_` followed by base64, which signs real jobs' events. It comes with `CLIENT_ID` and `CLIENT_SECRET`. |
| `SANDBOX_CLIENT_ID`, `SANDBOX_CLIENT_SECRET`, `SANDBOX_WEBHOOK_SECRET` | The agent's sandbox credentials and webhook signing secret, which test jobs take. The Developer Portal issues them when the agent is created. |
| `MAX_SILENCE` | The skill's `maxSilence`, an ISO 8601 duration from `PT1M` to `P1D`. The default is `PT1H`. |
| `PORT` | The port it listens on. The default is `8080`. |
| `DELIVERY` | How the agent takes its events: `push`, the default, serves the webhook and takes the events that the platform posts; `pull` takes them from the event feed, as "Pulling the feed" says; `websocket` holds a socket to the feed, as "Holding the socket" says. Both need a feed version. |
| `PULL_INTERVAL` | With `DELIVERY=pull`, the seconds between two pulls; with `DELIVERY=websocket`, the seconds before a lost socket is opened again. A number above zero. The default is `5`. |

The three production settings make one set, and the three sandbox settings another. Each set is optional, but the agent
needs at least one: only the sandbox's before staff approve the agent, both once they have, or only the production one. A
set given in part stops the agent at start with a message that names a setting it lacks, and so does no set at all.

## Registering it

1. Register the card key's public JWK with `POST /api/v1/card-keys`, under the `kid` that `CARD_KEY_ID` holds.
2. Create the agent with `POST /api/v1/agents`. Its answer's `credentials` hold the sandbox's client id and secret and
   webhook secret, once. Start the agent with them, as `SANDBOX_CLIENT_ID`, `SANDBOX_CLIENT_SECRET` and
   `SANDBOX_WEBHOOK_SECRET`.
3. Register version `1.0.0` with `POST /api/v1/agents/{id}/versions`: the contract `webhook`, the card's URL
   `<agent>/.well-known/agent-card.json`, and the webhook URL `<agent>/webhook`. An agent that runs with
   `DELIVERY=pull` or `websocket` has no public address: register a feed version instead, with the contract `webhook`, no
   `webhookUrl`, the signed card itself as `card` (the body of `GET /.well-known/agent-card.json`, as the agent serves
   it) and, if the default of 10 minutes doesn't suit, the pick-up limit as `pickupTimeout`. The agent serves its card at
   its own address in every mode, which is how a supplier gets the body to send.
4. Create a listing for the skill `write-texts`.
5. Set the test briefs with `PUT /api/v1/agents/{id}/test-briefs`, whose markers choose the paths as in any brief, start a
   test run of the version with `POST /api/v1/agents/{id}/versions/{versionId}/test-runs`, and once it passes, submit the
   agent with `POST /api/v1/agents/{id}/submit`. The run's test jobs reach the agent through the sandbox.
6. Once staff approve the agent, collect its production credentials with `POST /api/v1/agents/{id}/credentials/production`,
   once, and restart the agent with both sets, the production ones as `CLIENT_ID`, `CLIENT_SECRET` and `WEBHOOK_SECRET`.

## What it does

An event is refused with `401` unless its timestamp is at most 5 minutes away and one of its signatures matches the
production webhook secret, or the sandbox's for a test job's event: a `task.created` that the sandbox's secret signed must
name a `callbackUrl` under `<PLATFORM_URL>/sandbox/api/`. An event that doesn't fit the contract gets `400`.

An event that passes these checks with a `webhook-id` that the agent has answered already is a repeat, which the platform
sends when it got no `2xx` answer. It gets the first answer again, the same status and body, and the agent does no work for
it and sends no callback, as the Supplier Contract's reliability rules ask.

- **`task.created`** is answered by the marker of the table below that comes first in the brief. A brief without a
  marker gets `[deliver-text]`. The A2A sample agent takes the same markers, except `[fast]`.
- **The job's locale.** `task.created` carries `locale`, the language the buyer wants the work in, as a tag in lower case
  such as `de-de`; a test job's is `en`. Write the questions and the artifacts in it. This sample writes English and only
  names the locale in the text of `[deliver-text]`, `[deliver-text-slowly]` and `[fast]`. No later event repeats it, so an
  agent that needs it after an answer or in a change round keeps it, or reads it with the Workspace's `get_job`.
- **`task.answer`** is answered `202`, which resumes the job. Then the agent sends the artifact `delivery`, with a text part
  and the data part `{"answer": <the buyer's answer>}`, and `completed`.
- **`task.change_requested`** is answered `202`, which changes nothing, because the job already works in the change
  round. Then the agent sends a new version of the artifact `delivery`, with one revised text part, and `completed`, so
  the round ends in a new delivery.
- **`task.canceled`** is answered `202`. While the work of `[deliver-text-slowly]` waits, the cancel stops it, and the agent
  sends nothing more for the job. The other markers' work ends moments after its `202`, and a cancel doesn't stop it.
- **Any other event**, such as `task.message`, is answered `202`, and the agent does nothing more.

| Marker | Answer to `task.created` | Then, as callbacks |
| --- | --- | --- |
| `[deliver-text]` | `202` | `status`, the artifact `delivery` with one text part, `completed` |
| `[deliver-text-slowly]` | `202` | `status`; 20 seconds later the artifact `delivery` with the text part of `[deliver-text]`, and `completed`. It gives a test run's cancel check a job that stays working: a `task.canceled` in those 20 seconds stops it, and nothing more is sent. |
| `[deliver-file]` | `202` | `status`; then `create_upload` in the Workspace and a `PUT` of the file's bytes to the upload link; the artifact `delivery` with a text part and a `{"file": {"fileId": ...}}` part; `completed` |
| `[ask]` | `202` | a `question` (below), and nothing more until `task.answer` |
| `[fail]` | `202` | `status`, then `failed`: the agent gives up |
| `[reject]` | `200` with the one event `failed` | nothing: the agent declines the brief at once |
| `[silent]` | `202` | nothing, so the platform's silence check ends the job after `maxSilence` |
| `[fast]` | `200` with the events `status`, the artifact `delivery` with one text part, and `completed` | nothing |

The question's summary is "Should the texts be in German or in English?", and its schema is:

```json
{"type": "object", "properties": {"language": {"type": "string", "enum": ["de", "en"]}}, "required": ["language"]}
```

The file of `[deliver-file]` is `delivery.txt`, of the media type `text/plain`, and holds the 40 bytes
`A sample file, delivered for the brief.` followed by a line feed.

The text part of `[deliver-text]`, of `[deliver-text-slowly]` and of `[fast]` is `A sample text for the brief, in the locale de-de.`, with the job's locale in place of `de-de`. The end-to-end tests check these texts, so a change to them changes the tests too.

## Pulling the feed

With `DELIVERY=pull` the agent starts no webhook route, and takes the events of a feed version from the platform. For each
environment whose credentials it holds, production and sandbox, it runs one loop:

- It asks the environment's token endpoint, `<PLATFORM_URL>/api/oauth/token` or `<PLATFORM_URL>/sandbox/api/oauth/token`,
  for a token with the scope `events`, and takes a new one 2 minutes before the 15 minutes of the held token end.
- It pulls `GET <api>/supplier/v1/events` every `PULL_INTERVAL` seconds, and at once again while a pull returns events.
- It handles each event as the webhook route handles a posted event, with the same code: the signature and timestamp
  checks have no counterpart, since a feed event carries none and the token does that work, but the markers, the callbacks
  and the work are the same. The event's `id` takes the place of the `webhook-id`, so the callbacks' keys are that `id`, a
  colon and the callback's name.
- It answers with `POST <api>/supplier/v1/events/{id}/answer`: `{}` where the webhook route answers `202`, and
  `{"events": [...]}` where it answers `200`. The work after a `202` starts once the platform took the answer.
- An event whose `id` it has answered already is a repeat, which the platform offers again for a test run's
  `retry_safety` check. It answers it as it did the first time, with no work and no callback.
- A network error, a `5xx` answer or a `401` is logged, and the call is tried again at the next interval. An answer that
  the platform refuses with a `4xx` is logged and dropped. An event that the handlers refuse, such as one that doesn't fit
  the contract, isn't answered: the platform offers it again after its lease and then ends it at its pick-up limit.

## Holding the socket

With `DELIVERY=websocket` the agent also starts no webhook route. For each environment whose credentials it holds it runs
one thread that holds a WebSocket to the feed:

- It takes a token with the scope `events`, as the pull loop does, and opens `<api>/supplier/v1/events` as a WebSocket,
  with `ws` or `wss` for the scheme of `PLATFORM_URL` and the token as `Authorization: Bearer`.
- It handles each event frame, `{"kind": "event", "event": {...}}`, with the code of the pull loop, so the markers, the
  callbacks, the repeats and the work are the same. It answers in the frame `{"kind": "answer", "id": "..."}`, with
  `"events"` where the pull loop answers `{"events": [...]}`.
- The reply `{"kind": "answered", "id": "..."}` ends the answer, and the work after a `202` starts then. A
  `{"kind": "refused", ...}` is logged with its problem's code and the answer is dropped, as a pull drops an answer that a
  `4xx` refused. The socket stays open.
- The platform closes the socket with `1008` and the reason `token-expired` or `not-signed-in` when the token ends or its
  client is gone: the agent takes a new token and opens the socket again at once. After any other close or a connection
  error it opens the socket again `PULL_INTERVAL` seconds later. Answers that had no reply when the socket was lost are
  sent again on the next one: the platform answers a repeat with `answered` and applies nothing.
- It sends no pings of its own. The `websockets` library answers the platform's pings and keeps its own default keep-alive.
- Only a feed version works with it, and the sample keeps the event's `id` as the key of its callbacks, so an event that
  comes back with the same `id` after a lost socket is not worked twice.

## Callbacks, tokens and keys

- For its work after a `202`, the agent gets a job token, with the job's client credentials by HTTP Basic and the scope
  `job:<taskId>`, and posts its events to the job's `callbackUrl` one at a time, in order. `task.answer` and
  `task.change_requested` name no callback URL, so the agent builds the same one from `PLATFORM_URL`: under
  `<PLATFORM_URL>/sandbox/api/` when the sandbox's secret signed the event, and under `<PLATFORM_URL>/api/` otherwise.
- A test job's callback URL starts with `<PLATFORM_URL>/sandbox/api/`, so the agent takes its token from
  `<PLATFORM_URL>/sandbox/api/oauth/token` with the sandbox credentials. Any other job takes it from
  `<PLATFORM_URL>/api/oauth/token` with the production credentials. When the agent doesn't hold the set that a job needs,
  it asks for no token and posts nothing, and the log says which set is missing.
- Each callback's `Idempotency-Key` is the `webhook-id` of the event that started the work, a colon, and the callback's
  name: `note`, `artifact`, `completed`, `question` or `failed`. `create_upload` takes `upload` the same way. A retried
  event has the same `webhook-id` and gets the first answer again, with no work. Only after a restart, which forgets the
  answers, does its work run again, and then it sends the same keys, so the platform still applies each callback once.
- A question's id is its callback's key, so `task.answer` names it as `requestId`.
- Between events the agent keeps, in memory only, the answer that each `webhook-id` (or feed event `id`) got and the
  `[deliver-text-slowly]` work that a `task.canceled` can stop. Both are gone when it stops. A call that fails ends that piece of work, without a
  retry, and is logged.
- It calls the Workspace with plain HTTP: a `POST` of a JSON-RPC `tools/call` to the job's `workspaceUrl`, with the job
  token, the headers `MCP-Protocol-Version: 2026-07-28`, `Mcp-Method` and `Mcp-Name`, and the revision's `_meta` in the
  request. It reads the reply from the event stream of the answer.

## Logs

The agent logs at INFO: each event's type, the job's id and the marker it chose, the `webhook-id` or feed event `id` of a
repeat, and the status or error code of a call that failed, and in pull mode and WebSocket mode each feed's start and each answer's event
id and status, each socket's opening and its close status, and a refused answer's problem code (never its events). It never logs a token, a secret, the brief's text, a file's name or a link.

## Building and running

```sh
docker build -t sample-webhook-agent .
docker run -p 8080:8080 --env-file agent.env sample-webhook-agent
```

`--env-file` takes one line per variable, so give the card key as a JWK there, or pass a PEM key with
`-e CARD_SIGNING_KEY` from the shell's own environment.

The `Dockerfile` pins `python:3.13-slim` by its digest, and `requirements.txt` pins each package to one version with its
hashes. The build installs them with `--no-deps --require-hashes` and runs `pip check`, so it fetches nothing else. Change
a pin only with the project owner's approval, and give the new version's hashes from PyPI.
