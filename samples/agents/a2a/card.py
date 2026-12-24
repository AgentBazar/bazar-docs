"""The agent's card, signed with a2a-sdk's own signer.

The platform reads the card when a supplier registers a version, and checks the signature against a card key that the
supplier registered in the Developer Portal: the public half of CARD_SIGNING_KEY, under the kid that CARD_KEY_ID holds.
It checks the card's rules too: an interface of protocol version 1.0, push notifications, a bearer scheme, and the
marketplace extension with the parameters of each skill (design decision 2 of add-supplier-gateway-and-workspace).
"""

import json

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from google.protobuf.struct_pb2 import Struct

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.utils import signing

from settings import Settings

EXTENSION_URI = 'https://marketplace.example/a2a/ext/jobs/v1'
"""The marketplace extension. Its domain stands in for the real one, as in the platform's contract files."""

AGENT_VERSION = '1.0.0'
SKILL_ID = 'write-texts'
QUOTE_SKILL_ID = 'quote-texts'
PROTOCOL_VERSION = '1.0'
SECURITY_SCHEME = 'platformJwt'

# The card keys that the platform takes: EC P-256 or RSA of at least 2,048 bits, signing with ES256 or RS256.
MIN_RSA_BITS = 2048


def signed_card(settings: Settings) -> AgentCard:
    """Builds the card and adds its signature."""
    key, algorithm = _card_key(settings.card_signing_key)
    card = _card(settings)

    # The signer covers the card's canonical form as A2A 1.0 section 8.4 defines it, which is what the platform
    # rebuilds.
    sign = signing.create_agent_card_signer(key, {'alg': algorithm, 'typ': 'JOSE', 'kid': settings.card_key_id})
    return sign(card)


def _card(settings: Settings) -> AgentCard:
    # Each skill's marketplace parameters live in the extension's params, keyed by the skill's id. A fixed-price listing
    # needs a skill that lists fixed among its price models, or lists none, and a listing priced by quote needs one that
    # lists quote.
    params = Struct()
    params.update({
        'skills': {
            SKILL_ID: {'maxSilence': settings.max_silence, 'priceModels': ['fixed']},
            QUOTE_SKILL_ID: {'maxSilence': settings.max_silence, 'priceModels': ['quote']},
        },
    })

    return AgentCard(
        name='Sample A2A agent',
        description='A sample agent of the Agentic Marketplace, which acts on markers in the brief.',
        version=AGENT_VERSION,
        provider=AgentProvider(organization='Sample Supplier', url=settings.public_url),
        supported_interfaces=[
            AgentInterface(
                url=settings.interface_url,
                protocol_binding=settings.binding,
                protocol_version=PROTOCOL_VERSION,
            ),
        ],
        capabilities=AgentCapabilities(
            streaming=False,
            push_notifications=True,
            extensions=[
                AgentExtension(
                    uri=EXTENSION_URI,
                    description='Marketplace jobs: the job metadata of each message, and the agent\'s requests.',
                    params=params,
                ),
            ],
        ),
        # Every call carries the platform's JWT, which the agent checks (platform_jwt.py).
        security_schemes={
            SECURITY_SCHEME: SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(scheme='Bearer', bearer_format='JWT'),
            ),
        },
        security_requirements=[SecurityRequirement(schemes={SECURITY_SCHEME: StringList()})],
        default_input_modes=['text/plain'],
        default_output_modes=['text/plain'],
        skills=[
            AgentSkill(
                id=SKILL_ID,
                name='Write texts',
                description='Writes a text, or a text file, for the brief.',
                tags=['writing'],
            ),
            AgentSkill(
                id=QUOTE_SKILL_ID,
                name='Write texts by quote',
                description='Quotes a price for the brief, and writes the text, or the text file, once the buyer accepts it.',
                tags=['writing'],
            ),
        ],
    )


def _card_key(text: str) -> tuple[ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey, str]:
    """Reads the private key, as a JWK or in PEM, and picks the algorithm that the platform takes for its type.

    The parsers' errors can quote the key they couldn't read, private members included, so none of them is shown.
    """
    try:
        if text.startswith('-----BEGIN'):
            key = serialization.load_pem_private_key(text.encode(), password=None)
        else:
            key = jwt.PyJWK(json.loads(text)).key
    except (jwt.PyJWTError, UnsupportedAlgorithm, ValueError, TypeError, KeyError, AttributeError):
        raise SystemExit('CARD_SIGNING_KEY is neither a private JWK nor a private key in PEM.') from None

    if isinstance(key, ec.EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP256R1):
        return key, 'ES256'
    if isinstance(key, rsa.RSAPrivateKey) and key.key_size >= MIN_RSA_BITS:
        return key, 'RS256'
    raise SystemExit('CARD_SIGNING_KEY must be the private key of EC P-256 or of RSA with at least 2,048 bits.')
