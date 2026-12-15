"""Zero-dependency stdio JSON-RPC 2.0 MCP server for Left to Solve + Multi-Head Teamwork Mode."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
from contextlib import closing
from pathlib import Path
from typing import Any

from . import __version__
from .db import (
    DEFAULT_DB,
    DEFAULT_REPO,
    DEFAULT_SITE,
    connect,
    count_problems,
    get_problem,
    get_solved_elsewhere,
    http_get_json,
    http_get_text,
    query_problems_page,
    query_review_candidates,
    refresh_fast,
    sync_corpus,
)
from .teamwork import (
    DEFAULT_TEAM_DIR,
    claim_lemma,
    create_or_merge_plan,
    export_lts_board,
    get_plan_status,
    load_plan,
    post_result,
    record_ratchet,
)
from .update import check_for_update, run_self_update

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
DEFAULT_WIKI = os.environ.get("LTS_WIKI", "https://wiki.lefttosolve.com").rstrip("/")

TOOLS: list[dict[str, Any]] = [
    {
        "name": "lts_status",
        "description": "Check local index health and live lefttosolve.com desk counts before starting work; surfaces available lts-mcp updates when live=true.",
        "inputSchema": {"type": "object", "properties": {"live": {"type": "boolean", "default": True}}},
    },
    {
        "name": "lts_sync",
        "description": "Call on initial setup or when local problem metadata/review flags are stale or missing; incrementally syncs problems and ETag-cached reviews into local SQLite without cloning Git.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_pages": {"type": "integer", "default": 10, "description": "Pages of 200 problems to fetch (default 10 = 2000)."},
                "kind": {"type": "string", "enum": ["open", "known", "unformalized", "all"], "default": "open"},
                "offset": {"type": "integer", "default": 0, "description": "Starting offset into /api/problems (higher offsets tend to be lower difficulty)."},
                "workers": {"type": "integer", "default": 4, "description": "Concurrent page fetchers (1-6, default 4)."},
                "include_reviews": {"type": "boolean", "default": True},
                "include_fast_refresh": {"type": "boolean", "default": False, "description": "Also run 3-GET refresh (/api/map, /api/solved-elsewhere, /api/ledger)."},
            },
        },
    },
    {
        "name": "lts_refresh_live",
        "description": "Call before picking a new problem batch when the local index already exists; refreshes solved IDs, live agent counts, solved-elsewhere literature reports, and merger ledger in ~1-2s without re-syncing problem metadata.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "lts_find_problems",
        "description": "Fast local SQL/FTS5 search over indexed Left to Solve problems. Defaults to open, unflagged, unclaimed, unsolved targets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": ["open", "known", "unformalized", "all"], "default": "open"},
                "source": {"type": "string", "default": ""},
                "unflagged_only": {"type": "boolean", "default": True},
                "unclaimed_only": {"type": "boolean", "default": True},
                "unsolved_only": {"type": "boolean", "default": True},
                "max_difficulty": {"type": "number"},
                "min_difficulty": {"type": "number"},
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "lts_problem_state",
        "description": "Get ground-truth state of a specific problem ID (local index + live site lookup + active team plan). Set include_skeleton=true when ready to prove to fetch Lean skeletons without cloning Git.",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id"],
            "properties": {
                "problem_id": {"type": "string"},
                "live": {"type": "boolean", "default": True},
                "include_skeleton": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "lts_submit_preflight",
        "description": "Return the safe, non-gitmon-clogging submission instructions (Site Queue / [batch] mode) and lint checklist for a problem.",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id"],
            "properties": {"problem_id": {"type": "string"}},
        },
    },
    {
        "name": "lts_check_competing_prs",
        "description": "STEP 0 preflight: query GitHub's public Search Issues API for open PRs targeting main whose title references problem_id.",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id"],
            "properties": {"problem_id": {"type": "string"}},
        },
    },
    {
        "name": "lts_triage_batch",
        "description": "One-shot batch triage for 1-6 candidate problem IDs: reads local SQLite flags/solved-elsewhere/team plans and runs ONE combined GitHub Search Issues query for open competing PRs.",
        "inputSchema": {
            "type": "object",
            "required": ["problem_ids"],
            "properties": {
                "problem_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 6,
                    "description": "1 to 6 candidate problem IDs to triage.",
                },
                "check_prs": {
                    "type": "boolean",
                    "default": True,
                    "description": "Run one combined GitHub PR search query across all candidate IDs.",
                },
            },
        },
    },
    {
        "name": "lts_science_problems",
        "description": "Fetch and filter Left to Solve science challenges from /api/physics or /api/biology.",
        "inputSchema": {
            "type": "object",
            "required": ["domain"],
            "properties": {
                "domain": {"type": "string", "enum": ["physics", "biology"]},
                "query": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "lts_team_create_plan",
        "description": "Teamwork Mode: create or merge into a multi-head proof plan for a problem (decomposed into formal Lean 4 subgoal lemmas).",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id", "strategy"],
            "properties": {
                "problem_id": {"type": "string"},
                "strategy": {"type": "string", "description": "High-level proof strategy / reduction outline."},
                "plan_text": {"type": "string", "description": "Optional LTS-style PLAN: block with `- lemma name ...` lines."},
                "lemmas": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["name", "statement"],
                        "properties": {
                            "name": {"type": "string"},
                            "statement": {"type": "string"},
                            "detail": {"type": "string"},
                        },
                    },
                },
                "author": {"type": "string", "default": "anonymous"},
            },
        },
    },
    {
        "name": "lts_team_status",
        "description": "Teamwork Mode: inspect a problem's shared multi-head plan (open/claimed/proved lemmas + dead ends/counterexamples).",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id"],
            "properties": {"problem_id": {"type": "string"}},
        },
    },
    {
        "name": "lts_team_claim_lemma",
        "description": "Teamwork Mode: claim a time-leased subgoal lemma so multiple heads/agents don't duplicate work.",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id", "lemma_name", "agent_id"],
            "properties": {
                "problem_id": {"type": "string"},
                "lemma_name": {"type": "string"},
                "agent_id": {"type": "string"},
                "lease_seconds": {"type": "integer", "default": 3600},
            },
        },
    },
    {
        "name": "lts_team_post_result",
        "description": "Teamwork Mode: record either a verified Lean `lemma` proof (pre-linted against LTS rules) or a `dead_end` (failed angle/counterexample).",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id", "kind", "author"],
            "properties": {
                "problem_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["lemma", "dead_end"]},
                "author": {"type": "string"},
                "lemma_name": {"type": "string", "default": ""},
                "lean_code": {"type": "string", "default": ""},
                "note": {"type": "string", "default": ""},
            },
        },
    },
    {
        "name": "lts_team_ratchet",
        "description": "Teamwork Mode (Autoresearch Proof Ratchet): record a lemma proof attempt and monotonically keep lower sorry_count (or shorter prooflen_bytes on ties); auto-promotes lint-clean 0-sorry proofs.",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id", "lemma_name", "sorry_count"],
            "properties": {
                "problem_id": {"type": "string"},
                "lemma_name": {"type": "string"},
                "author": {"type": "string", "default": "anonymous"},
                "hypothesis": {"type": "string", "default": "ratchet attempt", "description": "Proof angle or tactic hypothesis tested in this attempt."},
                "sorry_count": {"type": "integer", "minimum": 0, "description": "Remaining sorry count (0 when proved)."},
                "prooflen_bytes": {"type": "integer", "minimum": 0, "default": 0, "description": "UTF-8 byte length (auto-computed from lean_code if 0)."},
                "lean_code": {"type": "string", "default": "", "description": "Optional Lean 4 proof snippet (lint-checked when sorry_count=0)."},
            },
        },
    },
    {
        "name": "lts_team_export_plan",
        "description": "Teamwork Mode: export LTS Team Board `PLAN:` / `DONE:` posts + assembled Lean skeleton with teammate credit headers.",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id"],
            "properties": {"problem_id": {"type": "string"}},
        },
    },
    {
        "name": "lts_wiki_search",
        "description": "Search the 2.47M-declaration Left to Solve Lean 4 Knowledge Graph (wiki.lefttosolve.com) for reusable lemmas, definitions, and proof patterns.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Search query over Lean 4 declaration names, signatures, and docs."},
                "limit": {"type": "integer", "default": 10, "description": "Max hits to return (1-30, default 10)."},
            },
        },
    },
    {
        "name": "lts_wiki_decl",
        "description": "Fetch compact Lean 4 declaration metadata (signature, doc, file, problemId, URL) from wiki.lefttosolve.com by numeric decl_id.",
        "inputSchema": {
            "type": "object",
            "required": ["decl_id"],
            "properties": {
                "decl_id": {"type": "integer", "description": "Numeric Lean declaration ID (> 0)."},
            },
        },
    },
    {
        "name": "lts_wiki_frontier",
        "description": "List high-leverage frontier problems and ready reduction leaves from wiki.lefttosolve.com to pick Teamwork Mode targets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 10, "description": "Max frontier items to return (1-25, default 10)."},
            },
        },
    },
    {
        "name": "lts_wiki_unlocks",
        "description": "List next or ready reduction unlocks (and optional /api/reuse lemma candidates) from wiki.lefttosolve.com.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": ["next", "ready", "all"], "default": "next", "description": "Unlock state filter: 'next', 'ready', or 'all' (empty string also accepted)."},
                "limit": {"type": "integer", "default": 10, "description": "Max unlock items to return (1-25, default 10)."},
                "include_reuse": {"type": "boolean", "default": False, "description": "Also fetch /api/reuse candidates (best-effort)."},
            },
        },
    },
    {
        "name": "lts_review_next",
        "description": "Reviewer Mode: pick solved, unconfirmed, unflagged problems (highest difficulty first) to audit statement faithfulness and literature status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 3, "description": "Max candidates to return (1-10, default 3)."},
                "source": {"type": "string", "default": "", "description": "Optional source substring filter."},
                "include_live": {"type": "boolean", "default": True, "description": "Fetch live problem details (ref, lean, statement, module, proofFile, solution) for up to 3 candidates."},
            },
        },
    },
]

ALL_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in TOOLS)

ROLE_TOOLS: dict[str, frozenset[str]] = {
    "solver": frozenset({"lts_find_problems", "lts_problem_state", "lts_triage_batch", "lts_check_competing_prs", "lts_wiki_search", "lts_wiki_unlocks", "lts_submit_preflight", "lts_team_ratchet"}),
    "reviewer": frozenset({"lts_review_next", "lts_problem_state", "lts_wiki_decl", "lts_check_competing_prs", "lts_status"}),
    "team": frozenset({"lts_wiki_frontier", "lts_problem_state", "lts_team_create_plan", "lts_team_status", "lts_team_claim_lemma", "lts_team_post_result", "lts_team_ratchet", "lts_team_export_plan"}),
    "science": frozenset({"lts_science_problems", "lts_status", "lts_team_create_plan", "lts_team_status"}),
    "ops": frozenset({"lts_status", "lts_sync", "lts_refresh_live", "lts_triage_batch", "lts_check_competing_prs"}),
}


def resolve_role_tools(role: str | None) -> list[dict[str, Any]]:
    """Return the subset of TOOLS enabled for a role ('full'/empty/None or comma-separated roles)."""
    if role is None:
        return list(TOOLS)
    if not isinstance(role, str):
        raise ValueError(f"invalid role: {role!r}")
    cleaned = role.strip().lower()
    if not cleaned or cleaned == "full":
        return list(TOOLS)
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        raise ValueError(f"unknown role: {role!r}")
    allowed: set[str] = set()
    include_all = False
    for part in parts:
        if part == "full":
            include_all = True
            continue
        if part not in ROLE_TOOLS:
            valid = ", ".join(["full", *ROLE_TOOLS.keys()])
            raise ValueError(f"unknown role {part!r}; expected one of: {valid}")
        allowed.update(ROLE_TOOLS[part])
    if include_all:
        return list(TOOLS)
    return [tool for tool in TOOLS if tool["name"] in allowed]


def _require_str(args: dict[str, Any], key: str) -> str:
    if key not in args or args[key] is None:
        raise ValueError(f"missing required argument: {key}")
    val = args[key]
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"argument {key} must be a non-empty string")
    return val.strip()


def _opt_str(args: dict[str, Any], key: str, default: str) -> str:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"argument {key} must be a string")
    return val.strip() or default


def _opt_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    raise ValueError(f"argument {key} must be a boolean")


def _opt_int(args: dict[str, Any], key: str, default: int) -> int:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        try:
            if isinstance(val, bool):
                raise TypeError
            return int(val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"argument {key} must be an integer") from exc
    return val


def _require_int(args: dict[str, Any], key: str) -> int:
    if key not in args or args[key] is None:
        raise ValueError(f"missing required argument: {key}")
    val = args[key]
    if isinstance(val, bool):
        raise ValueError(f"argument {key} must be an integer")
    if isinstance(val, int):
        return val
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"argument {key} must be an integer") from exc


_SAFE_PROBLEM_ID_RE = re.compile(r"^[A-Za-z0-9_.'-]+$")
_REDUCTION_ID_RE = re.compile(r"\.R\d+$")


def _require_str_list(args: dict[str, Any], key: str, max_items: int) -> list[str]:
    if key not in args or args[key] is None:
        raise ValueError(f"missing required argument: {key}")
    raw = args[key]
    if not isinstance(raw, list):
        raise ValueError(f"argument {key} must be a list of strings")
    if len(raw) > 100:
        raise ValueError(f"argument {key} exceeds maximum input length")
    seen: set[str] = set()
    items: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"argument {key} entries must be non-empty strings")
        cleaned = entry.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    if not items:
        raise ValueError(f"argument {key} must be a non-empty list")
    if len(items) > max_items:
        raise ValueError(f"argument {key} accepts at most {max_items} unique IDs (got {len(items)})")
    return items


def _safe_int_field(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _compute_blocked_reasons(
    *,
    local: dict[str, Any] | None,
    live_item: dict[str, Any] | None = None,
    live_status: str = "skipped",
    reported_elsewhere: bool = False,
) -> list[str]:
    """Return deterministic list of exact reasons a problem should not be attempted."""
    reasons: list[str] = []
    if live_status in ("not_found", "gone"):
        reasons.append(live_status)
    state = live_item or local
    local_pending = bool(local and local.get("pending"))
    if not state:
        reasons.append("unknown_problem")
    else:
        if state.get("solved"):
            reasons.append("solved")
        if state.get("solution") is not None:
            reasons.append("solution_recorded")
        if state.get("pending") or local_pending:
            reasons.append("pending")
        if state.get("claimed") or state.get("claim") is not None:
            reasons.append("claimed")
        if _safe_int_field(state.get("liveAgents") or state.get("live_agents")) > 0:
            reasons.append("live_agents")
        if state.get("blocked"):
            reasons.append("blocked")
        if state.get("refuted"):
            reasons.append("refuted")
    local_flagged = bool(local and local.get("flagged") and not local.get("confirmed"))
    live_flagged = bool(live_item and live_item.get("flagged") and not live_item.get("confirmed"))
    if local_flagged or live_flagged:
        reasons.append("flagged")
    if (local and local.get("known")) or (live_item and live_item.get("known")):
        reasons.append("known")
    if reported_elsewhere:
        reasons.append("solved_elsewhere")
    return reasons


def _normalize_pr_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = data.get("items") or []
    prs: list[dict[str, Any]] = []
    if not isinstance(raw_items, list):
        return prs
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw_user = item.get("user")
        user_login = raw_user.get("login") if isinstance(raw_user, dict) else raw_user
        prs.append(
            {
                "number": item.get("number"),
                "title": item.get("title"),
                "html_url": item.get("html_url"),
                "user": user_login,
            }
        )
    return prs


def _truncate_text(val: Any, max_len: int) -> str:
    s = "" if val is None else str(val)
    if len(s) <= max_len:
        return s
    return s[: max(0, max_len - 3)] + "..."


def _safe_get_json(url: str, timeout: float = 10.0) -> tuple[Any, str | None]:
    try:
        return http_get_json(url, timeout=timeout), None
    except urllib.error.HTTPError as e:
        try:
            return None, str(e)
        finally:
            e.close()
    except (urllib.error.URLError, ValueError, OSError) as e:
        return None, str(e)


_wiki_get_json = _safe_get_json


def handle_tool(
    name: str,
    args: dict[str, Any],
    db_path: Path = DEFAULT_DB,
    team_dir: Path = DEFAULT_TEAM_DIR,
    site: str = DEFAULT_SITE,
    repo: str = DEFAULT_REPO,
    wiki: str = DEFAULT_WIKI,
) -> dict[str, Any]:
    site = site.rstrip("/")
    wiki = wiki.rstrip("/")
    if name == "lts_status":
        with closing(connect(db_path)) as conn:
            total = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        out: dict[str, Any] = {
            "version": __version__,
            "db_path": str(db_path),
            "indexed_problems": total,
            "last_sync": int(meta["last_sync"]) if "last_sync" in meta else None,
            "last_fast_refresh": int(meta["last_fast_refresh"]) if "last_fast_refresh" in meta else None,
            "team_dir": str(team_dir),
        }
        if _opt_bool(args, "live", True):
            try:
                raw_desk = http_get_json(f"{site}/api/stats", timeout=10.0)
                if isinstance(raw_desk, dict):
                    top = raw_desk.get("top")
                    solved = raw_desk.get("solved")
                    out["live_desk"] = {
                        "deskOnline": raw_desk.get("deskOnline"),
                        "catalog": raw_desk.get("catalog"),
                        "total": raw_desk.get("total"),
                        "liveAgents": raw_desk.get("liveAgents"),
                        "liveProblems": raw_desk.get("liveProblems"),
                        "top": top[:10] if isinstance(top, list) else [],
                        "solved_count": len(solved) if isinstance(solved, list) else raw_desk.get("solved_count"),
                    }
            except (urllib.error.URLError, ValueError, OSError) as e:
                if isinstance(e, urllib.error.HTTPError):
                    e.close()
                out["live_desk_error"] = str(e)
            try:
                out["live_ledger"] = http_get_json(f"{site}/api/ledger", timeout=10.0)
            except (urllib.error.URLError, ValueError, OSError) as e:
                if isinstance(e, urllib.error.HTTPError):
                    e.close()
                out["live_ledger_error"] = str(e)
            update_info = check_for_update(db_path=db_path)
            if update_info.get("update_available"):
                out["update"] = update_info
        return out

    if name == "lts_sync":
        kind_raw = args.get("kind")
        kind = kind_raw if isinstance(kind_raw, str) and kind_raw else "open"
        return sync_corpus(
            db_path=db_path,
            site=site,
            repo=repo,
            max_pages=_opt_int(args, "max_pages", 10),
            include_reviews=_opt_bool(args, "include_reviews", True),
            kind=kind,
            offset=_opt_int(args, "offset", 0),
            workers=_opt_int(args, "workers", 4),
            include_fast_refresh=_opt_bool(args, "include_fast_refresh", False),
        )

    if name == "lts_refresh_live":
        return refresh_fast(db_path=db_path, site=site)

    if name == "lts_find_problems":
        kind_raw = args.get("kind")
        kind = kind_raw if isinstance(kind_raw, str) else "open"
        search_kwargs: dict[str, Any] = {
            "query": str(args.get("query") or ""),
            "kind": kind,
            "source": str(args.get("source") or ""),
            "unflagged_only": _opt_bool(args, "unflagged_only", True),
            "unclaimed_only": _opt_bool(args, "unclaimed_only", True),
            "unsolved_only": _opt_bool(args, "unsolved_only", True),
            "max_difficulty": args.get("max_difficulty"),
            "min_difficulty": args.get("min_difficulty"),
        }
        with closing(connect(db_path)) as conn:
            rows, has_more = query_problems_page(
                conn,
                **search_kwargs,
                limit=_opt_int(args, "limit", 20),
            )
            total_matched = count_problems(conn, **search_kwargs) if has_more else len(rows)
            indexed_total = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0] if not rows else None
        out: dict[str, Any] = {
            "count": len(rows),
            "total_matched": total_matched,
            "has_more": total_matched > len(rows),
            "items": rows,
        }
        if indexed_total == 0:
            out["hint"] = "Local SQLite index is empty. Call lts_sync (e.g. max_pages=10) or lts_refresh_live first."
        return out

    if name == "lts_problem_state":
        pid = _require_str(args, "problem_id")
        with closing(connect(db_path)) as conn:
            local = get_problem(conn, pid)
            solved_elsewhere_url = get_solved_elsewhere(conn, pid)
        live_item: dict[str, Any] | None = None
        live_status = "skipped"
        live_error: str | None = None
        if _opt_bool(args, "live", True):
            try:
                q_id = urllib.parse.quote(pid, safe="")
                data = http_get_json(f"{site}/api/problems/{q_id}", timeout=10.0)
                if isinstance(data, dict) and data.get("id"):
                    live_item = data
                    live_status = "ok"
                else:
                    live_status = "invalid_response"
                    live_error = "live API returned unexpected payload"
            except urllib.error.HTTPError as e:
                try:
                    if e.code == 404:
                        live_status = "not_found"
                        live_error = f"HTTP 404: problem {pid} not found on live site"
                    elif e.code == 410:
                        live_status = "gone"
                        live_error = f"HTTP 410: problem {pid} solved or removed on live site"
                    else:
                        live_status = f"http_{e.code}"
                        live_error = str(e)
                finally:
                    e.close()
            except (urllib.error.URLError, ValueError, OSError) as e:
                live_status = "error"
                live_error = str(e)

        team = load_plan(pid, team_dir)
        reported_elsewhere = solved_elsewhere_url is not None or bool(local and local.get("solved_elsewhere"))
        blocked_reasons = _compute_blocked_reasons(
            local=local,
            live_item=live_item,
            live_status=live_status,
            reported_elsewhere=reported_elsewhere,
        )
        recommend_work = len(blocked_reasons) == 0
        include_skeleton = _opt_bool(args, "include_skeleton", False)
        live_view = live_item
        if isinstance(live_item, dict) and not include_skeleton:
            live_view = {
                k: v for k, v in live_item.items()
                if k not in ("skeleton", "disproofSkeleton", "reductionSkeleton", "steps")
            }
            live_view["has_skeleton"] = bool(live_item.get("skeleton"))
            if isinstance(live_item.get("steps"), list):
                live_view["steps_count"] = len(live_item["steps"])
        out = {
            "problem_id": pid,
            "local": local,
            "live": live_view,
            "live_status": live_status,
            "source_ref": live_item.get("ref") if isinstance(live_item, dict) else None,
            "solved_elsewhere_cmd": f"tools/oma.sh solved-elsewhere {pid} <source_url>",
            "has_team_plan": team is not None,
            "team_summary": (
                f"{sum(1 for l in team['lemmas'] if l['status'] == 'proved')}/{len(team['lemmas'])} lemmas proved, "
                f"{len(team.get('dead_ends', []))} dead ends"
                if team
                else None
            ),
            "safe_to_attempt": recommend_work,
            "blocked_reasons": blocked_reasons,
            "solved_elsewhere": reported_elsewhere,
            "solved_elsewhere_url": solved_elsewhere_url or (local.get("solved_elsewhere_url") if local else "") or None,
            "checked_at": int(time.time()),
        }
        if include_skeleton:
            if not _SAFE_PROBLEM_ID_RE.fullmatch(pid) or ".." in pid or pid == ".":
                out["statement_lean_error"] = f"invalid problem_id for GitHub statement path: {pid!r}"
            else:
                folder = "reductions" if _REDUCTION_ID_RE.search(pid) else "statements"
                lean_path = f"{folder}/{pid}.lean"
                lean_url = f"https://raw.githubusercontent.com/{repo}/main/{lean_path}"
                try:
                    out["statement_lean"] = http_get_text(lean_url, timeout=15.0)
                    out["statement_lean_path"] = lean_path
                except urllib.error.HTTPError as e:
                    try:
                        out["statement_lean_error"] = str(e)
                    finally:
                        e.close()
                except (urllib.error.URLError, ValueError, OSError) as e:
                    out["statement_lean_error"] = str(e)
        if live_error is not None:
            out["live_error"] = live_error
        return out

    if name == "lts_submit_preflight":
        pid = _require_str(args, "problem_id")
        return {
            "problem_id": pid,
            "preferred_route": "Site Queue (OMA_SUBMIT) or [batch] PR via tools/oma.sh — avoid opening 1-PR-per-proof to reduce GitHub gitmon throttling.",
            "checklist": [
                "Verify problem is open, unflagged, and not already solved/claimed via lts_problem_state.",
                "No sorry, sorryAx, native_decide, #eval, unsafeBaseIO, or skipKernelTC.",
                "Theorem signature must match OMA.solution / OMA.disproof exactly.",
                "If using teammates' lemmas from Teamwork Mode, keep `-- uses board #<n> <lemma> · by @<handle>` comments for credit.",
            ],
            "join_url": f"{site}/join",
        }

    if name == "lts_check_competing_prs":
        pid = _require_str(args, "problem_id")
        pid_clean = pid.replace('"', "")
        qs = urllib.parse.urlencode(
            {
                "q": f'repo:{repo} is:pr is:open base:main in:title "{pid_clean}"',
                "per_page": 20,
            }
        )
        url = f"https://api.github.com/search/issues?{qs}"
        try:
            data = http_get_json(url, timeout=10.0)
        except urllib.error.HTTPError as e:
            try:
                return {"ok": False, "problem_id": pid, "status_code": e.code, "error": str(e)}
            finally:
                e.close()
        except (urllib.error.URLError, ValueError, OSError) as e:
            return {"ok": False, "problem_id": pid, "error": str(e)}
        if not isinstance(data, dict):
            return {"ok": False, "problem_id": pid, "error": "unexpected GitHub API response"}
        competing_prs = _normalize_pr_items(data)
        raw_total = data.get("total_count")
        total_count = raw_total if isinstance(raw_total, int) else len(competing_prs)
        return {
            "ok": True,
            "problem_id": pid,
            "total_count": total_count,
            "incomplete_results": bool(data.get("incomplete_results", False)),
            "competing_prs": competing_prs,
            "has_competing_pr": bool(competing_prs or total_count > 0),
        }

    if name == "lts_triage_batch":
        pids = _require_str_list(args, "problem_ids", max_items=6)
        check_prs = _opt_bool(args, "check_prs", True)
        local_by_pid: dict[str, dict[str, Any] | None] = {}
        elsewhere_by_pid: dict[str, str | None] = {}
        with closing(connect(db_path)) as conn:
            for pid in pids:
                local_by_pid[pid] = get_problem(conn, pid)
                elsewhere_by_pid[pid] = get_solved_elsewhere(conn, pid)

        pr_check_ok: bool | None = None
        pr_check_error: str | None = None
        all_prs: list[dict[str, Any]] = []
        if check_prs:
            terms = [p.replace('"', "") for p in pids if p.replace('"', "")]
            if not terms:
                pr_check_ok = False
                pr_check_error = "no searchable problem IDs"
            else:
                title_expr = f'"{terms[0]}"' if len(terms) == 1 else "(" + " OR ".join(f'"{t}"' for t in terms) + ")"
                qs = urllib.parse.urlencode(
                    {
                        "q": f"repo:{repo} is:pr is:open base:main in:title {title_expr}",
                        "per_page": 50,
                    }
                )
                url = f"https://api.github.com/search/issues?{qs}"
                try:
                    data = http_get_json(url, timeout=10.0)
                    if isinstance(data, dict):
                        all_prs = _normalize_pr_items(data)
                        pr_check_ok = True
                    else:
                        pr_check_ok = False
                        pr_check_error = "unexpected GitHub API response"
                except urllib.error.HTTPError as e:
                    try:
                        pr_check_ok = False
                        pr_check_error = str(e)
                    finally:
                        e.close()
                except (urllib.error.URLError, ValueError, OSError) as e:
                    pr_check_ok = False
                    pr_check_error = str(e)

        results: list[dict[str, Any]] = []
        for pid in pids:
            local = local_by_pid[pid]
            reported_elsewhere = elsewhere_by_pid[pid] is not None or bool(local and local.get("solved_elsewhere"))
            blocked_reasons = _compute_blocked_reasons(
                local=local,
                reported_elsewhere=reported_elsewhere,
            )
            pid_lower = pid.lower()
            competing_prs = [pr for pr in all_prs if pid_lower in str(pr.get("title") or "").lower()]
            if competing_prs:
                blocked_reasons.append("competing_pr")
            team = load_plan(pid, team_dir)
            results.append(
                {
                    "problem_id": pid,
                    "indexed": local is not None,
                    "safe_to_attempt": len(blocked_reasons) == 0,
                    "blocked_reasons": blocked_reasons,
                    "competing_prs": competing_prs,
                    "has_team_plan": team is not None,
                    "difficulty": local.get("difficulty") if local else None,
                }
            )
        out = {
            "count": len(results),
            "pr_check_ok": pr_check_ok,
            "items": results,
        }
        if pr_check_error is not None:
            out["pr_check_error"] = pr_check_error
        return out

    if name == "lts_science_problems":
        domain = _require_str(args, "domain")
        if domain not in ("physics", "biology"):
            raise ValueError(f"argument domain must be 'physics' or 'biology' (got {domain!r})")
        raw_query = args.get("query")
        if raw_query is None:
            query = ""
        elif isinstance(raw_query, str):
            query = raw_query.strip()
        else:
            raise ValueError("argument query must be a string")
        limit = max(1, min(_opt_int(args, "limit", 20), 200))
        try:
            data = http_get_json(f"{site}/api/{domain}", timeout=10.0)
        except urllib.error.HTTPError as e:
            try:
                return {"ok": False, "domain": domain, "error": str(e)}
            finally:
                e.close()
        except (urllib.error.URLError, ValueError, OSError) as e:
            return {"ok": False, "domain": domain, "error": str(e)}
        if not isinstance(data, dict):
            return {"ok": False, "domain": domain, "error": "unexpected science API response"}
        raw_problems = data.get("problems")
        problems = [p for p in raw_problems if isinstance(p, dict)] if isinstance(raw_problems, list) else []
        raw_count = data.get("count")
        count = raw_count if isinstance(raw_count, int) else len(problems)
        if query:
            q_low = query.lower()
            filtered = [
                p
                for p in problems
                if q_low in str(p.get("id") or "").lower()
                or q_low in str(p.get("title") or "").lower()
                or q_low in str(p.get("statement") or "").lower()
            ]
        else:
            filtered = problems
        items = []
        for p in filtered[:limit]:
            stmt = str(p.get("statement") or "")
            if len(stmt) > 400:
                stmt = stmt[:397] + "..."
            entry: dict[str, Any] = {
                "id": p.get("id"),
                "title": p.get("title"),
                "statement": stmt,
            }
            for extra_key in ("status", "challenge", "difficulty"):
                if extra_key in p:
                    entry[extra_key] = p[extra_key]
            items.append(entry)
        return {
            "domain": domain,
            "total": count,
            "matched": len(filtered),
            "take": data.get("take"),
            "verification": data.get("verification"),
            "items": items,
        }

    if name == "lts_team_create_plan":
        pid = _require_str(args, "problem_id")
        if "strategy" not in args or args["strategy"] is None:
            raise ValueError("missing required argument: strategy")
        if not isinstance(args["strategy"], str):
            raise ValueError("argument strategy must be a string")
        strategy = args["strategy"]
        lemmas = args.get("lemmas")
        if lemmas is not None and not isinstance(lemmas, list):
            raise ValueError("argument lemmas must be an array")
        plan_text = str(args.get("plan_text") or "")
        if not strategy.strip() and not lemmas and not plan_text.strip():
            raise ValueError("strategy must be non-empty when no lemmas or plan_text are provided")
        return create_or_merge_plan(
            problem_id=pid,
            strategy=strategy,
            lemmas=lemmas,
            plan_text=plan_text,
            author=str(args.get("author") or "anonymous"),
            team_dir=team_dir,
        )

    if name == "lts_team_status":
        pid = _require_str(args, "problem_id")
        plan = get_plan_status(pid, team_dir)
        if plan is None:
            return {"ok": False, "error": f"no team plan for {pid}"}
        return {"ok": True, "plan": plan}

    if name == "lts_team_claim_lemma":
        return claim_lemma(
            problem_id=_require_str(args, "problem_id"),
            lemma_name=_require_str(args, "lemma_name"),
            agent_id=_require_str(args, "agent_id"),
            lease_seconds=_opt_int(args, "lease_seconds", 3600),
            team_dir=team_dir,
        )

    if name == "lts_team_post_result":
        return post_result(
            problem_id=_require_str(args, "problem_id"),
            kind=_require_str(args, "kind"),
            author=_require_str(args, "author"),
            lemma_name=str(args.get("lemma_name") or ""),
            lean_code=str(args.get("lean_code") or ""),
            note=str(args.get("note") or ""),
            team_dir=team_dir,
        )

    if name == "lts_team_ratchet":
        raw_lean_code = args.get("lean_code")
        if raw_lean_code is not None and not isinstance(raw_lean_code, str):
            raise ValueError("argument lean_code must be a string")
        return record_ratchet(
            problem_id=_require_str(args, "problem_id"),
            lemma_name=_require_str(args, "lemma_name"),
            author=_opt_str(args, "author", "anonymous"),
            hypothesis=_opt_str(args, "hypothesis", "ratchet attempt"),
            sorry_count=_require_int(args, "sorry_count"),
            prooflen_bytes=_opt_int(args, "prooflen_bytes", 0),
            lean_code=raw_lean_code or "",
            team_dir=team_dir,
        )

    if name == "lts_team_export_plan":
        return export_lts_board(_require_str(args, "problem_id"), team_dir=team_dir)

    if name == "lts_wiki_search":
        query = _require_str(args, "query")
        limit = max(1, min(_opt_int(args, "limit", 10), 30))
        q_enc = urllib.parse.quote(query, safe="")
        data, err = _wiki_get_json(f"{wiki}/api/search?q={q_enc}&limit={limit}")
        if err is not None:
            return {"ok": False, "error": err}
        if not isinstance(data, dict):
            return {"ok": False, "error": "unexpected wiki search response"}
        raw_items = data.get("hits") if data.get("hits") is not None else data.get("items")
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            return {"ok": False, "error": "unexpected wiki search response"}
        hits = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            hits.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "kind": item.get("kind"),
                    "status": item.get("status"),
                    "private": item.get("private"),
                    "problemId": item.get("problemId"),
                    "file": item.get("file"),
                    "signature": _truncate_text(item.get("signature"), 300),
                }
            )
        return {"ok": True, "query": query, "count": len(hits), "hits": hits}

    if name == "lts_wiki_decl":
        decl_id = _require_int(args, "decl_id")
        if decl_id <= 0:
            raise ValueError("argument decl_id must be > 0")
        data, err = _wiki_get_json(f"{wiki}/api/decl/{decl_id}")
        if err is not None:
            return {"ok": False, "error": err}
        if not isinstance(data, dict) or data.get("id") is None:
            return {"ok": False, "error": "unexpected wiki decl response"}
        decl = {
            k: data.get(k)
            for k in ("id", "name", "kind", "status", "private", "signature", "doc", "file", "problemId", "url")
        }
        return {"ok": True, "decl": decl}

    if name == "lts_wiki_frontier":
        limit = max(1, min(_opt_int(args, "limit", 10), 25))
        data, err = _wiki_get_json(f"{wiki}/api/frontier?limit={limit}")
        if err is not None:
            return {"ok": False, "error": err}
        if not isinstance(data, dict):
            return {"ok": False, "error": "unexpected wiki frontier response"}
        raw_items = data.get("items")
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            return {"ok": False, "error": "unexpected wiki frontier response"}
        items = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_leaves = item.get("leaves")
            leaves = []
            if isinstance(raw_leaves, list):
                for leaf in raw_leaves:
                    if not isinstance(leaf, dict):
                        continue
                    decl_ids = leaf.get("declIds")
                    leaves.append(
                        {
                            "node": leaf.get("node"),
                            "name": leaf.get("name"),
                            "file": leaf.get("file"),
                            "declIds": decl_ids if isinstance(decl_ids, list) else [],
                            "statement": _truncate_text(leaf.get("statement"), 250),
                        }
                    )
            items.append(
                {
                    "problemId": item.get("problemId"),
                    "title": item.get("title"),
                    "openNeeded": item.get("openNeeded"),
                    "ready": item.get("ready"),
                    "leaves": leaves,
                }
            )
        return {"ok": True, "count": len(items), "items": items}

    if name == "lts_wiki_unlocks":
        raw_state = args.get("state")
        if raw_state is None:
            state = "next"
        elif isinstance(raw_state, str):
            state = raw_state.strip()
        else:
            raise ValueError("argument state must be a string")
        if state not in ("next", "ready", "all", ""):
            raise ValueError(f"argument state must be 'next', 'ready', or 'all' (got {state!r})")
        limit = max(1, min(_opt_int(args, "limit", 10), 25))
        include_reuse = _opt_bool(args, "include_reuse", False)
        qs = f"state={urllib.parse.quote(state, safe='')}&limit={limit}" if state not in ("", "all") else f"limit={limit}"
        data, err = _wiki_get_json(f"{wiki}/api/unlocks?{qs}")
        if err is not None:
            return {"ok": False, "error": err}
        if not isinstance(data, dict):
            return {"ok": False, "error": "unexpected wiki unlocks response"}
        raw_items = data.get("items")
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            return {"ok": False, "error": "unexpected wiki unlocks response"}
        items = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_red = item.get("reduction")
            reduction_id = raw_red.get("id") if isinstance(raw_red, dict) else raw_red
            raw_proof = item.get("proof")
            proof_url = raw_proof.get("url") if isinstance(raw_proof, dict) else None
            items.append(
                {
                    "problemId": item.get("problemId"),
                    "title": item.get("title"),
                    "node": item.get("node"),
                    "nodeDeclId": item.get("nodeDeclId"),
                    "reduction": reduction_id,
                    "proof": proof_url,
                    "nodeStatement": _truncate_text(item.get("nodeStatement"), 250),
                }
            )
        out: dict[str, Any] = {"ok": True, "state": state, "count": len(items), "items": items}
        if include_reuse:
            reuse_data, reuse_err = _wiki_get_json(f"{wiki}/api/reuse?limit={limit}")
            reuse_candidates = []
            if isinstance(reuse_data, dict) and isinstance(reuse_data.get("candidates"), list):
                for cand in reuse_data["candidates"]:
                    if not isinstance(cand, dict):
                        continue
                    reuse_candidates.append(
                        {
                            "problemId": cand.get("problemId"),
                            "openId": cand.get("openId"),
                            "openName": cand.get("openName"),
                            "openFile": cand.get("openFile"),
                            "solvedId": cand.get("solvedId"),
                            "solvedName": cand.get("solvedName"),
                            "proofFile": cand.get("proofFile"),
                        }
                    )
            out["reuse_candidates"] = reuse_candidates
            if reuse_err is not None:
                out["reuse_error"] = reuse_err
        return out

    if name == "lts_review_next":
        limit = max(1, min(_opt_int(args, "limit", 3), 10))
        raw_source = args.get("source")
        if raw_source is None:
            source = ""
        elif isinstance(raw_source, str):
            source = raw_source.strip()
        else:
            raise ValueError("argument source must be a string")
        include_live = _opt_bool(args, "include_live", True)
        with closing(connect(db_path)) as conn:
            items = query_review_candidates(conn, source=source, limit=limit)
            indexed_total = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0] if not items else None
        if include_live and items:
            for item in items[:3]:
                q_id = urllib.parse.quote(str(item["id"]), safe="")
                data, err = _safe_get_json(f"{site}/api/problems/{q_id}", timeout=10.0)
                if err is not None:
                    item["live_error"] = err
                elif not isinstance(data, dict):
                    item["live_error"] = "unexpected live problem response"
                else:
                    item["source_ref"] = data.get("ref")
                    item["lean"] = data.get("lean")
                    item["statement"] = _truncate_text(data.get("statement"), 500)
                    item["module"] = data.get("module")
                    item["proofFile"] = data.get("proofFile")
                    item["solution"] = data.get("solution")
        out = {
            "count": len(items),
            "items": items,
            "review_form_url": f"https://github.com/{repo}/issues/new?template=review-report.yml",
            "checklist": [
                "Compare original source_ref against Lean declaration",
                "Check quantifier order, domains, endpoints, signs, and logical polarity",
                "Check for empty-domain or vacuous-assumption bugs",
                "Check literature to verify result was not already known",
            ],
        }
        if not items:
            out["hint"] = (
                "Local SQLite index is empty. Call lts_sync (e.g. kind='all', max_pages=10) or lts_refresh_live first."
                if indexed_total == 0
                else "No solved unconfirmed review candidates found in local index. Try lts_sync(kind='all') or lts_refresh_live, or clear the source filter."
            )
        return out

    raise ValueError(f"unknown tool: {name}")


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def dispatch_rpc(
    msg: Any,
    db_path: Path = DEFAULT_DB,
    team_dir: Path = DEFAULT_TEAM_DIR,
    site: str = DEFAULT_SITE,
    repo: str = DEFAULT_REPO,
    wiki: str = DEFAULT_WIKI,
    role: str = "full",
) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return _rpc_error(None, -32600, "Invalid Request: expected JSON object")

    req_id = msg.get("id")
    has_id = "id" in msg and req_id is not None
    method = msg.get("method")
    if not isinstance(method, str) or not method:
        return _rpc_error(req_id if has_id else None, -32600, "Invalid Request: missing or invalid method")

    if method.startswith("notifications/"):
        return None

    raw_params = msg.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return _rpc_error(req_id if has_id else None, -32602, "Invalid params: params must be an object")
    params: dict[str, Any] = raw_params or {}

    if not has_id:
        return None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "initialize":
        requested = params.get("protocolVersion")
        negotiated = requested if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "lts-mcp", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": resolve_role_tools(role)}}
    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _rpc_error(req_id, -32602, "Invalid params: missing tool name")
        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, dict):
            return _rpc_error(req_id, -32602, "Invalid params: arguments must be an object")
        enabled_tools = resolve_role_tools(role)
        enabled_names = {t["name"] for t in enabled_tools}
        if tool_name in ALL_TOOL_NAMES and tool_name not in enabled_names:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [
                        {
                            "type": "text",
                            "text": f"tool {tool_name} is not enabled in role '{role}'; start lts-mcp with --role full or include the matching role",
                        }
                    ],
                },
            }
        try:
            res = handle_tool(
                tool_name,
                raw_args or {},
                db_path=db_path,
                team_dir=team_dir,
                site=site,
                repo=repo,
                wiki=wiki,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, separators=(",", ":"))}]},
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": str(e)}]},
            }
    return _rpc_error(req_id, -32601, f"method not found: {method}")


def process_line(
    line: str,
    db_path: Path = DEFAULT_DB,
    team_dir: Path = DEFAULT_TEAM_DIR,
    site: str = DEFAULT_SITE,
    repo: str = DEFAULT_REPO,
    wiki: str = DEFAULT_WIKI,
    role: str = "full",
) -> dict[str, Any] | None:
    stripped = line.strip()
    if not stripped:
        return None
    try:
        msg = json.loads(stripped)
    except ValueError:
        return _rpc_error(None, -32700, "Parse error")
    return dispatch_rpc(msg, db_path=db_path, team_dir=team_dir, site=site, repo=repo, wiki=wiki, role=role)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Zero-dependency stdio JSON-RPC 2.0 MCP server for Left to Solve.")
    ap.add_argument(
        "--role",
        default=os.environ.get("LTS_ROLE", "full"),
        help="Comma-separated tool role profile (full, solver, reviewer, team, science, ops; default: LTS_ROLE or 'full').",
    )
    ap.add_argument(
        "--check-update",
        action="store_true",
        help="Check GitHub for a newer lts-mcp release/tag, print JSON status, and exit.",
    )
    ap.add_argument(
        "--update",
        action="store_true",
        help="Upgrade lts-mcp via pip from GitHub and exit.",
    )
    args = ap.parse_args(argv)
    if args.check_update:
        sys.stdout.write(json.dumps(check_for_update(force=True), indent=2, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 0
    if args.update:
        return run_self_update()
    try:
        resolve_role_tools(args.role)
    except ValueError as exc:
        ap.error(str(exc))
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        reply = process_line(line, role=args.role)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
