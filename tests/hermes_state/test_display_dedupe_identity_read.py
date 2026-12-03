"""S4: the display read picks generation representatives from the durable identity, not from every row's content.

A compacted or rotated lineage holds superseded copies of the same logical message. The display projection shows one
row per message, yet it used to load every copy's content just to decide which to show. These tests pin that the
identity-keyed read projects byte-identically to the content-keyed one (the pre-change code path, run on the same
database as the oracle), reads content only for the rows it shows, and falls back to the content path whenever an
identity in scope is unusable.
"""

from __future__ import annotations

import contextlib

import pytest

import hermes_state_messages as hsm
from hermes_state import SessionDB

BIG = "x" * 32_768


@pytest.fixture
def db(tmp_path):
    handle = SessionDB(db_path=tmp_path / "state.db")
    yield handle
    handle.close()


def _content_path(db):
    """The pre-change display fetch: every row's content, deduped on content."""
    return lambda ids, *, with_session_id: db._dedupe_display_generations(
        db._fetch_conversation_rows(ids, hsm._DISPLAY_ACTIVE_CLAUSE, with_session_id=with_session_id))


def _display(db, sid):
    return db.get_messages_as_conversation(sid, include_ancestors=True, include_row_ids=True, include_compacted=True)


class _Rows(list):
    """A materialized result standing in for the cursor it was read from."""

    def fetchall(self):
        return list(self)

    def fetchone(self):
        return self[0] if self else None

    def close(self):
        pass


class _WatchedConn:
    """A read connection whose statements pass through ``on_execute(conn, sql, cursor)``."""

    def __init__(self, conn, on_execute):
        self._conn, self._on_execute = conn, on_execute

    def execute(self, sql, params=()):
        return self._on_execute(self._conn, sql, self._conn.execute(sql, params))

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _watch_reads(db, monkeypatch, on_execute):
    """Route every ``_read_ctx`` connection (the one door both the identity read and the content path read
    through) via ``on_execute``."""
    real = db._read_ctx

    @contextlib.contextmanager
    def watched():
        with real() as conn:
            yield _WatchedConn(conn, on_execute)

    monkeypatch.setattr(db, "_read_ctx", watched)


def _count_content_reads(db, monkeypatch):
    seen = {"rows": 0, "bytes": 0}

    def counting(_conn, sql, cursor):
        if " FROM messages " not in sql or "content" not in sql.split(" FROM ")[0]:
            return cursor
        rows = _Rows(cursor.fetchall())
        seen["rows"] += len(rows)
        seen["bytes"] += sum(len(str(r["content"] or "")) for r in rows)
        return rows

    _watch_reads(db, monkeypatch, counting)
    return seen


def _seed(db, sid, turns=6):
    db.create_session(sid, source="desktop")
    clock = iter(float(t) for t in range(1_000, 2_000))
    for turn in range(turns):
        db.append_message(sid, "user", content=f"ask {turn} {BIG}", timestamp=next(clock))
        db.append_message(sid, "assistant", content=f"reply {turn} {BIG}", timestamp=next(clock))


def _clone_generation(db, sid, count):
    """Archive the last ``count`` live rows in place and re-insert full-column copies as live rows: the shape a
    rotation or watermark clone leaves (same identity, a newer id, the older copy still visible as compacted)."""
    def do(conn):
        cols = [r[1] for r in conn.execute("PRAGMA table_info(messages)") if r[1] != "id"]
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM messages WHERE session_id = ? AND active = 1 ORDER BY id DESC LIMIT ?", (sid, count))]
        marks = ",".join("?" * len(ids))
        conn.execute(f"UPDATE messages SET active = 0, compacted = 1 WHERE id IN ({marks})", ids)
        select = ", ".join("1" if c == "active" else "0" if c == "compacted" else "NULL" if c == "display_order"
                           else c for c in cols)
        conn.execute(f"INSERT INTO messages ({', '.join(cols)}) SELECT {select} FROM messages "
                     f"WHERE id IN ({marks}) ORDER BY id", ids)
    db._execute_write(do)


def _display_row_count(db, sid):
    return db._read_one(f"SELECT COUNT(*) FROM messages WHERE session_id = ?{hsm._DISPLAY_ACTIVE_CLAUSE}", (sid,))[0]


def test_duplicate_generations_project_identically_while_reading_only_shown_content(db, monkeypatch):
    sid = "dupes"
    _seed(db, sid)
    _clone_generation(db, sid, count=6)  # three turns now exist twice
    rows_on_disk = _display_row_count(db, sid)

    with monkeypatch.context() as m:
        m.setattr(db, "_fetch_display_rows", _content_path(db))
        oracle_reads = _count_content_reads(db, m)
        expected = _display(db, sid)

    reads = _count_content_reads(db, monkeypatch)
    projected = _display(db, sid)

    assert projected == expected
    assert oracle_reads["rows"] == rows_on_disk
    assert reads["rows"] == len(projected) < rows_on_disk, (reads, len(projected), rows_on_disk)
    assert reads["bytes"] < oracle_reads["bytes"]


def test_lineage_without_duplicates_keeps_one_read_and_the_same_projection(db, monkeypatch):
    sid = "clean"
    _seed(db, sid)
    with monkeypatch.context() as m:
        m.setattr(db, "_fetch_display_rows", _content_path(db))
        expected = _display(db, sid)
    reads = _count_content_reads(db, monkeypatch)
    assert _display(db, sid) == expected
    assert reads["rows"] == _display_row_count(db, sid)


def test_unusable_identity_falls_back_to_the_content_path(db, monkeypatch):
    sid = "legacy"
    _seed(db, sid)
    _clone_generation(db, sid, count=6)
    with monkeypatch.context() as m:
        m.setattr(db, "_fetch_display_rows", _content_path(db))
        expected = _display(db, sid)
    db._execute_write(lambda conn: conn.execute(
        "UPDATE messages SET display_identity = NULL WHERE id = "
        "(SELECT MIN(id) FROM messages WHERE session_id = ?)", (sid,)))

    reads = _count_content_reads(db, monkeypatch)
    assert _display(db, sid) == expected
    assert reads["rows"] == _display_row_count(db, sid), "a NULL identity must read every row, as before"
    # A read never repairs: the backfill is a write and display reads stay read-only.
    assert db._read_one("SELECT COUNT(*) FROM messages WHERE session_id = ? AND display_identity IS NULL",
                        (sid,))[0] == 1


def test_a_generation_cloned_after_the_duplicate_probe_never_reaches_the_projection_undeduped(db, monkeypatch):
    """Regression (R3 review, blocker 3): the duplicate probe and the payload fetch were separate reads, so a
    generation cloned after the probe found no duplicate came back without dedupe. The projection must match the
    content path on one state of the lineage, before the clone or after it, never a mix of both."""
    sid = "racing"
    _seed(db, sid)
    with monkeypatch.context() as m:
        m.setattr(db, "_fetch_display_rows", _content_path(db))
        before = _display(db, sid)

    probes: list = []

    def clone_after_the_probe(conn, sql, cursor):
        if "HAVING COUNT(*) > 1" not in sql or probes:
            return cursor
        rows = _Rows(cursor.fetchall())  # the probe has answered
        probes.append(len(rows))
        assert conn is not db._conn, "the race needs a pooled reader beside the writer"
        _clone_generation(db, sid, count=6)
        return rows

    with monkeypatch.context() as m:
        _watch_reads(db, m, clone_after_the_probe)
        racing = _display(db, sid)
    with monkeypatch.context() as m:
        m.setattr(db, "_fetch_display_rows", _content_path(db))
        after = _display(db, sid)

    assert probes == [0], "the probe ran once, before the clone, and found no duplicate"
    assert after != before, "the clone must change what the content path shows"
    assert racing in (before, after), (len(racing), len(before), len(after))
