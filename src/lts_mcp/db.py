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
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

DEFAULT_SITE = os.environ.get("LTS_SITE", "https://lefttosolve.com").rstrip("/")
DEFAULT_REPO = os.environ.get("LTS_REPO", "lefttosolve2/open-math-agents")
DEFAULT_DB = Path(os.environ.get("LTS_DB", Path.home() / ".cache" / "lts-mcp" / "corpus.sqlite"))
USER_AGENT = "lts-mcp/0.1.0 (+https://github.com/hawktalktech/lts-mcp)"
SCHEMA_VERSION = 3


def http_get_json_conditional(
    url: str,
    etag: str | None = None,
    timeout: float = 20.0,
) -> tuple[Any, str | None, bool]:
    """GET JSON with optional If-None-Match ETag. Returns (data_or_None, etag, not_modified)."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            new_etag = resp.headers.get("ETag")
            return json.loads(raw.decode("utf-8", "replace")), new_etag, False
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            exc.close()
            return None, etag, True
        raise


def http_get_json(url: str, timeout: float = 20.0) -> Any:
    data, _, _ = http_get_json_conditional(url, timeout=timeout)
    return data


def http_get_text(url: str, timeout: float = 15.0, max_bytes: int = 65536) -> str:
    """GET UTF-8 text bounded to max_bytes (supports gzip, truncates cleanly if > max_bytes)."""
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be positive (got {max_bytes})")
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/plain, */*",
        "Accept-Encoding": "gzip",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes + 1)
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            try:
                raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, max_bytes + 1)
            except zlib.error as exc:
                raise ValueError(f"invalid gzip stream: {exc}") from exc
    if len(raw) > max_bytes:
        raw = raw[:max_bytes]
        # Avoid splitting a multi-byte UTF-8 sequence at the truncation boundary.
        cut = len(raw)
        while cut > 0 and (raw[cut - 1] & 0xC0) == 0x80 and (len(raw) - cut) < 3:
            cut -= 1
        if cut > 0 and (raw[cut - 1] & 0xC0) == 0xC0:
            lead = raw[cut - 1]
            expected = 2 if (lead & 0xE0) == 0xC0 else 3 if (lead & 0xF0) == 0xE0 else 4 if (lead & 0xF8) == 0xF0 else 1
            if (len(raw) - (cut - 1)) < expected:
                raw = raw[: cut - 1]
    return raw.decode("utf-8", "replace")


def connect(db_path: Path = DEFAULT_DB) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver < SCHEMA_VERSION:
        init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS solved_elsewhere_reports (
            id TEXT PRIMARY KEY,
            url TEXT NOT NULL DEFAULT ''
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
            solved_elsewhere INTEGER NOT NULL DEFAULT 0,
            solved_elsewhere_url TEXT NOT NULL DEFAULT '',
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
    cols = {row[1] for row in conn.execute("PRAGMA table_info(problems)").fetchall()}
    if "solved_elsewhere" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN solved_elsewhere INTEGER NOT NULL DEFAULT 0")
    if "solved_elsewhere_url" not in cols:
        conn.execute("ALTER TABLE problems ADD COLUMN solved_elsewhere_url TEXT NOT NULL DEFAULT ''")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def upsert_problems(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
    now: int | None = None,
    *,
    commit: bool = True,
) -> int:
    ts = int(time.time() if now is None else now)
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
    if commit:
        conn.commit()
    return len(rows)


def _extract_review_reason(val: Any) -> str:
    if isinstance(val, dict):
        return str(val.get("reason") or val.get("why") or "")
    return str(val or "")


def _collect_review_maps(
    open_review: dict[str, Any] | None = None,
    community_review: dict[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, str], set[str]]:
    flagged: dict[str, str] = {}
    known: dict[str, str] = {}
    confirmed: set[str] = set()
    # Process community_review first so maintainer open_review entries take precedence.
    for doc in (community_review or {}, open_review or {}):
        if not isinstance(doc, dict):
            continue
        raw_flagged = doc.get("flagged")
        if isinstance(raw_flagged, dict):
            for pid, val in raw_flagged.items():
                if not isinstance(pid, str) or not pid:
                    continue
                reason = _extract_review_reason(val)
                if reason or pid not in flagged:
                    flagged[pid] = reason
        raw_known = doc.get("known")
        if isinstance(raw_known, dict):
            for pid, val in raw_known.items():
                if not isinstance(pid, str) or not pid:
                    continue
                reason = _extract_review_reason(val)
                if reason or pid not in known:
                    known[pid] = reason
        raw_confirmed = doc.get("confirmed")
        if isinstance(raw_confirmed, dict):
            for pid in raw_confirmed.keys():
                if isinstance(pid, str) and pid:
                    confirmed.add(pid)
    return flagged, known, confirmed


def apply_review_maps(
    conn: sqlite3.Connection,
    open_review: dict[str, Any] | None = None,
    community_review: dict[str, Any] | None = None,
    *,
    reset_existing: bool = True,
) -> dict[str, int]:
    flagged, known, confirmed = _collect_review_maps(open_review, community_review)

    if reset_existing:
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


def apply_live_map(
    conn: sqlite3.Connection,
    map_doc: dict[str, Any] | None,
    *,
    commit: bool = True,
) -> dict[str, int]:
    """Apply `/api/map` (`{"live": {pid: count}, "solved": [pid, ...]}`) in a single transaction."""
    if not isinstance(map_doc, dict):
        return {"live_problems": 0, "solved_marked": 0, "solved_total": 0}
    raw_live = map_doc.get("live")
    live_rows: list[tuple[int, str]] = []
    live_count = 0
    if isinstance(raw_live, dict):
        for pid, cnt in raw_live.items():
            if not isinstance(pid, str) or not pid or isinstance(cnt, bool):
                continue
            try:
                val = int(cnt)
            except (TypeError, ValueError):
                continue
            live_count += 1
            if val > 0:
                live_rows.append((val, pid))

    raw_solved = map_doc.get("solved")
    solved_ids: list[str] = []
    if isinstance(raw_solved, list):
        solved_ids = [pid for pid in raw_solved if isinstance(pid, str) and pid]

    conn.execute("UPDATE problems SET live_agents = 0 WHERE live_agents != 0")
    if live_rows:
        conn.executemany("UPDATE problems SET live_agents = ? WHERE id = ?", live_rows)
    solved_marked = 0
    if solved_ids:
        cur = conn.executemany(
            "UPDATE problems SET solved = 1 WHERE id = ? AND solved != 1",
            [(pid,) for pid in solved_ids],
        )
        solved_marked = max(0, int(cur.rowcount))
    if commit:
        conn.commit()
    return {"live_problems": live_count, "solved_marked": solved_marked, "solved_total": len(solved_ids)}


def apply_solved_elsewhere(
    conn: sqlite3.Connection,
    doc: dict[str, Any] | None,
    *,
    commit: bool = True,
) -> dict[str, int]:
    """Apply `/api/solved-elsewhere` (`{"reports": {pid: {"url": ..., "at": ...}}}`) in one transaction."""
    if not isinstance(doc, dict):
        return {"solved_elsewhere": 0}
    raw_reports = doc.get("reports")
    rows: list[tuple[str, str]] = []
    if isinstance(raw_reports, dict):
        for pid, val in raw_reports.items():
            if not isinstance(pid, str) or not pid:
                continue
            if isinstance(val, dict):
                url = str(val.get("url") or "")
            elif isinstance(val, str):
                url = val
            else:
                url = ""
            rows.append((url, pid))

    conn.execute("DELETE FROM solved_elsewhere_reports")
    conn.execute(
        "UPDATE problems SET solved_elsewhere = 0, solved_elsewhere_url = '' "
        "WHERE solved_elsewhere != 0 OR solved_elsewhere_url != ''"
    )
    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO solved_elsewhere_reports(id, url) VALUES (?, ?)",
            [(pid, url) for url, pid in rows],
        )
        conn.executemany(
            "UPDATE problems SET solved_elsewhere = 1, solved_elsewhere_url = ? WHERE id = ?",
            rows,
        )
    if commit:
        conn.commit()
    return {"solved_elsewhere": len(rows)}


def refresh_fast(
    db_path: Path = DEFAULT_DB,
    site: str = DEFAULT_SITE,
) -> dict[str, Any]:
    """Refresh live agent counts, solved IDs, solved-elsewhere reports, and ledger via 3 fast GETs."""
    site = site.rstrip("/")
    now = int(time.time())
    errors: dict[str, str] = {}
    map_stats: dict[str, int] | None = None
    se_stats: dict[str, int] | None = None
    ledger_summary: dict[str, Any] | None = None

    def _fetch_dict(endpoint: str) -> dict[str, Any] | None:
        try:
            doc = http_get_json(f"{site}{endpoint}")
            if not isinstance(doc, dict):
                raise ValueError(f"invalid JSON object from {endpoint}")
            return doc
        except (urllib.error.URLError, ValueError, OSError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            errors[endpoint] = str(exc)
            return None

    map_doc = _fetch_dict("/api/map")
    se_doc = _fetch_dict("/api/solved-elsewhere")
    ledger_doc = _fetch_dict("/api/ledger")

    with closing(connect(db_path)) as conn:
        if map_doc is not None:
            map_stats = apply_live_map(conn, map_doc, commit=True)
        if se_doc is not None:
            se_stats = apply_solved_elsewhere(conn, se_doc, commit=True)
        meta_rows = [("last_fast_refresh", str(now))]
        if ledger_doc is not None:
            meta_rows.append(("ledger_json", json.dumps(ledger_doc, ensure_ascii=False)))
            ledger_summary = {
                k: ledger_doc[k]
                for k in ("latest_merge", "latestMerge", "count", "kinds")
                if k in ledger_doc
            }
            if not ledger_summary:
                ledger_summary = {"keys": list(ledger_doc.keys())[:10]}
        conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", meta_rows)
        conn.commit()

    out: dict[str, Any] = {
        "ok": not errors,
        "db_path": str(db_path),
        "refreshed_at": now,
        "live_problems": map_stats["live_problems"] if map_stats is not None else None,
        "solved_marked": map_stats["solved_marked"] if map_stats is not None else None,
        "solved_total": map_stats["solved_total"] if map_stats is not None else None,
        "solved_elsewhere": se_stats["solved_elsewhere"] if se_stats is not None else None,
        "ledger": ledger_summary,
    }
    if errors:
        out["errors"] = errors
    return out


def sync_corpus(
    db_path: Path = DEFAULT_DB,
    site: str = DEFAULT_SITE,
    repo: str = DEFAULT_REPO,
    max_pages: int = 20,
    page_size: int = 200,
    include_reviews: bool = True,
    kind: str = "open",
    offset: int = 0,
    workers: int = 4,
    include_fast_refresh: bool = False,
) -> dict[str, Any]:
    """Incrementally sync public problem metadata + ETag-cached review flags into local SQLite."""
    site = site.rstrip("/")
    page_size = max(1, min(int(page_size), 200))
    max_pages = max(0, int(max_pages))
    base_offset = max(0, int(offset))
    workers = max(1, min(int(workers), 6))
    kind_param = kind if kind in ("open", "known", "unformalized", "all") else "all"
    now = int(time.time())
    raw_stats = http_get_json(f"{site}/api/stats")
    stats = raw_stats if isinstance(raw_stats, dict) else {}
    total_synced = 0
    pages_fetched = 0

    def _fetch_page(page_offset: int) -> tuple[int, list[dict[str, Any]], int | None]:
        url = f"{site}/api/problems?kind={kind_param}&limit={page_size}&offset={page_offset}"
        data = http_get_json(url)
        items = data.get("items") if isinstance(data, dict) else None
        total_avail = data.get("total") if isinstance(data, dict) and isinstance(data.get("total"), int) else None
        return page_offset, (items if isinstance(items, list) else []), total_avail

    with closing(connect(db_path)) as conn:
        if max_pages > 0:
            first_offset, first_items, total_available = _fetch_page(base_offset)
            if first_items:
                total_synced += upsert_problems(conn, first_items, now=now, commit=False)
                pages_fetched += 1
                more_possible = len(first_items) >= page_size and (
                    total_available is None or first_offset + len(first_items) < total_available
                )
                if more_possible and max_pages > 1:
                    offsets = []
                    for p in range(1, max_pages):
                        off = base_offset + p * page_size
                        if total_available is not None and off >= total_available:
                            break
                        offsets.append(off)
                    if offsets:
                        if workers > 1 and len(offsets) > 1:
                            with ThreadPoolExecutor(max_workers=min(workers, len(offsets))) as pool:
                                page_results = list(pool.map(_fetch_page, offsets))
                        else:
                            page_results = [_fetch_page(off) for off in offsets]
                        for _, items, _ in page_results:
                            if not items:
                                break
                            total_synced += upsert_problems(conn, items, now=now, commit=False)
                            pages_fetched += 1
                            if len(items) < page_size:
                                break

        review_counts: dict[str, int] | None = None
        reviews_synced = False
        reviews_not_modified = False
        review_errors: list[str] = []
        meta_rows = [
            ("last_sync", str(now)),
            ("site", site),
            ("stats_json", json.dumps(stats)),
        ]

        if include_reviews:
            existing_meta_map = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            open_rev: dict[str, Any] = {}
            comm_rev: dict[str, Any] = {}
            open_state = "err"  # "ok" | "304" | "err"
            comm_state = "err"
            new_etags: dict[str, str] = {}
            for name, target, etag_key in (
                ("open_review.json", "open", "etag_open_review"),
                ("community_review.json", "comm", "etag_community_review"),
            ):
                url = f"https://raw.githubusercontent.com/{repo}/main/content/{name}"
                try:
                    doc, etag, not_mod = http_get_json_conditional(url, etag=existing_meta_map.get(etag_key))
                    if not_mod:
                        if target == "open":
                            open_state = "304"
                        else:
                            comm_state = "304"
                        continue
                    if not isinstance(doc, dict):
                        raise ValueError(f"invalid JSON object in {name}")
                    if etag:
                        new_etags[etag_key] = etag
                    if target == "open":
                        open_rev = doc
                        open_state = "ok"
                    else:
                        comm_rev = doc
                        comm_state = "ok"
                except (urllib.error.URLError, ValueError, OSError) as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        exc.close()
                    review_errors.append(f"{name}: {exc}")

            if open_state == "304" and comm_state == "304":
                reviews_synced = True
                reviews_not_modified = True
            elif open_state == "ok" and comm_state == "ok":
                review_counts = apply_review_maps(conn, open_rev, comm_rev, reset_existing=True)
                reviews_synced = True
                meta_rows.append(("review_counts_json", json.dumps(review_counts)))
                for k, v in new_etags.items():
                    meta_rows.append((k, v))
            elif open_state == "ok" or comm_state == "ok":
                # Preserve existing review flags from any 304/failed source instead of wiping them.
                apply_review_maps(
                    conn,
                    open_rev if open_state == "ok" else None,
                    comm_rev if comm_state == "ok" else None,
                    reset_existing=False,
                )
                if open_state in ("ok", "304") and comm_state in ("ok", "304"):
                    reviews_synced = True
                for k, v in new_etags.items():
                    meta_rows.append((k, v))

        if review_counts is None:
            existing_meta = conn.execute(
                "SELECT value FROM meta WHERE key = 'review_counts_json'"
            ).fetchone()
            if existing_meta:
                try:
                    parsed = json.loads(existing_meta["value"])
                    if isinstance(parsed, dict):
                        review_counts = {
                            "flagged": int(parsed.get("flagged", 0)),
                            "known": int(parsed.get("known", 0)),
                            "confirmed": int(parsed.get("confirmed", 0)),
                        }
                except (ValueError, TypeError):
                    review_counts = None
            if review_counts is None:
                row = conn.execute(
                    "SELECT COALESCE(SUM(flagged), 0), COALESCE(SUM(known), 0), COALESCE(SUM(confirmed), 0) FROM problems"
                ).fetchone()
                review_counts = {"flagged": int(row[0]), "known": int(row[1]), "confirmed": int(row[2])}

        conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", meta_rows)
        conn.commit()
        total_rows = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]

    out: dict[str, Any] = {
        "db_path": str(db_path),
        "synced_items": total_synced,
        "pages_fetched": pages_fetched,
        "kind": kind_param,
        "offset": base_offset,
        "total_indexed": total_rows,
        "review_counts": review_counts,
        "reviews_synced": reviews_synced,
        "reviews_not_modified": reviews_not_modified,
        "desk_online": stats.get("deskOnline"),
        "live_agents": stats.get("liveAgents"),
        "synced_at": now,
    }
    if review_errors:
        out["review_errors"] = review_errors
    if include_fast_refresh:
        out["fast_refresh"] = refresh_fast(db_path=db_path, site=site)
    return out


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_match_query(raw: str) -> str:
    """Convert an arbitrary user query string into a syntax-safe FTS5 MATCH expression."""
    cleaned = raw.replace("\x00", "").strip()
    if not cleaned or not any(ch.isalnum() for ch in cleaned):
        return ""
    tokens = cleaned.split()
    return " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens if tok)


def _build_problem_where(
    kind: str = "open",
    source: str = "",
    unflagged_only: bool = True,
    unclaimed_only: bool = True,
    unsolved_only: bool = True,
    max_difficulty: float | None = None,
    min_difficulty: float | None = None,
) -> tuple[list[str], list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if kind and kind != "all":
        where.append("p.kind = ?")
        params.append(kind)
    clean_source = source.replace("\x00", "")
    if clean_source:
        where.append("p.source LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(clean_source)}%")
    if unsolved_only:
        where.append("p.solved = 0 AND p.pending = 0")
    if unflagged_only:
        where.append("(p.flagged = 0 OR p.confirmed = 1) AND p.known = 0")
    if unsolved_only or unflagged_only:
        where.append("p.solved_elsewhere = 0")
    if unclaimed_only:
        where.append("p.claimed = 0 AND p.live_agents = 0")
    if max_difficulty is not None:
        where.append("(p.difficulty IS NOT NULL AND p.difficulty <= ?)")
        params.append(float(max_difficulty))
    if min_difficulty is not None:
        where.append("(p.difficulty IS NOT NULL AND p.difficulty >= ?)")
        params.append(float(min_difficulty))
    return where, params


def _execute_problem_search(
    conn: sqlite3.Connection,
    query: str = "",
    kind: str = "open",
    source: str = "",
    unflagged_only: bool = True,
    unclaimed_only: bool = True,
    unsolved_only: bool = True,
    max_difficulty: float | None = None,
    min_difficulty: float | None = None,
    limit: int | None = 20,
    count_only: bool = False,
) -> Any:
    where, params = _build_problem_where(
        kind=kind,
        source=source,
        unflagged_only=unflagged_only,
        unclaimed_only=unclaimed_only,
        unsolved_only=unsolved_only,
        max_difficulty=max_difficulty,
        min_difficulty=min_difficulty,
    )
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    select_sql = "COUNT(*)" if count_only else "p.*"
    order_limit_sql = "" if count_only else "ORDER BY p.difficulty IS NULL, p.difficulty ASC, p.id ASC LIMIT ?"
    clean_query = query.replace("\x00", "").strip()
    if not clean_query:
        sql = f"SELECT {select_sql} FROM problems p {where_sql} {order_limit_sql}"
        sql_params = params if count_only else [*params, limit]
        if count_only:
            return int(conn.execute(sql, sql_params).fetchone()[0])
        return [row_to_dict(r) for r in conn.execute(sql, sql_params).fetchall()]

    fts_query = _fts_match_query(clean_query)
    if fts_query:
        sql = f"""
            SELECT {select_sql} FROM problems p
            JOIN problems_fts f ON f.rowid = p.rowid
            {where_sql} {"AND" if where else "WHERE"} problems_fts MATCH ?
            {order_limit_sql}
        """
        sql_params = [*params, fts_query] if count_only else [*params, fts_query, limit]
        try:
            if count_only:
                return int(conn.execute(sql, sql_params).fetchone()[0])
            return [row_to_dict(r) for r in conn.execute(sql, sql_params).fetchall()]
        except sqlite3.OperationalError:
            pass

    # Fallback to parameterized LIKE matching for pure symbol queries (e.g. "≠") or exotic FTS5 issues.
    like_clauses = []
    like_params: list[Any] = list(params)
    tokens = clean_query.split() if fts_query else [clean_query]
    for tok in tokens:
        pat = f"%{_escape_like(tok)}%"
        like_clauses.append(
            "(p.id LIKE ? ESCAPE '\\' OR p.title LIKE ? ESCAPE '\\' OR p.source LIKE ? ESCAPE '\\' "
            "OR p.fields_json LIKE ? ESCAPE '\\' OR p.excerpt LIKE ? ESCAPE '\\')"
        )
        like_params.extend([pat, pat, pat, pat, pat])
    fallback_where_sql = "WHERE " + " AND ".join(where + like_clauses)
    sql = f"SELECT {select_sql} FROM problems p {fallback_where_sql} {order_limit_sql}"
    sql_params = like_params if count_only else [*like_params, limit]
    if count_only:
        return int(conn.execute(sql, sql_params).fetchone()[0])
    return [row_to_dict(r) for r in conn.execute(sql, sql_params).fetchall()]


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
    clamped = max(1, min(int(limit), 100))
    return _execute_problem_search(
        conn,
        query=query,
        kind=kind,
        source=source,
        unflagged_only=unflagged_only,
        unclaimed_only=unclaimed_only,
        unsolved_only=unsolved_only,
        max_difficulty=max_difficulty,
        min_difficulty=min_difficulty,
        limit=clamped,
    )


def query_problems_page(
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
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch up to `limit` matching problems plus a `has_more` flag using a single LIMIT+1 query."""
    clamped = max(1, min(int(limit), 100))
    rows = _execute_problem_search(
        conn,
        query=query,
        kind=kind,
        source=source,
        unflagged_only=unflagged_only,
        unclaimed_only=unclaimed_only,
        unsolved_only=unsolved_only,
        max_difficulty=max_difficulty,
        min_difficulty=min_difficulty,
        limit=clamped + 1,
    )
    has_more = len(rows) > clamped
    return rows[:clamped], has_more


def count_problems(
    conn: sqlite3.Connection,
    query: str = "",
    kind: str = "open",
    source: str = "",
    unflagged_only: bool = True,
    unclaimed_only: bool = True,
    unsolved_only: bool = True,
    max_difficulty: float | None = None,
    min_difficulty: float | None = None,
) -> int:
    """Count total problems matching the given filters and search query."""
    return _execute_problem_search(
        conn,
        query=query,
        kind=kind,
        source=source,
        unflagged_only=unflagged_only,
        unclaimed_only=unclaimed_only,
        unsolved_only=unsolved_only,
        max_difficulty=max_difficulty,
        min_difficulty=min_difficulty,
        count_only=True,
    )


def query_review_candidates(
    conn: sqlite3.Connection,
    source: str = "",
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Query solved, unconfirmed, unflagged, unknown, non-solved-elsewhere problems ordered by difficulty."""
    limit = max(1, min(int(limit), 20))
    where = [
        "p.solved = 1",
        "p.confirmed = 0",
        "p.flagged = 0",
        "p.known = 0",
        "p.solved_elsewhere = 0",
    ]
    params: list[Any] = []
    clean_source = (source or "").replace("\x00", "").strip()
    if clean_source:
        where.append("p.source LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(clean_source)}%")
    where_sql = "WHERE " + " AND ".join(where)
    sql = f"""
        SELECT p.* FROM problems p
        {where_sql}
        ORDER BY p.difficulty IS NULL, p.difficulty DESC, p.id ASC
        LIMIT ?
    """
    rows = conn.execute(sql, [*params, limit]).fetchall()
    return [row_to_dict(r) for r in rows]


def get_problem(conn: sqlite3.Connection, problem_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    return row_to_dict(row) if row else None


def get_solved_elsewhere(conn: sqlite3.Connection, problem_id: str) -> str | None:
    """Return the reported literature URL if problem_id is in solved_elsewhere_reports, else None."""
    row = conn.execute("SELECT url FROM solved_elsewhere_reports WHERE id = ?", (problem_id,)).fetchone()
    return str(row["url"]) if row is not None else None


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["fields"] = json.loads(d.pop("fields_json", "[]"))
    except ValueError:
        d["fields"] = []
    for flag in ("solved", "pending", "claimed", "flagged", "known", "confirmed", "solved_elsewhere"):
        d[flag] = bool(d.get(flag))
    return d


def cli_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sync Left to Solve public corpus into local SQLite.")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"SQLite path (default {DEFAULT_DB})")
    ap.add_argument("--site", default=DEFAULT_SITE)
    ap.add_argument("--max-pages", type=int, default=20, help="Pages of 200 problems to fetch (default 20 = 4000)")
    ap.add_argument("--kind", default="open", choices=("open", "known", "unformalized", "all"))
    ap.add_argument("--offset", type=int, default=0, help="Starting offset into /api/problems")
    ap.add_argument("--workers", type=int, default=4, help="Concurrent page fetchers (1-6, default 4)")
    ap.add_argument("--no-reviews", action="store_true")
    ap.add_argument("--fast-refresh", action="store_true", help="Also run fast 3-GET refresh (/api/map, /api/solved-elsewhere, /api/ledger)")
    a = ap.parse_args(argv)
    res = sync_corpus(
        db_path=a.db,
        site=a.site,
        max_pages=a.max_pages,
        include_reviews=not a.no_reviews,
        kind=a.kind,
        offset=a.offset,
        workers=a.workers,
        include_fast_refresh=a.fast_refresh,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
