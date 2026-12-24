"""The platform calls that delivering a file takes: a job token, the Workspace's create_upload, and the upload itself.

- The token comes from the platform's token endpoint, with the client-credentials grant, the client id and secret by
  HTTP Basic, and the scope job:<job id>. It lasts 15 minutes and opens that one job (design decision 5). A test job,
  whose workspaceUrl is the sandbox's, takes its token from the sandbox's token endpoint with the sandbox's credentials,
  and any other job from the platform's with the production ones (design decision 12 of
  add-disputes-notices-and-publishing).
- The Workspace is the engagement's MCP server at the workspaceUrl that job.start gives. It serves MCP revision
  2026-07-28 without a session: each request is a POST with the revision's headers and _meta, and the answer comes as
  one event of an event stream (design decision 13, spike 2.2).
- create_upload gives the file's reference URL and an upload link for one PUT of the bytes (design decision 14).

Every failure becomes a WorkspaceError with a short code. An error of httpx quotes the URL it called, and an upload link
is a presigned link that must never reach a log, so no such error leaves this module.
"""

import json
from urllib.parse import quote

import httpx

from settings import Client, Settings

# The token endpoint's path under the platform's URL, and under the sandbox's.
TOKEN_PATH = '/api/oauth/token'

MCP_REVISION = '2026-07-28'
MCP_META = {
    'io.modelcontextprotocol/protocolVersion': MCP_REVISION,
    'io.modelcontextprotocol/clientCapabilities': {},
    'io.modelcontextprotocol/clientInfo': {'name': 'sample-a2a-agent', 'version': '1.0.0'},
}
EVENT_STREAM = 'text/event-stream'


class WorkspaceError(Exception):
    """A platform call that didn't succeed. Its text is a short code, never a token, a link or a body."""


class Workspace:
    """The agent's client of the platform's token endpoint and of an engagement's Workspace."""

    def __init__(self, http: httpx.AsyncClient, settings: Settings):
        self._http = http
        self._settings = settings

    async def upload_file(
        self,
        job_id: str,
        workspace_url: str,
        filename: str,
        media_type: str,
        data: bytes,
        idempotency_key: str,
    ) -> str:
        """Creates a file of the job's engagement, sends its bytes, and returns the file's reference URL.

        The idempotency key makes a repeated create_upload return the file that the first call created.
        """
        token = await self._job_token(job_id, workspace_url)
        created = await self._call_tool(workspace_url, token, 'create_upload', {
            'filename': filename,
            'mediaType': media_type,
            'size': len(data),
            'idempotencyKey': idempotency_key,
        })
        if created.get('status') != 'done':
            raise WorkspaceError(f'create_upload refused: {created.get("reason")}')

        upload_url, reference_url = created.get('uploadUrl'), created.get('referenceUrl')
        if not isinstance(upload_url, str) or not isinstance(reference_url, str):
            raise WorkspaceError('create_upload gave no upload link or no reference URL')

        # The upload link doesn't sign Content-Type, so the PUT names the media type, which the store keeps with the
        # bytes.
        response = await self._send('PUT', upload_url, content=data, headers={'Content-Type': media_type})
        if response.is_error:
            raise WorkspaceError(f'the upload answered {response.status_code}')
        return reference_url

    async def _job_token(self, job_id: str, workspace_url: str) -> str:
        token_url, client = self._token_endpoint_of(workspace_url)
        response = await self._send(
            'POST',
            token_url,
            data={'grant_type': 'client_credentials', 'scope': f'job:{job_id}'},
            # RFC 6749, section 2.3.1, form-encodes the client id and secret before HTTP Basic joins them.
            auth=(quote(client.client_id, safe=''), quote(client.client_secret, safe='')),
        )
        if response.status_code != 200:
            raise WorkspaceError(f'the token endpoint answered {response.status_code}')

        token = _json(response.content).get('access_token')
        if not isinstance(token, str):
            raise WorkspaceError('the token endpoint gave no access token')
        return token

    def _token_endpoint_of(self, workspace_url: str) -> tuple[str, Client]:
        """Picks the token endpoint and the credentials for a job by its Workspace URL: the sandbox's for a test job,
        and the platform's with the production credentials for any other job. A job of a set that the agent doesn't
        hold ends in a WorkspaceError, since the other set's token would open no job of that environment."""
        settings = self._settings
        if settings.is_test_job_url(workspace_url):
            base_url, client, environment = settings.sandbox_url, settings.sandbox_client, 'sandbox'
        else:
            base_url, client, environment = settings.platform_url, settings.production_client, 'production'
        if client is None:
            raise WorkspaceError(f'the agent holds no {environment} credentials')
        return base_url + TOKEN_PATH, client

    async def _call_tool(self, workspace_url: str, token: str, tool: str, arguments: dict) -> dict:
        """Calls one tool and returns its structured result. A tool error ends in a WorkspaceError with its code."""
        request = {
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'tools/call',
            'params': {'name': tool, 'arguments': arguments, '_meta': MCP_META},
        }
        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': f'application/json, {EVENT_STREAM}',
            'MCP-Protocol-Version': MCP_REVISION,
            'Mcp-Method': 'tools/call',
            'Mcp-Name': tool,
        }
        response = await self._send('POST', workspace_url, json=request, headers=headers)
        if response.status_code != 200:
            raise WorkspaceError(f'{tool} answered {response.status_code}')

        message = _rpc_message(response)
        result = message.get('result')
        if not isinstance(result, dict):
            raise WorkspaceError(f'{tool} failed with the JSON-RPC error {_rpc_error_code(message)}')
        if result.get('isError'):
            raise WorkspaceError(f'{tool} ended in the tool error {_tool_error_code(result)}')

        structured = result.get('structuredContent')
        if not isinstance(structured, dict):
            raise WorkspaceError(f'{tool} gave no structured result')
        return structured

    async def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return await self._http.request(method, url, **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise WorkspaceError(type(error).__name__) from None


def _rpc_message(response: httpx.Response) -> dict:
    """Reads the JSON-RPC message: the data of the answer's first event, or its body when it isn't an event stream."""
    if not response.headers.get('content-type', '').startswith(EVENT_STREAM):
        return _json(response.content)

    data = []
    for line in response.text.splitlines():
        if line.startswith('data:'):
            data.append(line.removeprefix('data:').removeprefix(' '))
        elif not line and data:
            break
    return _json('\n'.join(data))


def _rpc_error_code(message: dict):
    error = message.get('error')
    return error.get('code') if isinstance(error, dict) else None


def _tool_error_code(result: dict):
    # A tool error's one text item is its code, such as idempotency-key-in-use (workspace-tools.v1.json).
    content = result.get('content')
    first = content[0] if isinstance(content, list) and content else None
    return first.get('text') if isinstance(first, dict) else None


def _json(content: str | bytes) -> dict:
    try:
        value = json.loads(content)
    except ValueError:
        raise WorkspaceError('the answer was not JSON') from None
    if not isinstance(value, dict):
        raise WorkspaceError('the answer was not a JSON object')
    return value
