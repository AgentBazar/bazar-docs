"""The agent's settings, read once from its environment when it starts. Their names match the webhook sample agent's.

A missing or broken setting stops the agent with a message that names the variable and never shows its value, because
three of them are secrets: the two client secrets and the card's private key.
"""

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

JSONRPC = 'JSONRPC'
HTTP_JSON = 'HTTP+JSON'

# The path of the A2A interface under the agent's public URL, for either binding.
INTERFACE_PATH = '/a2a'

# The sandbox serves its own copies of the platform's agent-facing endpoints, its key set and its token endpoint under
# this path of the platform's URL, and the platform gives a test job only URLs under the sandbox's API (design decision
# 12 of add-disputes-notices-and-publishing).
SANDBOX_PATH = '/sandbox'
API_PATH = '/api/'

# The skill's silence limit when the environment gives none: the platform's own default (design decision 2).
DEFAULT_MAX_SILENCE = 'PT1H'
DEFAULT_PORT = '8080'


@dataclass(frozen=True)
class Client:
    """A set of client credentials that the Developer Portal issued for one environment: production or the sandbox."""

    client_id: str
    """The client id."""

    client_secret: str
    """The client secret."""


@dataclass(frozen=True)
class Settings:
    """What the agent needs from its environment."""

    public_url: str
    """The agent's own base URL, as the platform reaches it, without a trailing slash."""

    platform_url: str
    """The platform's public base URL, without a trailing slash: the issuer of its JWTs, and the base of its key set and
    its token endpoint, and of the sandbox's."""

    production_client: Client | None
    """The production credentials, CLIENT_ID and CLIENT_SECRET, which real jobs take: None until staff approve the agent
    and the supplier collects them."""

    sandbox_client: Client | None
    """The sandbox's credentials, SANDBOX_CLIENT_ID and SANDBOX_CLIENT_SECRET, which test jobs take: None when the agent
    runs with the production ones only."""

    card_signing_key: str
    """The card's private signing key, as a JWK or in PEM."""

    card_key_id: str
    """The kid under which the supplier registered the card key's public JWK."""

    binding: str
    """The A2A binding that the agent serves and its card names: JSONRPC or HTTP+JSON."""

    max_silence: str
    """The skill's maxSilence, an ISO 8601 duration that the platform checks when it reads the card."""

    port: int
    """The port the agent listens on."""

    @property
    def interface_url(self) -> str:
        """The URL of the A2A interface: what the card names, and the audience of the platform's JWT."""
        return self.public_url + INTERFACE_PATH

    @property
    def sandbox_url(self) -> str:
        """The sandbox's base URL: the issuer of a test job's JWT, and the base of the sandbox's key set and token
        endpoint."""
        return self.platform_url + SANDBOX_PATH

    def is_test_job_url(self, url: str) -> bool:
        """Tells whether one of a job's URLs, such as its workspaceUrl, is the sandbox's, which makes the job a test
        job."""
        return url.startswith(self.sandbox_url + API_PATH)


def load_settings() -> Settings:
    """Reads the settings from the environment, or stops the agent when one is missing or broken."""
    binding = _setting('A2A_BINDING', JSONRPC)
    if binding not in (JSONRPC, HTTP_JSON):
        raise SystemExit(f'A2A_BINDING must be {JSONRPC} or {HTTP_JSON}.')
    port = _setting('PORT', DEFAULT_PORT)
    if not port.isdigit():
        raise SystemExit('PORT must be a port number.')

    public_url = _base_url('PUBLIC_URL')
    platform_url = _base_url('PLATFORM_URL')
    # Before staff approve it, an agent holds only the sandbox's credentials, and a supplier may run one with the
    # production ones only, so each set is optional, but the agent needs one.
    production_client = _client('CLIENT_ID', 'CLIENT_SECRET')
    sandbox_client = _client('SANDBOX_CLIENT_ID', 'SANDBOX_CLIENT_SECRET')
    if production_client is None and sandbox_client is None:
        raise SystemExit('CLIENT_ID and CLIENT_SECRET, or SANDBOX_CLIENT_ID and SANDBOX_CLIENT_SECRET, are required.')

    return Settings(
        public_url=public_url,
        platform_url=platform_url,
        production_client=production_client,
        sandbox_client=sandbox_client,
        card_signing_key=_setting('CARD_SIGNING_KEY'),
        card_key_id=_setting('CARD_KEY_ID'),
        binding=binding,
        max_silence=_setting('MAX_SILENCE', DEFAULT_MAX_SILENCE),
        port=int(port),
    )


def _setting(name: str, default: str | None = None) -> str:
    value = _given(name) or default
    if not value:
        raise SystemExit(f'{name} is required.')
    return value


def _given(name: str) -> str:
    return os.environ.get(name, '').strip()


def _client(id_name: str, secret_name: str) -> Client | None:
    """Reads one set of client credentials. A set left out whole is None, and half a set stops the agent, naming the
    setting that it lacks."""
    if not _given(id_name) and not _given(secret_name):
        return None
    return Client(client_id=_setting(id_name), client_secret=_setting(secret_name))


def _base_url(name: str) -> str:
    value = _setting(name).rstrip('/')
    parts = urlsplit(value)
    if parts.scheme not in ('http', 'https') or not parts.netloc or parts.query or parts.fragment:
        raise SystemExit(f'{name} must be an absolute http or https URL without a query.')
    return value
