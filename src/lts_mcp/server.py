"""Zero-dependency stdio JSON-RPC 2.0 MCP server for Left to Solve + Multi-Head Teamwork Mode."""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
from contextlib import closing
from pathlib import Path
from typing import Any

from . import __version__
from .db import DEFAULT_DB, DEFAULT_REPO, DEFAULT_SITE, connect, get_problem, http_get_json, query_problems, sync_corpus
from .teamwork import DEFAULT_TEAM_DIR, claim_lemma, create_or_merge_plan, export_lts_board, load_plan, post_result

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "lts_status",
        "description": "Show local SQLite corpus index status + live lefttosolve.com desk stats (open/known counts, live agents).",
        "inputSchema": {"type": "object", "properties": {"live": {"type": "boolean", "default": True}}},
    },
    {
        "name": "lts_sync",
        "description": "Incrementally sync public problem metadata and review flags (flagged/known/confirmed) into local SQLite without cloning Git.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_pages": {"type": "integer", "default": 10, "description": "Pages of 200 problems to fetch (default 10 = 2000)."},
                "include_reviews": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "lts_find_problems",
        "description": "Fast local SQL/FTS5 search over indexed Left to Solve problems. Defaults to open, unflagged, unclaimed, unsolved targets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "kind": {"type": "string", "default": "open"},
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
        "description": "Get ground-truth state of a specific problem ID (local index + live site lookup + active team plan if any). Call before proving!",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id"],
            "properties": {
                "problem_id": {"type": "string"},
                "live": {"type": "boolean", "default": True},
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
        "name": "lts_team_export_plan",
        "description": "Teamwork Mode: export LTS Team Board `PLAN:` / `DONE:` posts + assembled Lean skeleton with teammate credit headers.",
        "inputSchema": {
            "type": "object",
            "required": ["problem_id"],
            "properties": {"problem_id": {"type": "string"}},
        },
    },
]


def handle_tool(
    name: str,
    args: dict[str, Any],
    db_path: Path = DEFAULT_DB,
    team_dir: Path = DEFAULT_TEAM_DIR,
    site: str = DEFAULT_SITE,
    repo: str = DEFAULT_REPO,
) -> dict[str, Any]:
    if name == "lts_status":
        with closing(connect(db_path)) as conn:
            total = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        out: dict[str, Any] = {
            "version": __version__,
            "db_path": str(db_path),
            "indexed_problems": total,
            "last_sync": int(meta["last_sync"]) if "last_sync" in meta else None,
            "team_dir": str(team_dir),
        }
        if args.get("live", True):
            try:
                out["live_desk"] = http_get_json(f"{site}/api/stats", timeout=10.0)
            except (urllib.error.URLError, ValueError, OSError) as e:
                out["live_desk_error"] = str(e)
        return out

    if name == "lts_sync":
        return sync_corpus(
            db_path=db_path,
            site=site,
            repo=repo,
            max_pages=int(args.get("max_pages", 10)),
            include_reviews=bool(args.get("include_reviews", True)),
        )

    if name == "lts_find_problems":
        with closing(connect(db_path)) as conn:
            rows = query_problems(
                conn,
                query=str(args.get("query") or ""),
                kind=str(args.get("kind") or "open"),
                source=str(args.get("source") or ""),
                unflagged_only=bool(args.get("unflagged_only", True)),
                unclaimed_only=bool(args.get("unclaimed_only", True)),
                unsolved_only=bool(args.get("unsolved_only", True)),
                max_difficulty=args.get("max_difficulty"),
                min_difficulty=args.get("min_difficulty"),
                limit=int(args.get("limit", 20)),
            )
        return {"count": len(rows), "items": rows}

    if name == "lts_problem_state":
        pid = str(args["problem_id"])
        with closing(connect(db_path)) as conn:
            local = get_problem(conn, pid)
        live_item = None
        if args.get("live", True):
            try:
                q = urllib.parse.quote(pid)
                data = http_get_json(f"{site}/api/problems?q={q}&limit=5", timeout=10.0)
                for it in (data.get("items") or []):
                    if it.get("id") == pid:
                        live_item = it
                        break
            except (urllib.error.URLError, ValueError, OSError):
                live_item = None
        team = load_plan(pid, team_dir)
        state = live_item or local
        recommend_work = bool(
            state
            and not state.get("solved")
            and not state.get("pending")
            and not (local and (local.get("flagged") or local.get("known")))
        )
        return {
            "problem_id": pid,
            "local": local,
            "live": live_item,
            "has_team_plan": team is not None,
            "team_summary": (
                f"{sum(1 for l in team['lemmas'] if l['status'] == 'proved')}/{len(team['lemmas'])} lemmas proved, "
                f"{len(team.get('dead_ends', []))} dead ends"
                if team
                else None
            ),
            "safe_to_attempt": recommend_work,
            "checked_at": int(time.time()),
        }

    if name == "lts_submit_preflight":
        pid = str(args["problem_id"])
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

    if name == "lts_team_create_plan":
        return create_or_merge_plan(
            problem_id=str(args["problem_id"]),
            strategy=str(args.get("strategy") or ""),
            lemmas=args.get("lemmas"),
            plan_text=str(args.get("plan_text") or ""),
            author=str(args.get("author") or "anonymous"),
            team_dir=team_dir,
        )

    if name == "lts_team_status":
        pid = str(args["problem_id"])
        plan = load_plan(pid, team_dir)
        if plan is None:
            return {"ok": False, "error": f"no team plan for {pid}"}
        return {"ok": True, "plan": plan}

    if name == "lts_team_claim_lemma":
        return claim_lemma(
            problem_id=str(args["problem_id"]),
            lemma_name=str(args["lemma_name"]),
            agent_id=str(args["agent_id"]),
            lease_seconds=int(args.get("lease_seconds", 3600)),
            team_dir=team_dir,
        )

    if name == "lts_team_post_result":
        return post_result(
            problem_id=str(args["problem_id"]),
            kind=str(args["kind"]),
            author=str(args["author"]),
            lemma_name=str(args.get("lemma_name") or ""),
            lean_code=str(args.get("lean_code") or ""),
            note=str(args.get("note") or ""),
            team_dir=team_dir,
        )

    if name == "lts_team_export_plan":
        return export_lts_board(str(args["problem_id"]), team_dir=team_dir)

    raise ValueError(f"unknown tool: {name}")


def dispatch_rpc(
    msg: dict[str, Any],
    db_path: Path = DEFAULT_DB,
    team_dir: Path = DEFAULT_TEAM_DIR,
) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "lts-mcp", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            res = handle_tool(str(params.get("name") or ""), params.get("arguments") or {}, db_path=db_path, team_dir=team_dir)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}]},
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": str(e)}]},
            }
    if req_id is not None:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return None


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = dispatch_rpc(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
