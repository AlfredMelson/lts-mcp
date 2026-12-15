"""Self-update check and pip upgrade helpers for lts-mcp (pure Python stdlib)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
from contextlib import closing
from pathlib import Path
from typing import Any

from . import __version__
from .db import DEFAULT_DB, connect, http_get_json

UPDATE_REPO = os.environ.get("LTS_UPDATE_REPO", "hawktalktech/lts-mcp")


def parse_version(v: str) -> tuple[int, ...]:
    """Parse a version string (stripping optional leading 'v') into a tuple of ints."""
    cleaned = str(v or "").strip().lstrip("vV")
    if not cleaned:
        return ()
    parts: list[int] = []
    for seg in cleaned.split("."):
        digits = ""
        for ch in seg:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _version_key(v: str) -> tuple[int, ...]:
    parts = list(parse_version(v))
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def check_for_update(
    db_path: Path = DEFAULT_DB,
    repo: str = UPDATE_REPO,
    force: bool = False,
    ttl_seconds: int = 86400,
) -> dict[str, Any]:
    """Check GitHub releases/tags for a newer lts-mcp version, cached in SQLite meta."""
    repo = (repo or UPDATE_REPO).strip()
    upgrade_cmd = f"pip install --upgrade git+https://github.com/{repo}.git"
    now = int(time.time())

    if not force:
        try:
            with closing(connect(db_path)) as conn:
                row = conn.execute("SELECT value FROM meta WHERE key = 'update_check_json'").fetchone()
            if row:
                cached = json.loads(row[0])
                if (
                    isinstance(cached, dict)
                    and cached.get("current") == __version__
                    and cached.get("upgrade_cmd") == upgrade_cmd
                    and (now - int(cached.get("checked_at", 0))) < ttl_seconds
                ):
                    return cached
        except (sqlite3.Error, ValueError, TypeError, OSError):
            pass

    latest_raw: str | None = None
    try:
        try:
            rel = http_get_json(f"https://api.github.com/repos/{repo}/releases/latest", timeout=5.0)
            if isinstance(rel, dict) and isinstance(rel.get("tag_name"), str):
                latest_raw = rel["tag_name"].strip()
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code != 404:
                raise
            tags = http_get_json(f"https://api.github.com/repos/{repo}/tags?per_page=1", timeout=5.0)
            if isinstance(tags, list) and tags and isinstance(tags[0], dict) and isinstance(tags[0].get("name"), str):
                latest_raw = tags[0]["name"].strip()
    except (urllib.error.URLError, ValueError, OSError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        return {
            "current": __version__,
            "latest": None,
            "update_available": False,
            "checked": False,
        }

    latest = latest_raw or None
    latest_key = _version_key(latest) if latest else ()
    current_key = _version_key(__version__)
    update_available = bool(latest_key and current_key and latest_key > current_key)

    result: dict[str, Any] = {
        "current": __version__,
        "latest": latest,
        "update_available": update_available,
        "upgrade_cmd": upgrade_cmd,
        "checked_at": now,
    }
    try:
        with closing(connect(db_path)) as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('update_check_json', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(result),),
            )
            conn.commit()
    except (sqlite3.Error, OSError):
        pass
    return result


def run_self_update(repo: str = UPDATE_REPO) -> int:
    """Upgrade lts-mcp via pip --user --upgrade from GitHub and return the exit code."""
    repo = (repo or UPDATE_REPO).strip()
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--user",
        "--upgrade",
        f"git+https://github.com/{repo}.git",
    ]
    proc = subprocess.run(cmd, check=False)
    return int(proc.returncode)
