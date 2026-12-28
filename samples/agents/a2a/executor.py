"""What the agent does with each message of the platform.

The platform sends five kinds of message, each with the marketplace extension's object in its metadata
(a2a-extension.v1.json), and asks for returnImmediately, so a send gets the task back at its first event while the work
goes on:
- job.start opens the job's task, and job.change_request opens a change round's task in the same context. The agent acts
  on the markers in the message's text, the same markers as the webhook sample agent's (README.md lists them).
- job.quote_request opens the task of a job priced by quote, and the agent answers with a quote (quote.py). The buyer's
  acceptance comes as job.start on that same task, and the agent goes on as for any job.start. Each of a quote's later
  milestones opens a new task with job.start, which the agent treats as any other that opens a task.
- request.answer arrives on the task that asked, and the agent continues.
- buyer.message arrives on the job's current task, and needs no step here.
A CancelTask ends the task as canceled.

Each change of a task reaches the platform as a push to the URL of the task's push configuration, with its credential.
a2a-sdk's push sender sends them, and the platform then reads the task again (design decision 11).
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Value

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.tasks import TaskUpdater
from a2a.types import Message, Part, Task, TaskState, TaskStatus

from card import EXTENSION_URI
from quote import quote_marker_of, quote_request
from workspace import Workspace, WorkspaceError

log = logging.getLogger('sample_agent.executor')

DELIVER_TEXT, DELIVER_TEXT_SLOWLY, DELIVER_FILE = '[deliver-text]', '[deliver-text-slowly]', '[deliver-file]'
ASK, FAIL, REJECT, SILENT = '[ask]', '[fail]', '[reject]', '[silent]'
# The first of these that the text holds decides.
MARKERS = (DELIVER_TEXT, DELIVER_TEXT_SLOWLY, DELIVER_FILE, ASK, FAIL, REJECT, SILENT)

REQUEST_ANSWER = 'request.answer'
JOB_START = 'job.start'
JOB_QUOTE_REQUEST = 'job.quote_request'
QUOTE_TYPE = 'quote'
ARTIFACT_ID = 'delivery'

# How long the agent works between two steps. The platform applies a task's status only when it is newer than the last
# one it applied, so the steps keep their timestamps apart.
WORK_SECONDS = 1
# [deliver-text-slowly] works for 20 seconds in five steps, with a working status between two of them, so that a test
# run can cancel the job while it works. A step lasts 4 seconds, under the 5 seconds for which uvicorn and httpx keep an
# idle connection by default, so that no push reuses a connection just as its server closes it. A CancelTask stops the
# work as it stops any work: a2a-sdk cancels the running execute after the agent's cancel, so nothing is sent after the
# canceled status.
SLOW_STEPS = 5
SLOW_STEP_SECONDS = 4
SLOW_STATUS_TEXT = 'Still working on the brief.'

QUESTION_TEXT = 'Should the texts be in German or in English?'
# The schema has no number on purpose: metadata travels as a protobuf Struct, which writes every number as a double,
# such as 2.0.
QUESTION_SCHEMA = {
    'type': 'object',
    'properties': {'language': {'type': 'string', 'enum': ['de', 'en']}},
    'required': ['language'],
}
QUESTION_LIFETIME = timedelta(hours=24)

FILE_NAME = 'delivery.txt'
FILE_MEDIA_TYPE = 'text/plain'
FILE_CONTENT = b'A sample file, delivered for the brief.\n'


class MarketplaceAgent(AgentExecutor):
    """Runs what the brief's marker asks for. The log holds ids and markers, never what a message says."""

    def __init__(self, workspace: Workspace):
        self._workspace = workspace

    async def execute(self, context: RequestContext, event_queue) -> None:
        """Handles one message: it opens a task, continues one after an answer or an acceptance, or needs no step."""
        extension = extension_of(context.message)
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        kind = extension.get('kind')

        if context.current_task is None and kind == JOB_QUOTE_REQUEST:
            await self._open_quote_task(context, event_queue, updater, extension)
        elif context.current_task is None:
            await self._open_task(context, event_queue, updater, extension)
        elif kind == REQUEST_ANSWER:
            await self._continue(context.current_task, updater, extension)
        elif kind == JOB_START:
            await self._start_quoted(context, updater, extension)
        else:
            log.info('Task %s: a message of the kind %s needs no step.', context.task_id, extension.get('kind'))

    async def cancel(self, context: RequestContext, event_queue) -> None:
        """Ends the task as canceled: the reply to the platform's CancelTask carries it as the confirmation."""
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel(text_message(updater, 'Canceled at the platform\'s request.'))
        log.info('Task %s: canceled at the platform\'s request.', context.task_id)

    async def _open_task(self, context: RequestContext, event_queue, updater: TaskUpdater, extension: dict) -> None:
        marker = marker_of(context.get_user_input())
        # A change round's number comes as a JSON number, which the Struct gives back as a float.
        round_number = int(extension.get('round', 0))
        log.info('Task %s of job %s, round %s: %s.', context.task_id, extension.get('jobId'), round_number, marker)

        if marker == REJECT:
            # A rejection declines the job before taking it, so the task's first state is already final.
            reason = text_message(updater, 'The sample agent declines this brief.')
            await event_queue.enqueue_event(new_task(context, TaskState.TASK_STATE_REJECTED, reason))
            return

        await event_queue.enqueue_event(new_task(context, TaskState.TASK_STATE_SUBMITTED))
        await updater.start_work(text_message(updater, 'Started on the brief.'))
        await self._work(updater, extension, marker, round_number)

    async def _open_quote_task(self, context: RequestContext, event_queue, updater: TaskUpdater, extension: dict) -> None:
        marker = quote_marker_of(context.get_user_input())
        log.info('Task %s of job %s: a quote request, %s.', context.task_id, extension.get('jobId'), marker)

        # The contract's jobQuoteRequest requires the price and its currency, so the platform never sends one without them.
        currency = extension['price']['currency']

        await event_queue.enqueue_event(new_task(context, TaskState.TASK_STATE_SUBMITTED))
        await asyncio.sleep(WORK_SECONDS)
        # No working status comes before the quote: the job waits for a quote and isn't working yet.
        request = quote_request(marker, currency)
        await updater.requires_input(text_message(updater, 'The quote for the brief.', request))
        log.info('Task %s: sent the quote %s.', updater.task_id, request['requestId'])

    async def _start_quoted(self, context: RequestContext, updater: TaskUpdater, extension: dict) -> None:
        # The quote lives in the task's status, so the agent keeps no state of its own between the messages. A job.start on
        # a task that doesn't wait for a quote's acceptance names no work of this agent, so nothing changes.
        task = context.current_task
        waiting = task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        if not waiting or extension_of(task.status.message).get('type') != QUOTE_TYPE:
            log.warning('Task %s: the start names no quote that the agent sent, so nothing changes.', task.id)
            return

        marker = marker_of(context.get_user_input())
        log.info('Task %s: the quote was accepted, %s.', task.id, marker)
        if marker == REJECT:
            # The task has begun already, so the rejection is a status of the task and not its first state.
            await updater.reject(text_message(updater, 'The sample agent declines this brief.'))
            return

        await updater.start_work(text_message(updater, 'Started on the brief.'))
        await self._work(updater, extension, marker, int(extension.get('round', 0)))

    async def _work(self, updater: TaskUpdater, extension: dict, marker: str, round_number: int) -> None:
        if marker == SILENT:
            # No update follows, so the platform's silence check ends the agent's turn, unless a cancel comes first.
            return

        if marker == DELIVER_TEXT_SLOWLY:
            await work_slowly(updater)
        else:
            await asyncio.sleep(WORK_SECONDS)
        if marker == FAIL:
            await updater.failed(text_message(updater, 'The sample agent gave up on this job.'))
        elif marker == ASK:
            await ask(updater)
        elif marker == DELIVER_FILE:
            await self._deliver_file(updater, extension)
        else:
            # job.start carries the job's locale, the language to write in. A change request doesn't repeat it: an agent
            # that needs it then keeps it, or reads it with the Workspace's get_job.
            if round_number:
                text = f'A sample text for change round {round_number}.'
            else:
                text = f'A sample text for the brief, in the locale {extension["locale"]}.'
            await deliver(updater, [Part(text=text)])

    async def _continue(self, task: Task, updater: TaskUpdater, answer: dict) -> None:
        # The open question lives in the task's status, so the agent keeps no state of its own between the messages.
        asked = None
        if task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
            asked = extension_of(task.status.message).get('requestId')
        if asked is None or answer.get('requestId') != asked:
            log.warning('Task %s: the answer names no open question of the agent, so nothing changes.', task.id)
            return

        log.info('Task %s: the answer to %s arrived.', task.id, asked)
        await updater.start_work(text_message(updater, 'Continuing with the answer.'))
        await asyncio.sleep(WORK_SECONDS)
        # The data part hands the buyer's answer back, which shows that it reached the agent.
        answer_part = Value()
        answer_part.struct_value.update({'answer': answer.get('answer')})
        await deliver(updater, [Part(text='A sample text, written as the answer asked.'), Part(data=answer_part)])

    async def _deliver_file(self, updater: TaskUpdater, extension: dict) -> None:
        job_id, workspace_url = extension.get('jobId'), extension.get('workspaceUrl')
        try:
            if not isinstance(job_id, str) or not isinstance(workspace_url, str):
                raise WorkspaceError('the message has no jobId or no workspaceUrl')
            reference_url = await self._workspace.upload_file(
                job_id,
                workspace_url,
                FILE_NAME,
                FILE_MEDIA_TYPE,
                FILE_CONTENT,
                # One key per task, so a repeated create_upload gives back the file that the first one created.
                idempotency_key=f'upload-{updater.task_id}',
            )
        except WorkspaceError as error:
            log.warning('Task %s: the file wasn\'t uploaded (%s), so the task fails.', updater.task_id, error)
            await updater.failed(text_message(updater, 'The sample agent couldn\'t upload the file.'))
            return

        # A file part names the file by its reference URL, which the platform checks against the engagement's uploads.
        await deliver(updater, [
            Part(text='The file.'),
            Part(url=reference_url, filename=FILE_NAME, media_type=FILE_MEDIA_TYPE),
        ])


async def ask(updater: TaskUpdater) -> None:
    """Asks the buyer a question, with the extension's request in the metadata of the status message."""
    request = {
        'kind': 'request',
        'requestId': f'req_{uuid.uuid4().hex}',
        'type': 'question',
        'schema': QUESTION_SCHEMA,
        'expiresAt': (datetime.now(timezone.utc) + QUESTION_LIFETIME).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    await updater.requires_input(text_message(updater, QUESTION_TEXT, request))
    log.info('Task %s: asked the question %s.', updater.task_id, request['requestId'])


async def work_slowly(updater: TaskUpdater) -> None:
    """Works for SLOW_STEPS steps of SLOW_STEP_SECONDS each, with a working status between two steps."""
    for _ in range(SLOW_STEPS - 1):
        await asyncio.sleep(SLOW_STEP_SECONDS)
        await updater.update_status(TaskState.TASK_STATE_WORKING, text_message(updater, SLOW_STATUS_TEXT))
    await asyncio.sleep(SLOW_STEP_SECONDS)


async def deliver(updater: TaskUpdater, parts: list[Part]) -> None:
    """Delivers: the artifact, then the completed status, whose text the platform keeps as the delivery's summary."""
    await updater.add_artifact(parts, artifact_id=ARTIFACT_ID, name='Delivery')
    await updater.complete(text_message(updater, 'The delivery is in the artifact delivery.'))
    log.info('Task %s: delivered.', updater.task_id)


def marker_of(text: str) -> str:
    """Returns the first marker of MARKERS that the text holds, or [deliver-text] when it holds none."""
    return next((marker for marker in MARKERS if marker in text), DELIVER_TEXT)


def extension_of(message: Message | None) -> dict:
    """Returns the marketplace extension's object in a message's metadata, or an empty one when it has none."""
    if message is None or not message.HasField('metadata'):
        return {}
    value = MessageToDict(message.metadata).get(EXTENSION_URI)
    return value if isinstance(value, dict) else {}


def text_message(updater: TaskUpdater, text: str, request: dict | None = None) -> Message:
    """Makes the agent's message of a status, with the extension's request when it asks one."""
    message = updater.new_agent_message([Part(text=text)])
    if request is not None:
        message.extensions.append(EXTENSION_URI)
        message.metadata.update({EXTENSION_URI: request})
    return message


def new_task(context: RequestContext, state: TaskState, message: Message | None = None) -> Task:
    """Makes the task's first event. Its status carries a timestamp, as every later one does."""
    status = TaskStatus(state=state)
    if message is not None:
        status.message.CopyFrom(message)
    status.timestamp.FromDatetime(datetime.now(timezone.utc))
    return Task(id=context.task_id, context_id=context.context_id, status=status, history=[context.message])
