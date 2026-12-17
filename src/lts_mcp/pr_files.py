"""Bounded, read-only verification of candidate OMA pull requests."""

from __future__ import annotations

import re
import urllib.error
from typing import Any

from .db import http_get_json

MAX_PRS = 6
MAX_FILES = 300


def extra_numbers(value: Any) -> list[int]:
    if not isinstance(value, list) or len(value) > MAX_PRS or any(
        type(n) is not int or n <= 0 for n in value
    ):
        raise ValueError(f"pr_numbers must contain at most {MAX_PRS} positive integers")
    return list(dict.fromkeys(value))


def _snapshot(pr: Any, number: int) -> tuple[str, str, int]:
    if not isinstance(pr, dict) or pr.get("number") != number or pr.get("state") != "open":
        raise ValueError("missing or no longer open")
    base, head = pr.get("base"), pr.get("head")
    if not isinstance(base, dict) or base.get("ref") != "main" or not isinstance(head, dict):
        raise ValueError("unexpected PR refs")
    for ref in (base, head):
        if not isinstance(ref.get("sha"), str) or not ref["sha"]:
            raise ValueError("missing commit")
    count = pr.get("changed_files")
    if type(count) is not int or not 0 < count <= MAX_FILES:
        raise ValueError("invalid or excessive file count")
    return base["sha"], head["sha"], count


def _inspect(repo: str, number: int, pid: str) -> dict[str, Any]:
    url = f"https://api.github.com/repos/{repo}/pulls/{number}"
    pr = http_get_json(url, timeout=10.0)
    snapshot = _snapshot(pr, number)
    _, sha, count = snapshot
    paths: set[str] = set()
    previous: set[str] = set()
    for offset in range(0, count, 100):
        page = http_get_json(f"{url}/files?per_page=100&page={offset // 100 + 1}", timeout=10.0)
        if not isinstance(page, list) or len(page) != min(100, count - offset):
            raise ValueError("incomplete file list")
        for item in page:
            if not isinstance(item, dict) or not isinstance(item.get("filename"), str) or not item["filename"]:
                raise ValueError("missing filename")
            paths.add(item["filename"])
            if item.get("status") == "renamed" or "previous_filename" in item:
                old = item.get("previous_filename")
                if not isinstance(old, str) or not old:
                    raise ValueError("missing rename source")
                previous.add(old)
    if len(paths) != count or _snapshot(http_get_json(url, timeout=10.0), number) != snapshot:
        raise ValueError("duplicate paths or PR changed during inspection")

    target = re.escape(pid)
    pattern = re.compile(rf"(?:(?:proofs|statements)/{target}|reductions/{target}(?:\.R[0-9]+)?)\.lean")
    return {
        "number": number,
        "head_sha": sha,
        "changed_files": count,
        "matching_paths": sorted(path for path in paths | previous if pattern.fullmatch(path)),
    }


def inspect_candidates(repo: str, pid: str, data: dict[str, Any], extra: list[int]) -> dict[str, Any]:
    """A complete inspection applies only to discovered and explicitly supplied PRs."""
    raw_items, total = data.get("items"), data.get("total_count")
    valid_items = isinstance(raw_items, list)
    items: list[Any] = raw_items if isinstance(raw_items, list) else []
    numbers = [item.get("number") for item in items if isinstance(item, dict)]
    candidates = dict.fromkeys(n for n in numbers if type(n) is int and n > 0)
    complete = (valid_items and type(total) is int and total == len(items) == len(candidates)
                and data.get("incomplete_results", False) is False)
    ordered = list(dict.fromkeys([*extra, *candidates]))
    inspected, errors = [], []
    for number in ordered[:MAX_PRS]:
        try:
            inspected.append(_inspect(repo, number, pid))
        except urllib.error.HTTPError as exc:
            exc.close()
            errors.append({"number": number, "error": f"HTTP {exc.code}"})
            if exc.code in (403, 429):
                break
        except (OSError, ValueError) as exc:
            errors.append({"number": number, "error": str(exc)})

    verified = complete and len(inspected) == len(ordered)
    matches = [pr for pr in inspected if pr["matching_paths"]]
    checked = {pr["number"] for pr in inspected}
    result = {
        "ok": True, "problem_id": pid, "verified": verified, "total_count": total,
        "scope": "title_body_and_supplied_prs", "inspected_prs": inspected,
        "competing_prs": matches, "has_competing_pr": bool(matches),
        "unverified_pr_numbers": [n for n in ordered if n not in checked],
        "errors": errors,
    }
    if not verified:
        result["blocked_reason"] = "step0_unverified_incomplete"
    return result
