"""The web server: the customer's page with its chat WebSocket, and the staff page with its events.

It has no login, so it only listens on this machine. `receptionist serve` fills app.state and runs it.
"""

import asyncio
import json
import logging
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from functools import partial
from typing import Annotated, Literal
from urllib.parse import urlsplit

import anthropic
from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, WebSocketException, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import State
from starlette.requests import HTTPConnection, Request

from receptionist import approvals, audit, policy, store
from receptionist.agent import Agent
from receptionist.clock import Clock
from receptionist.events import bus
from receptionist.tools import Context
from receptionist.voice.call import Voice, spoken_turn
from receptionist.voice.stt import NotAudio

PORT = 8000
STATIC = store.ROOT / "static"
NEW_CALLERS = [f"+1312555{n:04}" for n in range(130, 200)]  # 555-0100 to 555-0199 are fictional numbers.
LOG_ROWS = 50
AGENDA = timedelta(days=7)  # Today and the six days after it.

log = logging.getLogger(__name__)

app = FastAPI(title="AI Receptionist")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def configure(client: anthropic.Anthropic, model: str, clock: Clock, voice: Voice) -> None:
    app.state.client = client
    app.state.voice = voice
    app.state.model = model
    app.state.clock = clock
    app.state.policy = policy.load()
    app.state.staff = os.environ.get("STAFF_NAME", "").strip() or "staff"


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


def _is_our_page(request: HTTPConnection) -> bool:
    """Browsers let any website send a POST or open a WebSocket to localhost, so check which page is asking."""
    return urlsplit(request.headers.get("origin", "")).hostname in ("localhost", "127.0.0.1")


def _our_post(request: Request) -> None:
    if not _is_our_page(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN)


def _our_socket(ws: WebSocket) -> None:
    if not _is_our_page(ws):
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION)


@app.get("/staff")
def staff() -> FileResponse:
    return FileResponse(STATIC / "staff.html")


@app.get("/api/approvals")
def pending(request: Request) -> dict:
    """The requests waiting for a decision, and the name that goes in the log with it."""
    state = request.app.state
    with closing(store.connect()) as conn:
        return {"staff": state.staff, "requests": approvals.pending(conn, state.clock, state.policy)}


@app.post("/api/approvals/{approval_id}/{decision}", dependencies=[Depends(_our_post)])
def decide(request: Request, approval_id: int, decision: Literal["approve", "reject"]) -> dict:
    """The result of the tool, which is "failed" if an approved request is no longer possible."""
    state = request.app.state
    run = approvals.approve if decision == "approve" else approvals.reject
    with closing(store.connect()) as conn:
        try:
            return run(conn, state.clock, state.policy, approval_id, state.staff)
        except approvals.NotPending as error:
            raise HTTPException(status.HTTP_409_CONFLICT, "This request was already decided.") from error


@app.get("/api/log")
def log_rows() -> list[dict]:
    with closing(store.connect()) as conn:
        return audit.latest(conn, LOG_ROWS)


@app.get("/api/visits")
def agenda(request: Request) -> list[dict]:
    """The booked visits of the next days, in order. Today's stay on the list after they end."""
    today = request.app.state.clock.now().date()
    with closing(store.connect()) as conn:
        rows = conn.execute(
            'SELECT visits.id, service, start, "end", kind, customer_phone, name AS customer_name'
            " FROM visits JOIN customers ON customers.phone = customer_phone"
            " WHERE status = 'booked' AND \"end\" > ? AND start < ? ORDER BY start, visits.id",
            (f"{today}T00:00", f"{today + AGENDA}T00:00"),
        )
        return [dict(row) for row in rows]


class Conversation:
    """One session. All of it runs in one thread, which the SQLite connection requires.

    With a voice, the answers are also spoken, and the caller can speak or type.
    """

    def __init__(self, state: State, phone: str, voice: Voice | None = None):
        self._conn = store.connect()
        self._voice = voice
        session_id = store.start_session(self._conn, phone, "voice" if voice else "chat", state.clock.now())
        ctx = Context.for_session(self._conn, state.clock, state.policy, session_id)
        self._agent = Agent(state.client, state.model, ctx)

    def answer(self, utterance: str | bytes) -> Iterator[dict]:
        """The messages for the page: those of spoken_turn with a voice, else pieces of text; an error
        if the API failed or the audio could not be read; and the end."""
        try:
            if self._voice:
                yield from spoken_turn(self._voice, self._agent.reply, utterance)
            else:
                for piece in self._agent.reply(utterance):
                    if isinstance(piece, str):
                        yield {"type": "text", "text": piece}
        except (anthropic.APIError, NotAudio) as error:
            log.warning("The answer failed: %s", error)
            yield {"type": "error"}
        yield {"type": "done"}

    def staff_decided(self, decision: dict) -> list[dict]:
        """Remember the decision. With a voice, the audio of the message the caller was just shown."""
        self._agent.staff_decided(decision)
        return list(self._voice.speak(decision["message"], "notice")) if self._voice else []

    def close(self) -> None:
        """Save the summary for the customer's next session."""
        with closing(self._conn):
            try:
                self._agent.close()
            except anthropic.APIError as error:
                log.warning("The summary was not saved: %s", error)


@app.websocket("/ws/chat", dependencies=[Depends(_our_socket)])
async def chat(ws: WebSocket, phone: Annotated[str, Query(pattern=store.PHONE)]) -> None:
    """One conversation, from the connection until the page sends "end" or goes away.

    The page sends {"type": "text", "text": ...} and gets the messages of Conversation.answer. When
    staff decide on a request of this customer, it also gets {"type": "notice", "text": ...}, never in
    the middle of an answer. After "end", the server closes the connection once the summary is saved.
    """
    await _converse(ws, phone, None)


@app.websocket("/ws/voice", dependencies=[Depends(_our_socket)])
async def call(ws: WebSocket, phone: Annotated[str, Query(pattern=store.PHONE)]) -> None:
    """A call: as /ws/chat, and the page can also send what the caller said as a binary message,
    one WAV per utterance (16 kHz mono).

    Answers come as in voice.call.spoken_turn. Each {"type": "audio", ...} message is followed by a
    binary message with its WAV. A notice is followed by its audio, with "kind": "notice".
    """
    await _converse(ws, phone, ws.app.state.voice)


async def _converse(ws: WebSocket, phone: str, voice: Voice | None) -> None:
    turn = asyncio.Lock()  # Held while the agent answers or a notice is sent.

    async def send_notices(queue: asyncio.Queue) -> None:
        while True:
            event = await queue.get()
            if event["type"] != "decision" or event["phone"] != phone:
                continue
            async with turn:
                try:
                    await ws.send_json({"type": "notice", "text": event["message"]})
                except WebSocketDisconnect:
                    return  # Not told, so the note on the record is what remains.
                try:
                    for message in await run(conversation.staff_decided, event):
                        await _send(ws, message)
                except WebSocketDisconnect:
                    return

    await ws.accept()
    with ThreadPoolExecutor(max_workers=1) as thread, bus.subscribe() as queue:
        run = partial(asyncio.get_running_loop().run_in_executor, thread)
        conversation = await run(Conversation, ws.app.state, phone, voice)
        notices = asyncio.create_task(send_notices(queue))
        try:
            while (utterance := await _receive(ws, voice is not None)) is not None:
                async with turn:
                    answer = conversation.answer(utterance)
                    try:
                        while event := await run(next, answer, None):
                            await _send(ws, event)
                    except WebSocketDisconnect:
                        await run(list, answer)  # The page is gone, but what the customer asked for still gets done.
                        return
        except WebSocketDisconnect:
            return
        finally:
            async with turn:  # A notice already sent is remembered before the summary is written.
                notices.cancel()
            await run(conversation.close)
    await ws.close()


async def _receive(ws: WebSocket, audio: bool) -> str | bytes | None:
    """What the caller said next: text, a WAV if audio is accepted, or None when the page sends "end"."""
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code", status.WS_1000_NORMAL_CLOSURE))
        if message.get("bytes") is not None:
            if audio:
                return message["bytes"]
            continue
        data = json.loads(message["text"])
        if data.get("type") != "text":
            return None
        if text := data["text"].strip():
            return text


async def _send(ws: WebSocket, message: dict) -> None:
    """JSON, and the WAV after it in a binary message if there is one."""
    wav = message.pop("wav", None)
    await ws.send_json(message)
    if wav is not None:
        await ws.send_bytes(wav)


@app.websocket("/ws/events", dependencies=[Depends(_our_socket)])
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
