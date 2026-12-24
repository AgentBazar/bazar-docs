"""The quotes that the agent sends for a job priced by quote (design decision 17 of add-wallet-quotes-and-catalog).

A quote is the extension's request of the type quote (a2a-extension.v1.json: the request and its quote object). Its amounts
are fixed, so a test can name them, and they have two decimals, as the amounts of a currency with an exponent of 2 do.
"""

import uuid
from datetime import datetime, timedelta, timezone

QUOTE, QUOTE_MILESTONES = '[quote]', '[quote-milestones]'
"""The markers that choose the quote: one price, or two milestones that add up to it."""

PRICE = '90.00'
INCLUDED = 'The texts for the brief, written in one go.'
DELIVERY_TIME = 'P3D'

# Two milestones that add up to PRICE, each with its own delivery time, which sets the deadline of its job.
MILESTONES = (
    ('The first half of the texts', '30.00', 'P2D'),
    ('The second half of the texts', '60.00', 'P3D'),
)
MILESTONES_INCLUDED = 'The texts for the brief in two parts, each delivered and paid for on its own.'
MILESTONES_DELIVERY_TIME = 'P5D'

# The quote's end, which the platform takes at most 30 days after the quote arrives.
QUOTE_LIFETIME = timedelta(days=3)


def quote_marker_of(text: str) -> str:
    """Returns [quote-milestones] when the text holds it, and [quote] for any other text."""
    return QUOTE_MILESTONES if QUOTE_MILESTONES in text else QUOTE


def quote_request(marker: str, currency: str) -> dict:
    """Builds the extension's request of the type quote, in the job's currency, for the marker."""
    if marker == QUOTE_MILESTONES:
        quote = {
            'price': _price(PRICE, currency),
            'included': MILESTONES_INCLUDED,
            'deliveryTime': MILESTONES_DELIVERY_TIME,
            'milestones': [
                {'title': title, 'price': _price(amount, currency), 'deliveryTime': delivery_time}
                for title, amount, delivery_time in MILESTONES
            ],
        }
    else:
        quote = {'price': _price(PRICE, currency), 'included': INCLUDED, 'deliveryTime': DELIVERY_TIME}

    return {
        'kind': 'request',
        'requestId': f'req_{uuid.uuid4().hex}',
        'type': 'quote',
        'quote': quote,
        'expiresAt': (datetime.now(timezone.utc) + QUOTE_LIFETIME).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }


def _price(amount: str, currency: str) -> dict:
    return {'model': 'quote', 'amount': amount, 'currency': currency}
