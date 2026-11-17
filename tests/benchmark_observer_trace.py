"""Compare two Rodex trace readers on the same bounded read-only catalog snapshot."""

from __future__ import annotations

import argparse
import importlib.util
import sqlite3
import time
from pathlib import Path

from rodex_registry import agent_trace_reader as installed
from rodex_sql import open_rodex_read_transaction


def read_syscalls() -> int:
    with Path("/proc/self/io").open() as counters:
        return next(int(line.split()[1]) for line in counters if line.startswith("syscr:"))


def measure(connection, sql, parameters, label, seconds):
    # Give each query a cold connection page cache inside the same WAL snapshot.
    connection.execute("PRAGMA shrink_memory")
    deadline = time.monotonic() + seconds
    connection.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
    before = read_syscalls()
    start = time.process_time()
    try:
        rows = connection.execute(sql, parameters).fetchall()
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
            raise
        rows = None
    finally:
        connection.set_progress_handler(None, 0)
    outcome = "time limit reached" if rows is None else f"{len(rows)} events"
    print(f"{label}  {time.process_time() - start:.4f} CPU seconds  {read_syscalls() - before} read syscalls  {outcome}")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("session", type=int)
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1] / "src/rodex_registry/agent_trace_reader.py"
    spec = importlib.util.spec_from_file_location("rodex_registry.checkout_trace_reader", source)
    assert spec and spec.loader
    checkout = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checkout)
    suffix = " WHERE events.rodex_sessions_id = ? AND events.id > ? ORDER BY events.id LIMIT ?"
    print(f"SQLite {sqlite3.sqlite_version}")
    with open_rodex_read_transaction(args.database) as connection:
        # Select a small recent page without counting or sorting the full history.
        recent = connection.execute(
            f"SELECT id FROM {installed.RODEX_SESSIONS_AGENT_TRACE_EVENTS_TABLE} "
            "WHERE rodex_sessions_id = ? ORDER BY id DESC LIMIT 32",
            (args.session,),
        ).fetchall()
        if not recent:
            parser.error("session has no published trace events")
        parameters = (args.session, recent[-1][0] - 1, 32)
        pages = []
        for label, reader in (("installed", installed), ("checkout", checkout)):
            sql = reader._TRACE_EVENT_SELECT + suffix
            for *_rest, detail in connection.execute("EXPLAIN QUERY PLAN " + sql, parameters):
                if "item_aliases" in detail:
                    print(label, detail)
            pages.append(measure(connection, sql, parameters, label, 3))
        if all(page is not None for page in pages):
            if pages[0] != pages[1]:
                raise SystemExit("page contents differed")
            print("page contents identical")


if __name__ == "__main__":
    main()
