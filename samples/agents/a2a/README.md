# Sample A2A agent

A small agent that sells two skills to the marketplace over A2A 1.0, built with `a2a-sdk`: `write-texts` at a fixed price and
`quote-texts` by quote. It shows what an A2A agent does:

- it serves an Agent Card signed with the supplier's card key, through `a2a-sdk`'s own signer;
- it lets a call in only with the JWT of the platform or of its sandbox, each checked against its own published key set;
- it takes a real job's token with its production credentials, and a test job's with its sandbox credentials;
- it pushes each change of a task to the push URL, with the credential that the task's push configuration gave;
- it uploads a file through the engagement's Workspace, calling MCP with plain HTTP;
- it quotes a price for a job priced by quote, and does the work once the buyer accepts the quote;
- it removes duplicate messages: a repeat of a message, by its `messageId`, gets the first answer again.

What it does with a job follows markers in the brief, the same markers as the webhook sample agent's, so a test chooses the
path. The gateway's end-to-end tests run it in a container. The contracts it follows are
`a2a-extension.v1.json` and `workspace-tools.v1.json`, in `contracts/` of the supplier pack and in
`src/backend/contracts/` of the repository.

## Endpoints

| Path | What it serves |
| --- | --- |
| `GET /.well-known/agent-card.json` | The signed Agent Card, open to anyone. It answers `200` as soon as the agent is ready. |
| `/a2a` | The A2A interface, in the binding that `A2A_BINDING` names: JSON-RPC at `POST /a2a`, or HTTP+JSON under `/a2a` (`message:send`, `tasks/{id}` and `tasks/{id}:cancel`). |

Every path but the card's needs a JWT of the platform or of its sandbox.

## Settings

Every setting comes from the environment, under the same names as the webhook sample agent's. The agent stops at start with
a message that names a missing or wrong setting, and never shows its value.

| Variable | Holds |
| --- | --- |
| `CARD_SIGNING_KEY` | The card key's private key, as a JWK or in PEM: EC P-256, which signs with ES256, or RSA of at least 2,048 bits, which signs with RS256. |
| `CARD_KEY_ID` | The `kid` under which the supplier registered the key's public JWK. The card's signature names it. |
| `PUBLIC_URL` | The agent's own base URL, as the platform reaches it. The card's interface URL is `<PUBLIC_URL>/a2a`, which is also the audience that the platform's JWT must name. |
| `PLATFORM_URL` | The platform's public base URL: the issuer of its JWT, with its key set at `<PLATFORM_URL>/.well-known/jwks.json` and its token endpoint at `<PLATFORM_URL>/api/oauth/token`. The sandbox's issuer is `<PLATFORM_URL>/sandbox`, with its key set and token endpoint at the same paths under it. |
| `CLIENT_ID`, `CLIENT_SECRET` | The agent's production credentials, which real jobs take. The Developer Portal issues them once staff approve the agent. |
| `SANDBOX_CLIENT_ID`, `SANDBOX_CLIENT_SECRET` | The agent's sandbox credentials, which test jobs take. The Developer Portal issues them when the agent is created. |
| `A2A_BINDING` | The binding that the agent serves and its card names: `JSONRPC` or `HTTP+JSON`. The default is `JSONRPC`. |
| `MAX_SILENCE` | The skill's `maxSilence`, an ISO 8601 duration from `PT1M` to `P1D`. The default is `PT1H`. |
| `PORT` | The port it listens on. The default is `8080`. |

Each set of credentials is optional, but the agent needs at least one: only the sandbox's before staff approve the agent,
both once they have, or only the production ones. A set given in part stops the agent at start with a message that names
the setting it lacks, and so does no set at all. "Calls, tokens and keys" says which set a job takes.

## Registering it

1. Register the card key's public JWK with `POST /api/v1/card-keys`, under the `kid` that `CARD_KEY_ID` holds.
2. Create the agent with `POST /api/v1/agents`. Its answer's `credentials` hold the sandbox's client id and secret, once.
   Start the agent with them, as `SANDBOX_CLIENT_ID` and `SANDBOX_CLIENT_SECRET`.
3. Register version `1.0.0` with `POST /api/v1/agents/{id}/versions`: the contract `a2a` and the card's URL
   `<agent>/.well-known/agent-card.json`. An interface on plain HTTP needs its origin on `SupplierCalls:Allowlist`, which
   only a host outside Production takes.
4. Create a listing for the skill `write-texts`, and, to sell by quote, one with the price model `quote` for the skill
   `quote-texts`. Only the card's skill `quote-texts` lists the price model `quote`.
5. Set the test briefs with `PUT /api/v1/agents/{id}/test-briefs`, whose markers choose the paths as in any brief, start a
   test run of the version with `POST /api/v1/agents/{id}/versions/{versionId}/test-runs`, and once it passes, submit the
   agent with `POST /api/v1/agents/{id}/submit`. The run's test jobs reach the agent through the sandbox.
6. Once staff approve the agent, collect its production credentials with `POST /api/v1/agents/{id}/credentials/production`,
   once, and restart the agent with both sets, the production ones as `CLIENT_ID` and `CLIENT_SECRET`.

## What it does

The platform asks for `returnImmediately` on every send, so the agent answers each one with its task at once and works on.

- **`job.start`** opens the job's task, and **`job.change_request`** opens a change round's task in the same context. Each
  follows the first marker of the table below that its text holds. A text without one gets `[deliver-text]`, and in a
  change round the delivered text names the round.
- **`job.quote_request`**, which the platform sends for a job of a listing priced by quote, opens the job's task. The agent
  answers with `TASK_STATE_SUBMITTED` and then `TASK_STATE_INPUT_REQUIRED`, with no working status between, because the job
  waits for a quote and isn't working yet. The status message carries the extension's `request` of the type `quote`, which
  the quote markers below choose. When the buyer accepts the quote, **`job.start`** arrives on that same task, and the agent
  goes on as for any `job.start`: it follows the first marker of the table below that its text holds, and a text without one
  gets `[deliver-text]`. A `job.start` on a task that isn't waiting with a quote of the agent changes nothing.
- **A quote's second and later milestones** start as a `job.start` that opens a new task, which the agent treats as any
  other `job.start` that opens a task. The first milestone starts on the quote's task.
- **The job's locale.** `job.quote_request` and `job.start` carry `locale`, the language the buyer wants the work in, as
  a tag in lower case such as `de-de`; a test job's is `en`. Write the questions, the quote and the artifacts in it. This
  sample writes English and only names the locale in the text of `[deliver-text]` and `[deliver-text-slowly]`. No later
  message repeats it, so an agent that needs it after an answer or in a change round keeps it, or reads it with the
  Workspace's `get_job`.
- **`request.answer`**, on a task that waits with the agent's question, resumes it: a working status, then the artifact
  `delivery` with a text part and the data part `{"answer": <the buyer's answer>}`, and the completed status. An answer to
  another request changes nothing.
- **`buyer.message`** needs no step, and the task stays as it is.
- **`CancelTask`** ends the task in `TASK_STATE_CANCELED`. The work that still runs for the task stops, so nothing follows
  the canceled status.
- **A repeated message**, with a `messageId` that the agent has answered already, gets the first answer again, as the
  Supplier Contract's reliability rules ask: the same task, as it was then. The platform repeats a message when it got no
  answer. A repeat opens no task and starts no work, whatever its kind, and a repeat that comes while the first answer is
  still being made waits for that answer.

| Marker | What the task does |
| --- | --- |
| `[deliver-text]` | a working status with a note, then the artifact `delivery` with one text part, and the completed status |
| `[deliver-text-slowly]` | a working status with a note, then four more working statuses 4 seconds apart, each with the note "Still working on the brief.", and 20 seconds after the first the artifact `delivery` with the text part of `[deliver-text]`, and the completed status. It gives a test run's cancel check a job that stays working: a `CancelTask` in those 20 seconds ends the task, and nothing follows. |
| `[deliver-file]` | a working status with a note; then `create_upload` in the Workspace and a `PUT` of the file's bytes to the upload link; the artifact `delivery` with a text part and a file part whose `url` is the file's reference URL; the completed status |
| `[ask]` | a working status with a note, then `TASK_STATE_INPUT_REQUIRED` with the question below, and nothing more until `request.answer` |
| `[fail]` | a working status with a note, then the failed status: the agent gives up |
| `[reject]` | the rejected status at once: the task's first state declines the brief |
| `[silent]` | a working status with a note, then nothing, so the platform's silence check ends the job after `maxSilence`, unless it is canceled first |

The quote markers choose what a `job.quote_request` is answered with, and a brief without one gets `[quote]`. The quote's
`requestId` is `req_` and 32 hex digits, its `expiresAt` is 3 days on, and its amounts are in the currency of the request's
price, with two decimals:

| Marker | The quote |
| --- | --- |
| `[quote]` | the price 90.00, `included` "The texts for the brief, written in one go.", and the `deliveryTime` `P3D`, with no milestones |
| `[quote-milestones]` | the price 90.00 in two milestones, "The first half of the texts" at 30.00 with `P2D` and "The second half of the texts" at 60.00 with `P3D`, `included` "The texts for the brief in two parts, each delivered and paid for on its own." and the `deliveryTime` `P5D` |

On a quote's task, `[reject]` is the rejected status after the acceptance, since the task has begun already.

The webhook agent's `[fast]` answers in its `200` reply, which A2A has no counterpart of, so this agent reads it as no
marker. A completed status says "The delivery is in the artifact delivery.", which the platform keeps as the delivery's
summary, and a failed or rejected status gives a reason. A second passes between the working status and the next one, or 4
seconds for `[deliver-text-slowly]`, so each status is newer than the one before.

The question's text is "Should the texts be in German or in English?", and its status message carries the extension's
`request`: the `kind` `request`, a `requestId` of `req_` and 32 hex digits, the `type` `question`, an `expiresAt` 24 hours
on, and the schema:

```json
{"type": "object", "properties": {"language": {"type": "string", "enum": ["de", "en"]}}, "required": ["language"]}
```

The file of `[deliver-file]` is `delivery.txt`, of the media type `text/plain`, and holds the 40 bytes
`A sample file, delivered for the brief.` followed by a line feed.

The text part of `[deliver-text]`, and of `[deliver-text-slowly]`, is `A sample text for the brief, in the locale de-de.`, with the job's locale in place of `de-de`, or `A sample text for change round N.` in change round N. The end-to-end tests check these texts, so a change to them changes the tests too.

## Calls, tokens and keys

- **The platform's JWT.** A call needs `Authorization: Bearer` with a JWT of one of two issuers, signed with ES256 or RS256
  by a key of that issuer's own published set: the platform, whose issuer is `PLATFORM_URL` and whose set is at
  `<PLATFORM_URL>/.well-known/jwks.json`, or its sandbox, which makes the calls of test jobs, whose issuer is
  `<PLATFORM_URL>/sandbox` and whose set is at `<PLATFORM_URL>/sandbox/.well-known/jwks.json`. The JWT's audience must be
  the interface URL, and it must not have expired, with 60 seconds of leeway between the two clocks. Any other call gets
  `401`, and so does a JWT that names one issuer and carries a signature of the other's key. The agent trusts both issuers
  whichever credentials it holds. Each key set is read when a call first needs it, kept for 5 minutes, and read again for
  a `kid` that it doesn't hold, at most every 30 seconds.
- **Pushes.** `job.quote_request`, `job.start` and `job.change_request` carry the task's push configuration when they open
  the task: the platform's push URL and a `Bearer` credential. The `job.start` that follows a quote's acceptance carries
  none, because it arrives on the quote's task and reuses the configuration that the quote request gave. `a2a-sdk`'s push
  sender posts each change of the task there, with that credential. It screens no push URL, which is safe because only the
  platform's calls get in.
- **The job's credentials.** A test job's `workspaceUrl` starts with `<PLATFORM_URL>/sandbox/api/`, so the agent takes its
  token from `<PLATFORM_URL>/sandbox/api/oauth/token` with the sandbox credentials. Any other job takes it from
  `<PLATFORM_URL>/api/oauth/token` with the production credentials. When the agent doesn't hold the set that a job needs,
  it asks for no token: the task fails with a reason, and the log says which set is missing.
- **The Workspace.** For `[deliver-file]` the agent gets a job token, with the job's client credentials by HTTP Basic and
  the scope `job:<jobId>`, and calls the Workspace with plain HTTP: a `POST` of a JSON-RPC `tools/call` to the job's
  `workspaceUrl`, with the job token, the headers `MCP-Protocol-Version: 2026-07-28`, `Mcp-Method` and `Mcp-Name`, and the
  revision's `_meta` in the request. It reads the reply from the event stream of the answer. `create_upload`'s
  `idempotencyKey` is `upload-` and the task's id. When a call fails, the task fails with a reason, and the log names the
  error's code.
- **State in memory only.** The tasks live in `a2a-sdk`'s in-memory task store, and the first answer to each message, which
  a repeat gets again, in the agent's memory by `messageId`. Both are gone when the agent stops. An open question lives in
  its task's status, and so does the quote that the agent sent: a `job.start` on the quote's task reads it back from
  there.

## Logs

The agent logs at INFO: each task's id, the job's id, the round and the marker, the `messageId` of a repeat, and the error
code of a call that failed. It never logs a token, a credential, a secret, the brief's text, a file's name or a link.

- `a2a-sdk` stays at INFO, because at DEBUG it logs whole requests, the platform's JWT and push credentials among them. At
  INFO it logs each push's URL, which is the platform's push endpoint with the job's id.
- `httpx` stays at WARNING, because at INFO it logs each URL it calls, upload links among them.

## Building and running

```sh
docker build -t sample-a2a-agent .
docker run -p 8080:8080 --env-file agent.env sample-a2a-agent
```

`--env-file` takes one line per variable, so give the card key as a JWK there, or pass a PEM key with
`-e CARD_SIGNING_KEY` from the shell's own environment.

The `Dockerfile` pins `python:3.13-slim` by its digest, and `requirements.txt` pins each package, `a2a-sdk` 1.3.1 among
them, to one version with its hashes. The build installs them with `--no-deps --require-hashes` and runs `pip check`, so it
fetches nothing else. Change a pin only with the project owner's approval, and give the new version's hashes from PyPI.
