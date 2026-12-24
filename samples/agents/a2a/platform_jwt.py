"""Lets a call in only with the platform's JWT, so that only the platform can give the agent work.

The platform signs a JWT for each call with one of the keys that it publishes at /.well-known/jwks.json: its issuer is
the platform's public base URL, its audience the agent's interface URL, and it lasts 5 minutes (design decision 6 of
add-supplier-gateway-and-workspace). A test job's calls come from the sandbox instead, whose JWT names the issuer
<platform URL>/sandbox and is signed with a key of the sandbox's own set at /sandbox/.well-known/jwks.json (design
decision 12 of add-disputes-notices-and-publishing). The agent trusts both issuers, each with its own key set, and
checks the signature, the issuer, the audience and the expiry. Only the card is open to anyone, because the platform
reads it before it has anything to sign for.
"""

import asyncio
import logging

import jwt
from starlette.responses import JSONResponse

from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH

from settings import Settings

log = logging.getLogger('sample_agent.platform_jwt')

ALGORITHMS = ['ES256', 'RS256']

# The platform's clock and the agent's may differ a little. Without leeway, a fresh JWT whose issue time is a moment
# ahead of the agent's clock would be refused.
CLOCK_SKEW_SECONDS = 60

# How long a key set is kept before it is read again. The platform publishes a key at least a day before it signs with
# it, and a JWT whose kid isn't in the kept set makes the client read the set again, at most once every 30 seconds.
KEY_SET_LIFESPAN_SECONDS = 300
KEY_SET_TIMEOUT_SECONDS = 5
KEY_SET_PATH = '/.well-known/jwks.json'

OPEN_METHODS = ('GET', 'HEAD')


class PlatformJwtCheck:
    """ASGI middleware that answers 401 to every call without a valid JWT of the platform or of its sandbox, except a
    read of the card."""

    def __init__(self, app, settings: Settings):
        self._app = app
        production_keys = _key_set(settings.platform_url)
        # The issuer picks the key set: the platform writes its base URL as the issuer the way its settings hold it,
        # which may end in a slash, and the sandbox's base URL without one.
        self._key_sets = {
            settings.platform_url: production_keys,
            settings.platform_url + '/': production_keys,
            settings.sandbox_url: _key_set(settings.sandbox_url),
        }
        self._audience = settings.interface_url

    async def __call__(self, scope, receive, send):
        """Passes the call on when it is a read of the card or carries a valid JWT, and answers 401 otherwise."""
        if scope['type'] == 'lifespan' or (scope['type'] == 'http' and _is_card_read(scope)):
            await self._app(scope, receive, send)
            return
        if scope['type'] != 'http':
            # The agent serves plain HTTP only, so nothing else gets through.
            return

        refusal = await self._refusal(_bearer_token(scope))
        if refusal is None:
            await self._app(scope, receive, send)
            return

        # The log names the call and why it was refused, never the token.
        log.warning('Refused %s %s: %s.', scope['method'], scope['path'], refusal)
        response = JSONResponse(
            {'error': 'invalid_token'},
            status_code=401,
            headers={'WWW-Authenticate': 'Bearer error="invalid_token"'},
        )
        await response(scope, receive, send)

    async def _refusal(self, token: str | None) -> str | None:
        """Checks the token, and returns why it was refused, or None when it is valid."""
        if token is None:
            return 'no bearer token'
        try:
            # The claimed issuer only chooses the key set. The signature must then verify with a key of that set, so a
            # JWT that names one issuer and carries the other's signature is refused.
            issuer = jwt.decode(token, options={'verify_signature': False}).get('iss')
            keys = self._key_sets.get(issuer) if isinstance(issuer, str) else None
            if keys is None:
                return 'an unknown issuer'
            # PyJWKClient reads the key set with urllib, which blocks, so it runs off the event loop.
            key = await asyncio.to_thread(keys.get_signing_key_from_jwt, token)
            jwt.decode(
                token,
                key,
                algorithms=ALGORITHMS,
                audience=self._audience,
                issuer=issuer,
                leeway=CLOCK_SKEW_SECONDS,
                options={'require': ['exp', 'iss', 'aud']},
            )
        except (jwt.PyJWTError, OSError, ValueError) as error:
            # The error's type says what failed: the token, or a read of the key set that broke off or wasn't JSON. Its
            # text can quote the token's claims, so it is left out.
            return type(error).__name__
        return None


def _key_set(base_url: str) -> jwt.PyJWKClient:
    """The key set that an issuer publishes under its base URL, read when a call first needs it."""
    return jwt.PyJWKClient(base_url + KEY_SET_PATH, lifespan=KEY_SET_LIFESPAN_SECONDS, timeout=KEY_SET_TIMEOUT_SECONDS)


def _is_card_read(scope) -> bool:
    return scope['method'] in OPEN_METHODS and scope['path'] == AGENT_CARD_WELL_KNOWN_PATH


def _bearer_token(scope) -> str | None:
    """Returns the token of the one Authorization header, when it uses the Bearer scheme."""
    values = [value for name, value in scope['headers'] if name == b'authorization']
    if len(values) != 1:
        return None
    scheme, _, token = values[0].decode('latin-1').partition(' ')
    token = token.strip()
    return token if scheme.lower() == 'bearer' and token else None
