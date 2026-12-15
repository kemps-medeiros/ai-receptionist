"""Command line: uv run receptionist <command>."""

import argparse
from contextlib import closing

from receptionist import store
from receptionist.clock import Clock


def seed() -> None:
    store.DB_PATH.parent.mkdir(exist_ok=True)
    with closing(store.connect()) as conn:
        store.reset(conn, Clock().now())
        counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("customers", "visits", "sessions")}
    print(f"{store.DB_PATH.relative_to(store.ROOT)}: " + ", ".join(f"{n} {t}" for t, n in counts.items()))


def main() -> None:
    parser = argparse.ArgumentParser(prog="receptionist")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="recreate the database with the synthetic data (erases the current one)")
    parser.parse_args()
    seed()
