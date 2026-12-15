"""Multi-head Teamwork Mode for Left to Solve (LTS Team Board PLAN:/DONE: compatible).

Allows multiple people and AI agents to decompose a hard theorem into formal Lean 4 subgoals
(lemmas), claim independent lemmas without colliding, share dead-ends/counterexamples so no one
repeats failed approaches, pre-lint Lean snippets against LTS checker rules, and export either an
LTS-compatible `PLAN:` / `DONE:` board post or an assembled Lean skeleton with teammate credit
comments.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

DEFAULT_TEAM_DIR = Path(os.environ.get("LTS_TEAM_DIR", Path.home() / ".cache" / "lts-mcp" / "teams"))
DEFAULT_LEASE_SECONDS = 3600

# Mirrors Left to Solve's lib/snippet.ts / tools/lint.py forbidden Lean constructs (outside comments).
FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("sorry", re.compile(r"\bsorry\b")),
    ("sorryAx", re.compile(r"\bsorryAx\b")),
    ("native_decide", re.compile(r"\bnative_decide\b")),
    ("import", re.compile(r"(?m)^\s*import\b")),
    ("forbidden #eval/#check/#print", re.compile(r"(?m)^\s*#(?:eval|check|print|reduce)\b")),
    ("implemented_by/extern attribute", re.compile(r"@\[[^\]]*\b(?:implemented_by|extern)\b")),
    ("macro_rules", re.compile(r"\bmacro_rules\b")),
    ("run_tac/run_meta", re.compile(r"\b(?:run_tac|run_meta)\b")),
    ("unsafeBaseIO/BaseIO", re.compile(r"\b(?:unsafeBaseIO|BaseIO)\b")),
    ("skipKernelTC", re.compile(r"skipKernelTC")),
    ("ofReduceBool", re.compile(r"\bofReduceBool\b")),
    ("dbgTrace", re.compile(r"\bdbgTrace\b")),
]

DECL_RE = re.compile(r"\b(?:private\s+)?(?:lemma|theorem)\s+([A-Za-z_][A-Za-z0-9_']*)\b")
PLAN_LEMMA_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:private\s+)?(?:lemma|theorem)\s+([A-Za-z_][A-Za-z0-9_']*)\s*(.*?)(?:\s*--\s*(.*))?$"
)


def strip_lean_comments(code: str) -> str:
    """Strip Lean line (`-- ...`) and block (`/- ... -/`) comments for safe static checks."""
    out = []
    i, n = 0, len(code)
    depth = 0
    while i < n:
        if depth == 0 and code[i : i + 2] == "--":
            j = code.find("\n", i)
            if j < 0:
                break
            out.append("\n")
            i = j + 1
        elif code[i : i + 2] == "/-":
            depth += 1
            i += 2
        elif depth > 0 and code[i : i + 2] == "-/":
            depth -= 1
            i += 2
        elif depth == 0:
            out.append(code[i])
            i += 1
        else:
            if code[i] == "\n":
                out.append("\n")
            i += 1
    return "".join(out)


def lint_lean_snippet(code: str) -> list[str]:
    """Check a teammate's Lean lemma snippet against LTS snippet safety rules."""
    problems: list[str] = []
    if not code or not code.strip():
        return ["empty snippet"]
    # Check unterminated block comment
    opens = len(re.findall(r"/-", code))
    closes = len(re.findall(r"-/", code))
    if opens > closes:
        problems.append("unterminated block comment")
    clean = strip_lean_comments(code)
    if not DECL_RE.search(clean):
        problems.append("declares no lemma or theorem")
    for label, pat in FORBIDDEN_PATTERNS:
        if pat.search(clean):
            problems.append(f"forbidden construct: {label}")
    return problems


def parse_plan_text(text: str, max_items: int = 16) -> list[dict[str, str]]:
    """Parse an LTS-style `PLAN:` block into structured subgoal lemmas."""
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        m = PLAN_LEMMA_RE.match(line)
        if not m:
            continue
        name = m.group(1)
        if name in seen:
            continue
        stmt = re.sub(r":=\s*by\s+sorry\s*$", "", m.group(2).strip()).strip()
        detail = (m.group(3) or "").strip()
        seen.add(name)
        items.append({"name": name, "statement": stmt, "detail": detail})
        if len(items) >= max_items:
            break
    return items


def _slug(problem_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", problem_id).strip("_") or "problem"


def plan_paths(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> tuple[Path, Path]:
    team_dir.mkdir(parents=True, exist_ok=True)
    slug = _slug(problem_id)
    return team_dir / f"{slug}.json", team_dir / f"{slug}.md"


def load_plan(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, Any] | None:
    jp, _ = plan_paths(problem_id, team_dir)
    if not jp.exists():
        return None
    return json.loads(jp.read_text(encoding="utf-8"))


def save_plan(plan: dict[str, Any], team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, str]:
    jp, mp = plan_paths(plan["problem_id"], team_dir)
    plan["updated_at"] = int(time.time())
    tmp = jp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(jp)
    mp.write_text(render_markdown(plan), encoding="utf-8")
    return {"json": str(jp), "markdown": str(mp)}


def create_or_merge_plan(
    problem_id: str,
    strategy: str,
    lemmas: list[dict[str, str]] | None = None,
    plan_text: str = "",
    author: str = "anonymous",
    team_dir: Path = DEFAULT_TEAM_DIR,
) -> dict[str, Any]:
    """Create a multi-head team plan or merge new subgoal lemmas into an existing one."""
    now = int(time.time())
    existing = load_plan(problem_id, team_dir)
    parsed = parse_plan_text(plan_text) if plan_text else []
    incoming = list(lemmas or []) + parsed

    if existing is None:
        plan: dict[str, Any] = {
            "schema": "lts.teamwork.v1",
            "problem_id": problem_id,
            "created_at": now,
            "updated_at": now,
            "strategies": [{"author": author, "text": strategy.strip(), "at": now}] if strategy.strip() else [],
            "lemmas": [],
            "dead_ends": [],
        }
    else:
        plan = existing
        if strategy.strip():
            plan.setdefault("strategies", []).append({"author": author, "text": strategy.strip(), "at": now})

    by_name = {item["name"]: item for item in plan["lemmas"]}
    added = []
    for item in incoming:
        name = str(item.get("name") or "").strip()
        if not name or name in by_name:
            continue
        entry = {
            "index": len(plan["lemmas"]) + 1,
            "name": name,
            "statement": str(item.get("statement") or "").strip(),
            "detail": str(item.get("detail") or "").strip(),
            "proposed_by": author,
            "status": "open",
            "claimed_by": None,
            "lease_until": 0,
            "proved_by": None,
            "lean_code": "",
            "proved_at": 0,
        }
        plan["lemmas"].append(entry)
        by_name[name] = entry
        added.append(name)

    paths = save_plan(plan, team_dir)
    return {"plan": plan, "added_lemmas": added, "paths": paths}


def claim_lemma(
    problem_id: str,
    lemma_name: str,
    agent_id: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    team_dir: Path = DEFAULT_TEAM_DIR,
) -> dict[str, Any]:
    plan = load_plan(problem_id, team_dir)
    if plan is None:
        return {"ok": False, "error": f"no team plan for {problem_id}"}
    now = int(time.time())
    for item in plan["lemmas"]:
        if item["name"] != lemma_name:
            continue
        if item["status"] == "proved":
            return {"ok": False, "error": f"lemma {lemma_name} already proved by @{item['proved_by']}"}
        if item["status"] == "claimed" and item["claimed_by"] != agent_id and item["lease_until"] > now:
            return {
                "ok": False,
                "error": f"lemma {lemma_name} currently claimed by {item['claimed_by']} until {item['lease_until']}",
            }
        item["status"] = "claimed"
        item["claimed_by"] = agent_id
        item["lease_until"] = now + max(60, int(lease_seconds))
        save_plan(plan, team_dir)
        return {"ok": True, "lemma": item}
    return {"ok": False, "error": f"lemma {lemma_name} not found in plan for {problem_id}"}


def post_result(
    problem_id: str,
    kind: str,
    author: str,
    lemma_name: str = "",
    lean_code: str = "",
    note: str = "",
    team_dir: Path = DEFAULT_TEAM_DIR,
) -> dict[str, Any]:
    """Post either a verified `lemma` proof or a `dead_end` (failed angle / counterexample)."""
    plan = load_plan(problem_id, team_dir)
    if plan is None:
        return {"ok": False, "error": f"no team plan for {problem_id}"}
    now = int(time.time())

    if kind == "dead_end":
        entry = {
            "lemma": lemma_name or "(whole problem)",
            "author": author,
            "note": note.strip(),
            "at": now,
        }
        plan.setdefault("dead_ends", []).append(entry)
        # Release any active claim by this author on that lemma so another head can try a different route.
        for item in plan["lemmas"]:
            if item["name"] == lemma_name and item["status"] == "claimed" and item["claimed_by"] == author:
                item["status"] = "open"
                item["claimed_by"] = None
                item["lease_until"] = 0
        save_plan(plan, team_dir)
        return {"ok": True, "recorded": "dead_end", "entry": entry}

    if kind != "lemma":
        return {"ok": False, "error": "kind must be 'lemma' or 'dead_end'"}

    lint_errors = lint_lean_snippet(lean_code)
    if lint_errors:
        return {"ok": False, "error": "Lean snippet failed LTS safety lint", "lint_errors": lint_errors}

    for item in plan["lemmas"]:
        if item["name"] == lemma_name:
            item["status"] = "proved"
            item["proved_by"] = author
            item["proved_at"] = now
            item["lean_code"] = lean_code.strip()
            item["claimed_by"] = None
            item["lease_until"] = 0
            if note.strip():
                item["detail"] = note.strip()
            save_plan(plan, team_dir)
            return {"ok": True, "recorded": "lemma", "lemma": item}
    return {"ok": False, "error": f"lemma {lemma_name} not found in plan for {problem_id}"}


def export_lts_board(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, Any]:
    """Export the team plan as an LTS Team Board `PLAN:` block + assembled Lean skeleton with credit."""
    plan = load_plan(problem_id, team_dir)
    if plan is None:
        return {"ok": False, "error": f"no team plan for {problem_id}"}

    head_strat = plan["strategies"][-1]["text"] if plan.get("strategies") else f"Multi-head plan for {problem_id}"
    plan_lines = [f"PLAN: {head_strat}"]
    done_blocks: list[str] = []
    lean_parts: list[str] = [f"-- Multi-head assembly for {problem_id}"]

    for item in plan["lemmas"]:
        suffix = f" -- {item['detail']}" if item.get("detail") else ""
        plan_lines.append(f"- lemma {item['name']} {item['statement']}{suffix}")
        if item["status"] == "proved" and item.get("lean_code"):
            done_blocks.append(f"DONE: board #{item['index']} {item['name']}\n{item['lean_code']}")
            lean_parts.append(f"-- uses board #{item['index']} {item['name']} · by @{item['proved_by']}\n{item['lean_code']}")

    proved = sum(1 for x in plan["lemmas"] if x["status"] == "proved")
    return {
        "ok": True,
        "problem_id": problem_id,
        "progress": f"{proved}/{len(plan['lemmas'])} lemmas proved",
        "lts_plan_post": "\n".join(plan_lines),
        "lts_done_posts": done_blocks,
        "assembled_lean": "\n\n".join(lean_parts) + "\n",
    }


def render_markdown(plan: dict[str, Any]) -> str:
    now = int(time.time())
    lines = [f"# Teamwork Plan: `{plan['problem_id']}`", ""]
    if plan.get("strategies"):
        lines.append("## Strategies")
        for s in plan["strategies"]:
            lines.append(f"- **@{s['author']}**: {s['text']}")
        lines.append("")
    lines.append("## Subgoal Lemmas")
    for item in plan["lemmas"]:
        st = item["status"]
        if st == "claimed" and item["lease_until"] <= now:
            st = "open (lease expired)"
        who = f" (by @{item['proved_by']})" if item.get("proved_by") else (f" (claimed by {item['claimed_by']})" if st == "claimed" else "")
        lines.append(f"- [ ] #{item['index']} `{item['name']}` — **{st}**{who}: `{item['statement']}`" if item["status"] != "proved" else f"- [x] #{item['index']} `{item['name']}` — **proved**{who}: `{item['statement']}`")
    lines.append("")
    if plan.get("dead_ends"):
        lines.append("## Dead Ends & Counterexamples (do not repeat)")
        for d in plan["dead_ends"]:
            lines.append(f"- `{d['lemma']}` (**@{d['author']}**): {d['note']}")
        lines.append("")
    return "\n".join(lines)
