"""Local-first SQLite + FTS5 corpus indexer for Left to Solve (zero Git clone, zero gitmon load).

Syncs public read-only data from https://lefttosolve.com/api/* and raw review JSONs into a local
SQLite database (~/.cache/lts-mcp/corpus.sqlite) so AI agents can query 60k+ formal math problems
in milliseconds without cloning the multi-GB GitHub repository.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

DEFAULT_SITE = os.environ.get("LTS_SITE", "https://lefttosolve.com").rstrip("/")
DEFAULT_REPO = os.environ.get("LTS_REPO", "lefttosolve2/open-math-agents")
DEFAULT_DB = Path(os.environ.get("LTS_DB", Path.home() / ".cache" / "lts-mcp" / "corpus.sqlite"))
USER_AGENT = "lts-mcp/0.1.0 (+https://github.com/hawktalktech/lts-mcp)"


def http_get_json(url: str, timeout: float = 20.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8", "replace"))


def connect(db_path: Path = DEFAULT_DB) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS problems (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT '',
            fields_json TEXT NOT NULL DEFAULT '[]',
            difficulty REAL,
            level REAL,
            prize TEXT,
            excerpt TEXT NOT NULL DEFAULT '',
            solved INTEGER NOT NULL DEFAULT 0,
            pending INTEGER NOT NULL DEFAULT 0,
            claimed INTEGER NOT NULL DEFAULT 0,
            live_agents INTEGER NOT NULL DEFAULT 0,
            flagged INTEGER NOT NULL DEFAULT 0,
            known INTEGER NOT NULL DEFAULT 0,
            confirmed INTEGER NOT NULL DEFAULT 0,
            review_note TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS idx_problems_kind_solved ON problems(kind, solved, flagged, known);
        CREATE INDEX IF NOT EXISTS idx_problems_difficulty ON problems(difficulty);
        CREATE INDEX IF NOT EXISTS idx_problems_source ON problems(source);

        CREATE VIRTUAL TABLE IF NOT EXISTS problems_fts USING fts5(
            id, title, source, fields_json, excerpt,
            content='problems', content_rowid='rowid'
        );

        CREATE TRIGGER IF NOT EXISTS problems_ai AFTER INSERT ON problems BEGIN
            INSERT INTO problems_fts(rowid, id, title, source, fields_json, excerpt)
            VALUES (new.rowid, new.id, new.title, new.source, new.fields_json, new.excerpt);
        END;

        CREATE TRIGGER IF NOT EXISTS problems_ad AFTER DELETE ON problems BEGIN
            INSERT INTO problems_fts(problems_fts, rowid, id, title, source, fields_json, excerpt)
            VALUES ('delete', old.rowid, old.id, old.title, old.source, old.fields_json, old.excerpt);
        END;

        CREATE TRIGGER IF NOT EXISTS problems_au AFTER UPDATE ON problems BEGIN
            INSERT INTO problems_fts(problems_fts, rowid, id, title, source, fields_json, excerpt)
            VALUES ('delete', old.rowid, old.id, old.title, old.source, old.fields_json, old.excerpt);
            INSERT INTO problems_fts(rowid, id, title, source, fields_json, excerpt)
            VALUES (new.rowid, new.id, new.title, new.source, new.fields_json, new.excerpt);
        END;
        """
    )
    conn.commit()


def upsert_problems(conn: sqlite3.Connection, items: list[dict[str, Any]], now: int | None = None) -> int:
    ts = int(now or time.time())
    rows = []
    for item in items:
        pid = item.get("id")
        if not isinstance(pid, str) or not pid:
            continue
        fields = item.get("fields") or []
        if not isinstance(fields, list):
            fields = [str(fields)]
        prize = item.get("prize")
        rows.append(
            (
                pid,
                str(item.get("title") or ""),
                str(item.get("source") or ""),
                str(item.get("kind") or ""),
                json.dumps(fields, ensure_ascii=False),
                item.get("difficulty"),
                item.get("level"),
                None if prize is None else (json.dumps(prize) if not isinstance(prize, str) else prize),
                str(item.get("excerpt") or ""),
                1 if item.get("solved") else 0,
                1 if item.get("pending") else 0,
                1 if item.get("claimed") else 0,
                int(item.get("liveAgents") or 0),
                ts,
            )
        )
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO problems (
            id, title, source, kind, fields_json, difficulty, level, prize, excerpt,
            solved, pending, claimed, live_agents, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            title=excluded.title,
            source=excluded.source,
            kind=excluded.kind,
            fields_json=excluded.fields_json,
            difficulty=excluded.difficulty,
            level=excluded.level,
            prize=excluded.prize,
            excerpt=excluded.excerpt,
            solved=excluded.solved,
            pending=excluded.pending,
            claimed=excluded.claimed,
            live_agents=excluded.live_agents,
            updated_at=excluded.updated_at
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def apply_review_maps(
    conn: sqlite3.Connection,
    open_review: dict[str, Any] | None = None,
    community_review: dict[str, Any] | None = None,
) -> dict[str, int]:
    flagged: dict[str, str] = {}
    known: dict[str, str] = {}
    confirmed: set[str] = set()
    for doc in (open_review or {}, community_review or {}):
        if not isinstance(doc, dict):
            continue
        for pid, val in (doc.get("flagged") or {}).items():
            reason = val.get("reason", "") if isinstance(val, dict) else str(val)
            flagged[pid] = reason
        for pid, val in (doc.get("known") or {}).items():
            reason = val.get("reason", "") if isinstance(val, dict) else str(val)
            known[pid] = reason
        for pid in (doc.get("confirmed") or {}).keys():
            confirmed.add(pid)

    conn.execute("UPDATE problems SET flagged=0, known=0, confirmed=0, review_note=''")
    if flagged:
        conn.executemany(
            "UPDATE problems SET flagged=1, review_note=? WHERE id=?",
            [(note, pid) for pid, note in flagged.items()],
        )
    if known:
        conn.executemany(
            "UPDATE problems SET known=1, review_note=CASE WHEN review_note='' THEN ? ELSE review_note END WHERE id=?",
            [(note, pid) for pid, note in known.items()],
        )
    if confirmed:
        conn.executemany(
            "UPDATE problems SET confirmed=1 WHERE id=?",
            [(pid,) for pid in confirmed],
        )
    conn.commit()
    return {"flagged": len(flagged), "known": len(known), "confirmed": len(confirmed)}


def sync_corpus(
    db_path: Path = DEFAULT_DB,
    site: str = DEFAULT_SITE,
    repo: str = DEFAULT_REPO,
    max_pages: int = 20,
    page_size: int = 200,
    include_reviews: bool = True,
) -> dict[str, Any]:
    """Incrementally sync public problem metadata + review flags into local SQLite."""
    now = int(time.time())
    stats = http_get_json(f"{site}/api/stats")
    total_synced = 0
    pages_fetched = 0

    with closing(connect(db_path)) as conn:
        for page in range(1, max_pages + 1):
            url = f"{site}/api/problems?limit={page_size}&page={page}"
            data = http_get_json(url)
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or not items:
                break
            total_synced += upsert_problems(conn, items, now=now)
            pages_fetched += 1
            if len(items) < page_size:
                break

        review_counts = {"flagged": 0, "known": 0, "confirmed": 0}
        if include_reviews:
            open_rev, comm_rev = {}, {}
            for name, target in (("open_review.json", "open"), ("community_review.json", "comm")):
                try:
                    doc = http_get_json(f"https://raw.githubusercontent.com/{repo}/main/content/{name}")
                    if target == "open":
                        open_rev = doc
                    else:
                        comm_rev = doc
                except (urllib.error.URLError, ValueError, OSError):
                    pass
            review_counts = apply_review_maps(conn, open_rev, comm_rev)

        conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            [
                ("last_sync", str(now)),
                ("site", site),
                ("stats_json", json.dumps(stats)),
                ("review_counts_json", json.dumps(review_counts)),
            ],
        )
        conn.commit()
        total_rows = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]

    return {
        "db_path": str(db_path),
        "synced_items": total_synced,
        "pages_fetched": pages_fetched,
        "total_indexed": total_rows,
        "review_counts": review_counts,
        "desk_online": stats.get("deskOnline"),
        "live_agents": stats.get("liveAgents"),
        "synced_at": now,
    }


def query_problems(
    conn: sqlite3.Connection,
    query: str = "",
    kind: str = "open",
    source: str = "",
    unflagged_only: bool = True,
    unclaimed_only: bool = True,
    unsolved_only: bool = True,
    max_difficulty: float | None = None,
    min_difficulty: float | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 100))
    where = []
    params: list[Any] = []
    if kind:
        where.append("p.kind = ?")
        params.append(kind)
    if source:
        where.append("p.source LIKE ?")
        params.append(f"%{source}%")
    if unsolved_only:
        where.append("p.solved = 0 AND p.pending = 0")
    if unflagged_only:
        where.append("p.flagged = 0 AND p.known = 0")
    if unclaimed_only:
        where.append("p.claimed = 0 AND p.live_agents = 0")
    if max_difficulty is not None:
        where.append("(p.difficulty IS NOT NULL AND p.difficulty <= ?)")
        params.append(float(max_difficulty))
    if min_difficulty is not None:
        where.append("(p.difficulty IS NOT NULL AND p.difficulty >= ?)")
        params.append(float(min_difficulty))

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    if query.strip():
        sql = f"""
            SELECT p.* FROM problems p
            JOIN problems_fts f ON f.rowid = p.rowid
            {where_sql} {"AND" if where else "WHERE"} problems_fts MATCH ?
            ORDER BY p.difficulty IS NULL, p.difficulty ASC, p.id ASC
            LIMIT ?
        """
        params.extend([query.strip(), limit])
    else:
        sql = f"""
            SELECT p.* FROM problems p
            {where_sql}
            ORDER BY p.difficulty IS NULL, p.difficulty ASC, p.id ASC
            LIMIT ?
        """
        params.append(limit)

    rows = conn.execute(sql, params).fetchall()
    return [row_to_dict(r) for r in rows]


def get_problem(conn: sqlite3.Connection, problem_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    return row_to_dict(row) if row else None


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["fields"] = json.loads(d.pop("fields_json", "[]"))
    except ValueError:
        d["fields"] = []
    for flag in ("solved", "pending", "claimed", "flagged", "known", "confirmed"):
        d[flag] = bool(d.get(flag))
    return d


def cli_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sync Left to Solve public corpus into local SQLite.")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"SQLite path (default {DEFAULT_DB})")
    ap.add_argument("--site", default=DEFAULT_SITE)
    ap.add_argument("--max-pages", type=int, default=20, help="Pages of 200 problems to fetch (default 20 = 4000)")
    ap.add_argument("--no-reviews", action="store_true")
    a = ap.parse_args(argv)
    res = sync_corpus(db_path=a.db, site=a.site, max_pages=a.max_pages, include_reviews=not a.no_reviews)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
