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


def _persist_update_check(db_path: Path, result: dict[str, Any]) -> None:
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
        neg_status = "error"
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code == 404:
                neg_status = "not_found"
            exc.close()
        neg_result: dict[str, Any] = {
            "current": __version__,
            "latest": None,
            "update_available": False,
            "checked": False,
            "status": neg_status,
            "upgrade_cmd": upgrade_cmd,
            "checked_at": now,
        }
        _persist_update_check(db_path, neg_result)
        return neg_result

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
    _persist_update_check(db_path, result)
    return result


def _is_expected_origin(remote_url: str, repo: str) -> bool:
    cleaned = remote_url.strip().rstrip("/").lower()
    target = repo.strip().strip("/").lower()
    if not cleaned or not target:
        return False
    if cleaned.startswith("git@github") and ":" in cleaned:
        host_part, path_part = cleaned.split(":", 1)
        if "/" not in host_part:
            return path_part in (target, f"{target}.git")
    if cleaned.startswith("https://github.com/"):
        path_part = cleaned[len("https://github.com/") :]
        return path_part in (target, f"{target}.git")
    if cleaned.startswith("ssh://git@github"):
        rest = cleaned[len("ssh://") :]
        if "/" in rest:
            _, path_part = rest.split("/", 1)
            return path_part in (target, f"{target}.git")
    return False


def run_self_update(repo: str = UPDATE_REPO, repo_dir: Path | None = None) -> int:
    """Safely pull --ff-only for editable git checkouts, or pip --user --upgrade for wheel installs."""
    repo = (repo or UPDATE_REPO).strip()
    checkout_dir = Path(repo_dir) if repo_dir is not None else Path(__file__).resolve().parents[2]
    if (checkout_dir / ".git").exists():
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(checkout_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if status_proc.returncode != 0:
            err = (status_proc.stderr or "").strip()
            print(f"lts-mcp --update: git status failed: {err}", file=sys.stderr)
            return 1
        if (status_proc.stdout or "").strip():
            print("lts-mcp --update: refusing to update dirty worktree", file=sys.stderr)
            return 1

        remote_proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(checkout_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if remote_proc.returncode != 0:
            err = (remote_proc.stderr or "").strip()
            print(f"lts-mcp --update: failed to inspect git origin remote: {err}", file=sys.stderr)
            return 1
        remote_url = (remote_proc.stdout or "").strip()
        if not _is_expected_origin(remote_url, repo):
            print(
                f"lts-mcp --update: refusing to update unexpected origin remote {remote_url!r} (expected {repo})",
                file=sys.stderr,
            )
            return 1

        pull_proc = subprocess.run(
            ["git", "pull", "--ff-only", "origin", "main"],
            cwd=str(checkout_dir),
            check=False,
        )
        return int(pull_proc.returncode)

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
