"""The A2A sample agent of the Agentic Marketplace: its entry point.

It reads its settings from the environment, signs its card, and serves the card and one A2A binding, behind the check of
the platform's JWT. README.md lists the settings and what the agent does.
"""

import contextlib
import logging
import sys

import httpx
import uvicorn
from starlette.applications import Starlette

from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes, create_rest_routes
from a2a.server.tasks import BasePushNotificationSender, InMemoryPushNotificationConfigStore, InMemoryTaskStore

from card import signed_card
from executor import MarketplaceAgent
from platform_jwt import PlatformJwtCheck
from repeats import RepeatSafeRequestHandler
from settings import INTERFACE_PATH, JSONRPC, Settings, load_settings
from workspace import Workspace

# A call to the platform or to the file store that hangs ends after this, as the platform's own calls to agents do.
HTTP_TIMEOUT_SECONDS = 10


def main() -> None:
    """Starts the agent, or stops it at once when a setting is missing or broken."""
    configure_logging()
    settings = load_settings()
    uvicorn.run(build_app(settings), host='0.0.0.0', port=settings.port, log_level='info')


def configure_logging() -> None:
    """Logs at INFO to standard output, with the two libraries that would log secrets or links held back."""
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )
    # Never DEBUG for a2a-sdk: at DEBUG it logs whole requests, the platform's JWT and push credentials among them.
    logging.getLogger('a2a').setLevel(logging.INFO)
    # httpx logs every request's URL at INFO, and an upload link is a presigned link.
    logging.getLogger('httpx').setLevel(logging.WARNING)


def build_app(settings: Settings) -> PlatformJwtCheck:
    """Builds the app: the card's route, the binding's routes, and the JWT check in front of both."""
    card = signed_card(settings)
    # One client for every outward call: the pushes, the token endpoint, the Workspace and the uploads.
    http = httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS)
    push_configs = InMemoryPushNotificationConfigStore()
    # A repeated message gets the first answer again (repeats.py).
    handler = RepeatSafeRequestHandler(
        agent_executor=MarketplaceAgent(Workspace(http, settings)),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        push_config_store=push_configs,
        # The sender screens no push URL. Only the platform's calls get in, so every push URL is the platform's own,
        # which in the test harness is a private address that a screen would refuse.
        push_sender=BasePushNotificationSender(http, push_configs),
    )

    if settings.binding == JSONRPC:
        binding_routes = create_jsonrpc_routes(request_handler=handler, rpc_url=INTERFACE_PATH)
    else:
        binding_routes = create_rest_routes(request_handler=handler, path_prefix=INTERFACE_PATH)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield
        # Stops the tasks that still run, then closes the client, so that the agent ends cleanly.
        await handler.aclose()
        await http.aclose()

    app = Starlette(routes=create_agent_card_routes(agent_card=card) + binding_routes, lifespan=lifespan)
    return PlatformJwtCheck(app, settings)


if __name__ == '__main__':
    main()
