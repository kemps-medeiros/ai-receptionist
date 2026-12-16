"""The web server: the customer's page, the chat WebSocket and the events WebSocket.

It has no login, so it only listens on this machine. `receptionist serve` fills app.state and runs it.
"""

import asyncio
import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from typing import Annotated
from urllib.parse import urlsplit

import anthropic
from fastapi import Depends, FastAPI, Query, WebSocket, WebSocketDisconnect, WebSocketException, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import State

from receptionist import policy, store
from receptionist.agent import Agent
from receptionist.clock import Clock
from receptionist.events import bus
from receptionist.tools import Context

PORT = 8000
STATIC = store.ROOT / "static"
NEW_CALLERS = [f"+1312555{n:04}" for n in range(130, 200)]  # 555-0100 to 555-0199 are fictional numbers.

log = logging.getLogger(__name__)

app = FastAPI(title="AI Receptionist")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def configure(client: anthropic.Anthropic, model: str, clock: Clock) -> None:
    app.state.client = client
    app.state.model = model
    app.state.clock = clock
    app.state.policy = policy.load()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/api/callers")
def callers() -> dict:
    """Who can be calling: the customers on file, and a number that never called (None if all did)."""
    with closing(store.connect()) as conn:
        customers = [dict(row) for row in conn.execute("SELECT phone, name FROM customers ORDER BY name")]
        known = {row[0] for row in conn.execute("SELECT phone FROM customers UNION SELECT customer_phone FROM sessions")}
    return {"customers": customers, "new_caller": next((p for p in NEW_CALLERS if p not in known), None)}


def _same_machine(ws: WebSocket) -> None:
    """Browsers let any website open a WebSocket to localhost, so check which page is asking."""
    if urlsplit(ws.headers.get("origin", "")).hostname not in ("localhost", "127.0.0.1"):
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION)


class Conversation:
    """One session. All of it runs in one thread, which the SQLite connection requires."""

    def __init__(self, state: State, phone: str):
        self._conn = store.connect()
        session_id = store.start_session(self._conn, phone, "chat", state.clock.now())
        ctx = Context.for_session(self._conn, state.clock, state.policy, session_id)
        self._agent = Agent(state.client, state.model, ctx)

    def answer(self, text: str) -> Iterator[dict]:
        """The messages for the page: pieces of text, an error if the API failed, and the end."""
        try:
            for piece in self._agent.reply(text):
                yield {"type": "text", "text": piece}
        except anthropic.APIError as error:
            log.warning("The answer failed: %s", error)
            yield {"type": "error"}
        yield {"type": "done"}

    def close(self) -> None:
        """Save the summary for the customer's next session."""
        with closing(self._conn):
            try:
                self._agent.close()
            except anthropic.APIError as error:
                log.warning("The summary was not saved: %s", error)


@app.websocket("/ws/chat", dependencies=[Depends(_same_machine)])
async def chat(ws: WebSocket, phone: Annotated[str, Query(pattern=store.PHONE)]) -> None:
    """One conversation, from the connection until the page sends "end" or goes away.

    The page sends {"type": "text", "text": ...} and gets the messages of Conversation.answer. After
    "end", the server closes the connection once the summary is saved.
    """
    await ws.accept()
    with ThreadPoolExecutor(max_workers=1) as thread:
        run = partial(asyncio.get_running_loop().run_in_executor, thread)
        conversation = await run(Conversation, ws.app.state, phone)
        try:
            while (message := await ws.receive_json()).get("type") == "text":
                if not (text := message["text"].strip()):
                    continue
                answer = conversation.answer(text)
                try:
                    while event := await run(next, answer, None):
                        await ws.send_json(event)
                except WebSocketDisconnect:
                    await run(list, answer)  # The page is gone, but what the customer asked for still gets done.
                    return
        except WebSocketDisconnect:
            return
        finally:
            await run(conversation.close)
    await ws.close()


@app.websocket("/ws/events", dependencies=[Depends(_same_machine)])
async def events(ws: WebSocket) -> None:
    """Everything on the bus, as it happens, for the staff page."""

    async def send(queue: asyncio.Queue) -> None:
        while True:
            await ws.send_json(await queue.get())

    with bus.subscribe() as queue:
        await ws.accept()
        sender = asyncio.create_task(send(queue))
        async for _ in ws.iter_text():  # Nothing is expected. It ends when the page goes away.
            pass
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
