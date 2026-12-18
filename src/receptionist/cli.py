"""Command line: uv run receptionist <command>."""

import argparse
import json
import logging
import os
import re
import sqlite3
from contextlib import closing

import anthropic
import uvicorn
from dotenv import load_dotenv

from receptionist import app, policy, setup, store
from receptionist.agent import Agent, model_from_env
from receptionist.clock import Clock
from receptionist.tools import Context
from receptionist.voice.call import Voice


def seed() -> None:
    store.DB_PATH.parent.mkdir(exist_ok=True)
    with closing(store.connect()) as conn:
        store.reset(conn, Clock().now())
        counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("customers", "visits", "sessions")}
    print(f"{store.DB_PATH.relative_to(store.ROOT)}: " + ", ".join(f"{n} {t}" for t, n in counts.items()))


def _check_setup() -> str:
    """Raises ValueError with what is missing to run the agent. Returns the model."""
    model = model_from_env()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise ValueError("set ANTHROPIC_API_KEY, in the environment or in .env")
    if not store.DB_PATH.exists():
        raise ValueError("there is no database yet: run `receptionist seed` first")
    if calendar_id := os.environ.get("GOOGLE_CALENDAR_ID"):
        from receptionist import calendar_google

        calendar_google.check(calendar_id)
        print("Visits also go to Google Calendar (GOOGLE_CALENDAR_ID is set).", flush=True)
    return model


def serve(host: str) -> None:
    """The web pages. On this machine only, unless host says otherwise (as in the container)."""
    model = _check_setup()
    print("Loading the speech models...", flush=True)
    voice = Voice.load()
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("receptionist").setLevel(logging.INFO)  # The timings of each voice turn
    # espeak warns "words count mismatch" on most sentences; the speech is fine, the warning only hides the timings
    logging.getLogger("phonemizer").setLevel(logging.ERROR)
    app.configure(anthropic.Anthropic(), model, Clock(), voice)
    uvicorn.run(app.app, host=host, port=app.PORT)


def chat(phone: str) -> None:
    """One session in the terminal. After each answer it shows what the audit log recorded."""
    model = _check_setup()
    clock = Clock()
    with closing(store.connect()) as conn:
        session_id = store.start_session(conn, phone, "chat", clock.now())
        agent = Agent(anthropic.Anthropic(), model, Context.for_session(conn, clock, policy.load(), session_id))
        print(f"Session {session_id}, {phone}, {model}, {clock.now():%A %Y-%m-%d %H:%M}. Ctrl+D ends it.")
        try:
            _converse(agent, conn, session_id)
        except (EOFError, KeyboardInterrupt):
            print()
        try:
            summary = agent.close()
        except anthropic.APIError as error:
            summary = None
            print(f"[the summary was not saved: {error}]")
        print(f"Summary: {summary or 'none'}\n{agent.usage}")


def _converse(agent: Agent, conn: sqlite3.Connection, session_id: int) -> None:
    """Runs until input() raises EOFError or KeyboardInterrupt."""
    logged = 0
    while True:
        text = input("You: ").strip()
        if not text:
            continue
        print("Agent: ", end="")
        try:
            for piece in agent.reply(text):
                if isinstance(piece, str):
                    print(piece, end="", flush=True)
        except anthropic.APIError as error:
            print(f"[API error, please try again: {error}]", end="")
        print()
        for row in conn.execute("SELECT * FROM audit_log WHERE session_id = ? AND id > ?", (session_id, logged)):
            logged = row["id"]
            status = json.loads(row["result"])["status"]
            rule = f" {row['rule']}" if row["rule"] else ""
            print(f"  [{row['tool']} {row['input']}: {row['decision']}{rule}, result: {status}]")


def _caller_id(text: str) -> str:
    if not re.fullmatch(store.PHONE, text):
        raise argparse.ArgumentTypeError("use the international format without spaces, as in +13125550111")
    return text


def main() -> None:
    load_dotenv(store.ROOT / ".env")  # What is already in the environment wins.
    parser = argparse.ArgumentParser(prog="receptionist")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="recreate the database with the synthetic data (erases the current one)")
    commands.add_parser("setup", help="download the speech models (SHA256 checked) and create the database if missing")
    serve_parser = commands.add_parser("serve", help=f"run the web pages on http://localhost:{app.PORT} (uses the paid API)")
    serve_parser.add_argument("--host", default="127.0.0.1", help="the address to listen on (default: this machine only)")
    chat_parser = commands.add_parser("chat", help="talk to the agent in the terminal (uses the paid API)")
    chat_parser.add_argument("--phone", required=True, type=_caller_id, help="caller ID, as in +13125550111")
    auth_parser = commands.add_parser("google-auth", help="sign in to Google Calendar in the browser and save the token")
    auth_parser.add_argument("--no-browser", action="store_true", help="only print the sign-in link")
    args = parser.parse_args()
    if args.command == "seed":
        seed()
        return
    if args.command == "setup":
        try:
            setup.run()
        except setup.SetupError as error:
            parser.exit(1, f"receptionist setup: {error}\n")
        return
    if args.command == "google-auth":
        from receptionist import calendar_google  # Only this command needs the Google libraries loaded.

        try:
            calendar_google.google_auth(open_browser=not args.no_browser)
        except ValueError as error:
            parser.error(str(error))
        print(f"Saved the token in {calendar_google.TOKEN_PATH.relative_to(store.ROOT)}")
        return
    try:
        if args.command == "serve":
            serve(args.host)
        else:
            chat(args.phone)
    except ValueError as error:
        parser.error(str(error))
