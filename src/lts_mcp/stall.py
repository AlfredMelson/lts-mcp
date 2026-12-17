"""Stall ledger: effort-collapse detection and structured negative space for LTS agents.

Motivation (Zhou et al., *Scaling Laws for Autoresearch Agents*, Dec 2026; mined from
MasterZhou/autoresearch-scaling v1.0): in continued agent sessions P(new best) decays
0.44 -> 0.19 -> 0.011 as the losing streak grows 0 -> 3 -> 13+, median generated tokens
collapse ~11k -> ~0.4k, and 86% of late rounds are unchanged (diff=0) resubmits.
Plateau-triggered refresh at streak=4 recovered +5..9pp vs no refresh; shared pools
matched or beat refresh at equal token budget. This module is the advisory sensing /
memory layer for that finding: it records attempts, detects zombie sessions, and keeps
a deduplicated negative-space list so parallel agents stop re-walking the same
graveyard. It never kills a lease or touches claims -- enforcement stays with LTS
(tools/oma.sh); lts-mcp only recommends.

Progress in Lean is sparse/binary, so callers should supply a graded proxy
(sorry_count delta, goals_closed, error_class change) or an explicit progress flag;
otherwise every attempt counts as non-progress and refresh would fire constantly.
"""

from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path
from typing import Any

from .teamwork import (
    DEFAULT_TEAM_DIR,
    _atomic_write_text,
    _plan_lock,
    _slug,
    _validate_id,
)

# Thresholds from the mined corpus (see module docstring).
REFRESH_STREAK = 4
ZOMBIE_STREAK = 9
SESSION_AGE_CAP = 10
MAX_ATTEMPTS_KEPT = 5000


def _ledger_path(problem_id: str, team_dir: Path) -> Path:
    stall_dir = team_dir / "stall"
    stall_dir.mkdir(parents=True, exist_ok=True)
    return stall_dir / f"{_slug(problem_id)}.json"


def _load_ledger(problem_id: str, team_dir: Path) -> dict[str, Any]:
    path = _ledger_path(problem_id, team_dir)
    if not path.exists():
        return {"problem_id": problem_id, "attempts": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"problem_id": problem_id, "attempts": []}
    if not isinstance(data, dict) or not isinstance(data.get("attempts"), list):
        return {"problem_id": problem_id, "attempts": []}
    data.setdefault("problem_id", problem_id)
    return data


def _save_ledger(ledger: dict[str, Any], team_dir: Path) -> None:
    ledger["attempts"] = ledger["attempts"][-MAX_ATTEMPTS_KEPT:]
    ledger["updated_at"] = int(time.time())
    _atomic_write_text(
        _ledger_path(ledger["problem_id"], team_dir),
        json.dumps(ledger, indent=2, ensure_ascii=False) + "\n",
    )


def _clean_str(value: Any, default: str, limit: int) -> str:
    if not isinstance(value, str):
        return default
    return value.strip()[:limit] or default


def _nonneg_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a non-negative integer")
    try:
        out = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a non-negative integer") from exc
    if out < 0:
        raise ValueError(f"{label} must be >= 0")
    return out


def _normalize_approach(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _session_attempts(attempts: list[dict[str, Any]], agent: str, session_id: str) -> list[dict[str, Any]]:
    return [a for a in attempts if a.get("agent") == agent and a.get("session_id") == session_id]


def assess_session(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    """Assess one agent session's attempt list (chronological) for stall/zombie state."""
    age = len(attempts)
    streak = 0
    for attempt in reversed(attempts):
        if attempt.get("progress"):
            break
        streak += 1
    diff0_streak = 0
    for attempt in reversed(attempts):
        if attempt.get("diff_lines") == 0:
            diff0_streak += 1
        else:
            break
    tokens = [a["generated_tokens"] for a in attempts if isinstance(a.get("generated_tokens"), int)]
    token_collapse = False
    if len(tokens) >= 4 and tokens[-1] > 0:
        early = tokens[: max(2, len(tokens) // 2)]
        token_collapse = tokens[-1] < 0.1 * statistics.median(early)
    elif tokens and tokens[-1] == 0 and streak >= 3:
        token_collapse = True

    reasons: list[str] = []
    zombie = False
    if diff0_streak >= 2:
        zombie = True
        reasons.append(f"{diff0_streak} consecutive unchanged (diff=0) resubmits")
    if streak >= ZOMBIE_STREAK:
        zombie = True
        reasons.append(f"losing streak {streak} >= {ZOMBIE_STREAK} (P(new best) ~1% in mined corpus)")
    if token_collapse and streak >= 3:
        zombie = True
        reasons.append("generated-token collapse vs early-session median (effort collapse)")

    if zombie:
        recommendation = "reassign"
    elif streak >= REFRESH_STREAK:
        recommendation = "refresh"
        reasons.append(f"losing streak {streak} >= {REFRESH_STREAK} (plateau-refresh trigger)")
    elif age >= SESSION_AGE_CAP and streak >= 2:
        recommendation = "refresh"
        reasons.append(f"session age {age} >= {SESSION_AGE_CAP} with losing streak {streak}")
    elif streak >= 2 or age >= SESSION_AGE_CAP - 2:
        recommendation = "watch"
        reasons.append(f"losing streak {streak}, session age {age}")
    else:
        recommendation = "continue"

    return {
        "session_age": age,
        "losing_streak": streak,
        "diff0_streak": diff0_streak,
        "token_collapse": token_collapse,
        "zombie": zombie,
        "recommendation": recommendation,
        "reasons": reasons,
    }


def record_attempt(
    problem_id: str,
    agent: str = "anonymous",
    session_id: str = "default",
    lemma_name: str = "",
    progress: bool | None = None,
    sorry_count: int | None = None,
    goals_closed: int | None = None,
    error_class: str = "",
    diff_lines: int | None = None,
    generated_tokens: int | None = None,
    approach: str = "",
    team_dir: Path = DEFAULT_TEAM_DIR,
) -> dict[str, Any]:
    """Record one proving attempt and return the session's stall assessment.

    Advisory only: the recommendation never kills a lease. Supply a graded progress
    proxy (sorry_count / goals_closed) or explicit progress; a bare failed attempt
    counts as non-progress.
    """
    problem_id = _validate_id(problem_id, "problem_id")
    agent = _clean_str(agent, "anonymous", 100)
    session_id = _clean_str(session_id, "default", 100)
    lemma_name = _clean_str(lemma_name, "", 200)
    error_class = _clean_str(error_class, "", 100)
    approach = _clean_str(approach, "", 500)
    sorry_count = _nonneg_int(sorry_count, "sorry_count")
    goals_closed = _nonneg_int(goals_closed, "goals_closed")
    diff_lines = _nonneg_int(diff_lines, "diff_lines")
    generated_tokens = _nonneg_int(generated_tokens, "generated_tokens")
    if progress is not None and not isinstance(progress, bool):
        raise ValueError("progress must be a boolean")

    with _plan_lock(problem_id, team_dir):
        ledger = _load_ledger(problem_id, team_dir)
        attempts: list[dict[str, Any]] = ledger["attempts"]
        session = _session_attempts(attempts, agent, session_id)
        prev = session[-1] if session else None

        signals: list[str] = []
        if progress is None:
            progress = False
            if sorry_count == 0:
                progress = True
                signals.append("sorry_count=0")
            elif prev is not None and sorry_count is not None and isinstance(prev.get("sorry_count"), int):
                if sorry_count < prev["sorry_count"]:
                    progress = True
                    signals.append(f"sorry_count {prev['sorry_count']}->{sorry_count}")
            if (
                prev is not None
                and goals_closed is not None
                and isinstance(prev.get("goals_closed"), int)
                and goals_closed > prev["goals_closed"]
            ):
                progress = True
                signals.append(f"goals_closed {prev['goals_closed']}->{goals_closed}")
        else:
            signals.append("explicit")

        norm = _normalize_approach(approach) if approach else ""
        repeat_count = (
            sum(1 for a in attempts if norm and _normalize_approach(a.get("approach", "")) == norm)
            if norm
            else 0
        )

        entry: dict[str, Any] = {
            "at": int(time.time()),
            "agent": agent,
            "session_id": session_id,
            "lemma_name": lemma_name,
            "progress": progress,
            "progress_signals": signals,
            "sorry_count": sorry_count,
            "goals_closed": goals_closed,
            "error_class": error_class,
            "diff_lines": diff_lines,
            "generated_tokens": generated_tokens,
            "approach": approach,
        }
        attempts.append(entry)
        _save_ledger(ledger, team_dir)

        assessment = assess_session(_session_attempts(attempts, agent, session_id))
        out: dict[str, Any] = {
            "ok": True,
            "problem_id": problem_id,
            "agent": agent,
            "session_id": session_id,
            "progress": progress,
            "progress_signals": signals,
            "approach_repeat_count": repeat_count,
            **assessment,
        }
        if repeat_count:
            out["warning"] = (
                f"approach already tried {repeat_count}x on this problem "
                "(see lts_negative_space before retrying)"
            )
        return out


def negative_space(
    problem_id: str,
    query: str = "",
    limit: int = 20,
    team_dir: Path = DEFAULT_TEAM_DIR,
) -> dict[str, Any]:
    """Deduplicated failed approaches for a problem, most-repeated first."""
    problem_id = _validate_id(problem_id, "problem_id")
    limit = max(1, min(int(limit), 100))
    query_norm = _normalize_approach(query or "")
    with _plan_lock(problem_id, team_dir, shared=True):
        ledger = _load_ledger(problem_id, team_dir)
    groups: dict[str, dict[str, Any]] = {}
    for attempt in ledger["attempts"]:
        if attempt.get("progress"):
            continue
        approach = attempt.get("approach", "")
        norm = _normalize_approach(approach)
        if not norm:
            continue
        if query_norm and query_norm not in norm:
            continue
        group = groups.setdefault(
            norm,
            {
                "approach": approach,
                "count": 0,
                "agents": set(),
                "error_classes": set(),
                "lemmas": set(),
                "last_at": 0,
            },
        )
        group["count"] += 1
        group["agents"].add(attempt.get("agent", "anonymous"))
        if attempt.get("error_class"):
            group["error_classes"].add(attempt["error_class"])
        if attempt.get("lemma_name"):
            group["lemmas"].add(attempt["lemma_name"])
        group["last_at"] = max(group["last_at"], int(attempt.get("at") or 0))
    entries = [
        {
            "approach": g["approach"],
            "count": g["count"],
            "agents": sorted(g["agents"]),
            "error_classes": sorted(g["error_classes"]),
            "lemmas": sorted(g["lemmas"]),
            "last_at": g["last_at"],
        }
        for g in groups.values()
    ]
    entries.sort(key=lambda e: (-e["count"], -e["last_at"]))
    return {
        "ok": True,
        "problem_id": problem_id,
        "total_failed_attempts": sum(e["count"] for e in entries),
        "distinct_approaches": len(entries),
        "entries": entries[:limit],
    }


def stall_status(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, Any]:
    """Per-session stall assessments plus negative-space summary for a problem."""
    problem_id = _validate_id(problem_id, "problem_id")
    with _plan_lock(problem_id, team_dir, shared=True):
        ledger = _load_ledger(problem_id, team_dir)
    attempts: list[dict[str, Any]] = ledger["attempts"]
    sessions: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for attempt in attempts:
        key = (attempt.get("agent", "anonymous"), attempt.get("session_id", "default"))
        sessions.setdefault(key, []).append(attempt)
    session_rows = []
    for (agent, session_id), rows in sorted(sessions.items()):
        session_rows.append(
            {
                "agent": agent,
                "session_id": session_id,
                "attempts": len(rows),
                "last_at": max(int(r.get("at") or 0) for r in rows),
                **assess_session(rows),
            }
        )
    neg = negative_space(problem_id, limit=5, team_dir=team_dir)
    return {
        "ok": True,
        "problem_id": problem_id,
        "total_attempts": len(attempts),
        "sessions": session_rows,
        "zombie_sessions": [s for s in session_rows if s["zombie"]],
        "negative_space_top": neg["entries"],
        "distinct_failed_approaches": neg["distinct_approaches"],
    }


def stall_advisory(
    problem_id: str,
    team_dir: Path = DEFAULT_TEAM_DIR,
    *,
    agent_id: str | None = None,
    limit: int = 3,
) -> dict[str, Any] | None:
    """Compact stall/negative-space advisory for Teamwork claims and problem state."""
    status = stall_status(problem_id, team_dir=team_dir)
    if status["total_attempts"] == 0:
        return None
    out: dict[str, Any] = {
        "total_attempts": status["total_attempts"],
        "zombie_session_count": len(status["zombie_sessions"]),
        "failed_approaches": status["distinct_failed_approaches"],
        "negative_space_top": status["negative_space_top"][: max(1, min(int(limit), 5))],
    }
    if agent_id:
        agent_sessions = [s for s in status["sessions"] if s.get("agent") == agent_id]
        if any(s.get("zombie") for s in agent_sessions):
            out["agent_zombie"] = True
            out["warning"] = (
                f"agent {agent_id} has a zombie session on {problem_id}; "
                "consider reassigning or refreshing context before claiming"
            )
    if "warning" not in out and status["zombie_sessions"]:
        out["warning"] = (
            f"{len(status['zombie_sessions'])} zombie session(s) detected on {problem_id}; "
            "review lts_negative_space before retrying failed approaches"
        )
    return out
