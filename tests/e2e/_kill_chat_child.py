"""The chat UI's send as a process of its own, to be killed (PRD-025 STORY-013).

Run by `tests/e2e/test_kill_mid_stream.py`; no browser and no Reflex server. It enters
the API's lifespan (configuration, `init_db`, the journal drainer), builds a signed-in
`ChatState` and runs its real `send` handler, so the path is `_do_send` -> `QueueSink`
-> `run_in_pipeline` -> the pipeline -> the provider adapter -> the stub. Only
`ChatState._apply_batch` is wrapped, calling through, to report on stdout:

    pid <os.getpid()>
    completion <completion_id>     the commit, before any content
    content                        the first non-empty content reached the state
    finished                       the send ended: the parent was too late to kill it

The token travels in `KILL_CHILD_TOKEN`, so it is in no command line.
"""

import asyncio
import os
import sys

from app.main import app, lifespan
from app.services.delivery import CommittedEvent, ContentEvent
from chat_ui.chat_ui import state as state_module


def _say(*words) -> None:
    print(*words, flush=True)


async def main(user_id: str, model: str, prompt: str) -> None:
    real = state_module.ChatState._apply_batch
    content_seen = False

    async def apply_batch(self, batch):
        nonlocal content_seen
        await real(self, batch)
        for event in batch:
            if isinstance(event, CommittedEvent):
                _say("completion", event.completion_id)
            elif isinstance(event, ContentEvent) and event.text and not content_seen:
                content_seen = True
                _say("content")

    state_module.ChatState._apply_batch = apply_batch
    async with lifespan(app):
        state = state_module.ChatState(_reflex_internal_init=True)
        state.user_id = user_id
        state._token = os.environ["KILL_CHILD_TOKEN"]
        state.selected_model = model
        state.input_text = prompt
        await type(state).event_handlers["send"].fn(state)
    _say("finished")


if __name__ == "__main__":
    _say("pid", os.getpid())
    asyncio.run(main(*sys.argv[1:4]))
