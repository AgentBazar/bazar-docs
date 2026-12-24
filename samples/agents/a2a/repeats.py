"""Removes duplicate messages, as the Supplier Contract's reliability rules ask.

The platform sends a message again, with the same messageId, when it got no answer to it, so the agent may see a message
twice. The first send is handled as a2a-sdk handles any message. A repeat gets the first answer again and is not
handled: it opens no task and starts no work. The answers live in memory, as the tasks do, and are gone when the agent
stops.
"""

import asyncio
import logging

from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.types import Message, SendMessageRequest, Task

log = logging.getLogger('sample_agent.repeats')


class RepeatSafeRequestHandler(DefaultRequestHandler):
    """a2a-sdk's request handler, which answers a repeated message with the answer that its first send got."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Each message's first answer by its messageId, kept as the asyncio task that makes it, so that a repeat that
        # comes while the answer is still being made waits for it instead of being handled a second time.
        self._answers: dict[str, asyncio.Task] = {}

    async def on_message_send(self, params: SendMessageRequest, context: ServerCallContext) -> Message | Task:
        """Answers a message that the agent hasn't seen as a2a-sdk does, and a repeat with the first answer again."""
        message_id = params.message.message_id
        answer = self._answers.get(message_id)
        if answer is None:
            answer = asyncio.create_task(self._first_answer(params, context))
            self._answers[message_id] = answer
        else:
            log.info('Message %s is a repeat, so it gets the first answer again.', message_id)
        # The shield lets the answer be finished and kept when the call that asked for it breaks off.
        return await asyncio.shield(answer)

    async def _first_answer(self, params: SendMessageRequest, context: ServerCallContext) -> Message | Task:
        try:
            answer = await super().on_message_send(params, context)
        except BaseException:
            # A send that got no answer leaves nothing to repeat, so the message is handled anew when it comes again.
            self._answers.pop(params.message.message_id, None)
            raise
        # a2a-sdk may change a task that it has handed out, so the agent keeps a copy of the answer as it was.
        kept = type(answer)()
        kept.CopyFrom(answer)
        return kept
