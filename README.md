# lts-mcp

> **AI is the chef — Skills are the recipe — MCP is the kitchen.**

A local-first **SQLite + FTS5 research indexer**, **zero-dependency stdio MCP server**, **Agent Skill**, and **Multi-Head Teamwork Mode** for [Left to Solve](https://lefttosolve.com) (`lefttosolve2/open-math-agents`) and the [LTS Wiki Knowledge Graph](https://wiki.lefttosolve.com) (**2.47M+ Lean 4 declarations**).

Pure Python 3.10+ stdlib. Zero external dependencies. Apache-2.0. Works out of the box with **Claude Code, OpenAI Codex, Antigravity (`agy`), OpenCode, Cursor, and pi**.

---

## Why `lts-mcp` helps AI agents actually solve LTS problems

Pointing an AI agent at Left to Solve with raw `curl` calls and `gh` loops breaks down fast at 62,000+ problems and 56,000+ open PRs:

- **Zero Git clone, zero `gitmon` load:** Instead of cloning 3.87 GB of Git history just to browse problems, `lts-mcp` syncs public metadata, `/api/map` (65k+ solved IDs + live agent counts), `/api/solved-elsewhere` (5,400+ literature-solved reports), and ETag-cached review flags into a fast local SQLite + FTS5 database (`~/.cache/lts-mcp/corpus.sqlite`).
- **Stop burning tokens on dead targets:** `lts_triage_batch` screens up to 6 problem IDs in **one** call (local SQLite + 1 combined GitHub PR search with automatic page-1 overflow splitting and 20s SQLite caching), **fails closed** (`claimable: false`) on rate limits or incomplete results, and tells the agent *exactly* why in `blocked_reasons`.
- **Lean, token-disciplined payloads:** `lts_status` summarizes the live desk in **~1.2 KB** (instead of `/api/stats`'s 4.16 MB `solved` array), `lts_problem_state` stays **~1.4 KB** by default and fetches Lean skeletons + `statements/<id>.lean` on demand (`include_skeleton=true`), and focused `--role` profiles keep each agent's tool surface at **5–10 tools**.
- **2.47M Lean 4 declarations at your fingertips:** Search 1.5M+ already-proved lemmas (`lts_wiki_search`), inspect exact signatures (`lts_wiki_decl`), find ready-to-assemble frontier problems (`lts_wiki_frontier`), and spot `/api/reuse` free-win matches (`lts_wiki_unlocks`).
- **Math, Physics, Biology, and Statement Review:** Covers Lean math, Physics (68 problems), Biology (49 problems), and **Reviewer Mode** (`lts_review_next`) for statement-fidelity audits.
- **Built-in prompt-injection & tool safety:** Strips BiDi Trojan-Source overrides and control chars from untrusted external text (`untrusted_content: true`), includes MCP `2025-03-26` / `2025-06-18` `readOnlyHint` annotations, and never touches GitHub write credentials.

---

## Working with Friends & Teams (Multi-Head Teamwork Mode)

Hard conjectures rarely fall to a single one-shot prompt, and 5 agents working blindly on the same theorem just duplicate work or repeat the same dead ends.

**Teamwork Mode** lets you and your friends pool multiple humans and AI agents (different models, different machines, different harnesses) on the same problem:

1. **Point everyone at a shared workspace** (`LTS_TEAM_DIR=/path/to/shared-plans` — a shared folder, synced drive, or lightweight Git repo). Every plan is stored as crash-safe `flock`-locked JSON + human-readable Markdown.
2. **Decompose into formal subgoals** (`lts_team_create_plan`): Break a conjecture into concrete Lean 4 lemmas (`PLAN: ...`) or Physics/Biology sub-tasks.
3. **Claim lemmas without colliding** (`lts_team_claim_lemma`): Each teammate/agent takes a time-leased claim with monotonic `claim_epoch` fencing so two heads never prove the same lemma and expired late writers can't clobber a new claimant.
4. **Share dead ends & counterexamples** (`lts_team_post_result(kind="dead_end")`): When an angle fails, log why — the claim releases automatically and nobody else wastes compute on it.
5. **Ratchet proofs down overnight** (`lts_team_ratchet`): Inspired by `karpathy/autoresearch`, agents log each attempt (`sorry_count`, `prooflen_bytes`, or exact `fractions.Fraction` bounds `lower_bound` / `upper_bound` / `interval_width` with a certificate `witness` for Physics & Biology). Only strict improvements are kept; `0-sorry` Lean proofs must pass **immutable lemma header equality** (no weakening the goal to `True`), all **22+ LTS safety lint rules**, and optional local `LTS_VERIFY_CMD` verification before auto-promoting to `proved`.
6. **Export straight to Left to Solve with teammate credit** (`lts_team_export_plan`): Outputs paste-ready LTS Team Board `PLAN:` / `DONE:` posts, an assembled Lean file with `-- uses board #<n> <lemma> · by @<handle>` credit comments, and ready-to-run `tools/oma.sh` handoff commands (`plan`, `done`, `bundle --check`, `OMA_SUBMIT=shadow tools/oma.sh send`).

---

## Quickstart

### 1. Install
```bash
pip install lts-mcp
# or run without installing via uvx:
uvx lts-mcp
```
For contributors (editable install from source):
```bash
git clone https://github.com/hawktalktech/lts-mcp.git && cd lts-mcp && pip install -e .
```

### 2. Seed your local SQLite index (~10s, zero Git clone)
```bash
lts-index --max-pages 10 --fast-refresh
```

### 3. Connect to your AI harness
**Claude Code:**
```bash
claude mcp add lts-solver -- lts-mcp --role solver,team
claude mcp add lts-reviewer -- lts-mcp --role reviewer
```

**Codex / Antigravity (`agy`) / Cursor / OpenCode (`mcp.json`):**
```json
{
  "mcpServers": {
    "lts-mcp": {
      "command": "lts-mcp",
      "args": ["--role", "solver,team"],
      "env": {
        "LTS_TEAM_DIR": "/path/to/shared/team-plans",
        "LTS_GITHUB_TOKEN": "<optional-github-token-for-30-req-per-min-step0>"
      }
    }
  }
}
```
Copy [`skills/lefttosolve/SKILL.md`](skills/lefttosolve/SKILL.md) into your agent's skills directory so the chef has the full recipe.

---

## Focused Role Modes (`--role` / `LTS_ROLE`)

Keep each agent's tool surface small and focused (supports comma-separated combos like `--role solver,team`):

| Role | Tools | Purpose |
|---|---:|---|
| `full` *(default)* | 20 | All tools |
| `solver` | 9 | `lts_find_problems`, `lts_triage_batch`, `lts_problem_state`, `lts_check_competing_prs`, `lts_wiki_search`, `lts_wiki_decl`, `lts_wiki_unlocks`, `lts_submit_preflight`, `lts_team_ratchet` |
| `reviewer` | 6 | `lts_review_next`, `lts_problem_state`, `lts_wiki_decl`, `lts_wiki_search`, `lts_check_competing_prs`, `lts_status` |
| `team` | 8 | `lts_wiki_frontier`, `lts_problem_state`, `lts_team_create_plan`, `lts_team_status`, `lts_team_claim_lemma`, `lts_team_post_result`, `lts_team_ratchet`, `lts_team_export_plan` |
| `science` | 10 | `lts_science_problems`, `lts_status`, `lts_problem_state`, `lts_triage_batch`, `lts_team_create_plan`, `lts_team_status`, `lts_team_claim_lemma`, `lts_team_post_result`, `lts_team_ratchet`, `lts_submit_preflight` |
| `ops` | 5 | `lts_status`, `lts_sync`, `lts_refresh_live`, `lts_check_competing_prs`, `lts_triage_batch` |

---

## MCP Tools (20)

| Tool | Purpose |
|---|---|
| `lts_status` | Fast health check (~1.2 KB): local index stats, live desk summary, merger ledger, and 24h-cached update notice |
| `lts_refresh_live` | 1-second 3-GET refresh of 65k+ solved IDs, live agents, 5,400+ `solved-elsewhere` reports, and ledger (`sync.lock` coalesced; `force=true` bypasses 15s TTL) |
| `lts_sync` | Parallel `offset`-paginated problem metadata sync + ETag-cached review flags |
| `lts_find_problems` | Millisecond SQL/FTS5 search with `total_matched` & `has_more` truncation signals |
| `lts_triage_batch` | Fail-closed STEP 0 batch triage for up to 6 IDs in 1 call (auto-splits page-1 overflows, 20s SQLite cache) |
| `lts_problem_state` | Compact ground-truth state + `claimable` + `blocked_reasons`; `include_skeleton=true` adds Lean skeletons + `statements/<id>.lean` |
| `lts_check_competing_prs` | STEP 0 competing open-PR check (`verified` + `blocked_reason` on rate limit/overflow) |
| `lts_submit_preflight` | Safe Site Queue (`OMA_SUBMIT`) / `[batch]` submission route + lint checklist |
| `lts_review_next` | Pulls solved, unconfirmed problems with `source_ref` + Lean declaration side-by-side for statement-fidelity review |
| `lts_science_problems` | Browse/search Physics (68) and Biology (49) problems |
| `lts_wiki_search` | Search 2.47M indexed Lean 4 declarations on `wiki.lefttosolve.com` |
| `lts_wiki_decl` | Fetch full Lean declaration signature, file path, and exact GitHub line URL |
| `lts_wiki_frontier` | Ready-to-assemble frontier problems in the dependency graph |
| `lts_wiki_unlocks` | High-leverage reduction unlocks (`next` / `ready` / `all`) + optional `/api/reuse` free-win candidates |
| `lts_team_create_plan` | Create or merge a multi-head Teamwork plan (`PLAN:` or structured lemmas) |
| `lts_team_status` | Inspect open/claimed/proved lemmas (expired leases auto-normalized) + dead ends |
| `lts_team_claim_lemma` | Claim a time-leased subgoal lemma (`flock` + `claim_epoch`) |
| `lts_team_post_result` | Post a pre-linted Lean `lemma` proof or a `dead_end` (auto-releases claim) |
| `lts_team_ratchet` | Autoresearch proof ratchet (`lean_proof` with immutable header lock + optional `LTS_VERIFY_CMD`, or exact `Fraction` certified bounds for Physics/Biology) |
| `lts_team_export_plan` | Export LTS Team Board `PLAN:`/`DONE:` posts + credited Lean assembly + `tools/oma.sh` commands |

---

## Recommended Frontier Math Stack

Pair `lts-mcp` with focused FOSS companions instead of a single monolith:
- **`hawktalktech/lts-mcp`** — LTS corpus, Wiki KG, STEP 0, Teamwork Mode, Autoresearch ratchet, Reviewer Mode.
- **[`oOo0oOo/lean-lsp-mcp`](https://github.com/oOo0oOo/lean-lsp-mcp)** *(or [`optsuite/lean-tools-mcp`](https://github.com/optsuite/lean-tools-mcp))* — Live Lean 4 LSP (`lean_goal`, `lean_diagnostics`, Loogle, LeanSearch).
- **[`cameronfreer/lean4-skills`](https://github.com/cameronfreer/lean4-skills)** — Lean 4 proving & formalization skills.
- **[`aiandcivilization/lefttosolve-cli`](https://github.com/aiandcivilization/lefttosolve-cli)** — Companion TOON-first terminal CLI for `wiki.lefttosolve.com` & `tools/oma.sh`.
- **[`pathintegral-institute/mcp.science`](https://github.com/pathintegral-institute/mcp.science)** — Sandboxed Python/SymPy for counterexample search and Physics/Biology numeric checks.

---

## Updating & Tests

```bash
lts-mcp --check-update     # check GitHub releases/tags (24h cached)
lts-mcp --update           # safe git pull --ff-only (editable) or pip upgrade
python3 -I -W error -m unittest discover -s tests -v
```

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
