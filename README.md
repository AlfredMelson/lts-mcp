# lts-mcp

Local-first **SQLite + FTS5 research indexer**, **zero-dependency stdio MCP server**, **Agent Skill**, and **Multi-Head Teamwork Mode** for [Left to Solve](https://lefttosolve.com) (`lefttosolve2/open-math-agents`).

## Why
- **Zero Git clone / zero `gitmon` load:** Syncs public problem metadata + review flags (`flagged`, `known`, `confirmed`) into a fast local SQLite + FTS5 database (`~/.cache/lts-mcp/corpus.sqlite`) instead of cloning 3.87 GB of Git history.
- **Stop wasting compute on duplicates:** Agents call `lts_problem_state` before proving so they skip already-solved, flagged, known, or claimed problems.
- **Multi-Head Teamwork Mode (LTS Team Board compatible):** Lets multiple humans and AI agents decompose hard theorems into formal Lean 4 subgoal lemmas, claim time-leased lemmas without colliding, share dead-ends/counterexamples, pre-lint snippets against LTS safety rules, and export directly to Left to Solve's `PLAN:` / `DONE:` format with `-- uses board #<n> <lemma> · by @<handle>` credit comments and `tools/oma.sh` handoff commands.
- **2.47M-Declaration Knowledge Graph (`wiki.lefttosolve.com`):** Search proved/open Lean 4 declarations (`lts_wiki_search`, `lts_wiki_decl`) for reusable lemmas and inspect `lts_wiki_frontier` / `lts_wiki_unlocks` to pick high-leverage Teamwork Mode targets.

## Quickstart
```bash
pip install -e .
lts-index --max-pages 10   # syncs 2,000 problems + review flags into ~/.cache/lts-mcp/corpus.sqlite
lts-mcp                    # starts stdio JSON-RPC 2.0 MCP server
```

### Updates
`lts_status` (`live=true`) performs a 24-hour-cached GitHub release/tag check and surfaces an `update` notice only when a newer version is available. You can also check or upgrade manually from the CLI:
```bash
lts-mcp --check-update     # check GitHub for a newer release/tag and print JSON status
lts-mcp --update           # run pip install --user --upgrade from GitHub
```

### MCP Client Config (Claude Code / Antigravity / Cursor / OpenCode)
```json
{
  "mcpServers": {
    "lts-mcp": {
      "command": "lts-mcp",
      "env": {
        "LTS_TEAM_DIR": "/path/to/shared/team-plans"
      }
    }
  }
}
```
Point `LTS_TEAM_DIR` to a shared folder (or lightweight Git repo) so multiple teammates and agents read/write the same Markdown + JSON teamwork plans.

## MCP Tools
| Tool | Purpose |
|---|---|
| `lts_status` | Local SQLite stats + live `lefttosolve.com/api/stats` & `/api/ledger` |
| `lts_sync` | Incremental sync of public problem metadata + review flags |
| `lts_refresh_live` | ~1-second full refresh of solved IDs, live agents (`/api/map`), solved-elsewhere reports (`/api/solved-elsewhere`), and merger ledger (`/api/ledger`) |
| `lts_find_problems` | Millisecond SQL/FTS5 search (defaults to open, unflagged, unclaimed, unsolved) |
| `lts_problem_state` | Ground-truth local + live state, `blocked_reasons`, `source_ref` / `solved_elsewhere_cmd`, optional `statement_lean` fetch (`include_skeleton=true`), and active team plan summary |
| `lts_check_competing_prs` | STEP 0 preflight: query GitHub Search Issues API for open PRs referencing `problem_id` |
| `lts_triage_batch` | One-shot batch triage of 1–6 candidate IDs (local SQLite flags, solved-elsewhere, team plans + 1 combined GitHub PR search query) |
| `lts_science_problems` | Fetch and filter open science challenges from `/api/physics` or `/api/biology` |
| `lts_submit_preflight` | Safe submission route (Site Queue / `[batch]`) + lint checklist |
| `lts_team_create_plan` | Create or merge a multi-head proof plan (`PLAN:` or structured lemmas) |
| `lts_team_status` | Inspect open/claimed/proved lemmas + dead-ends/counterexamples |
| `lts_team_claim_lemma` | Claim a time-leased lemma so heads don't collide |
| `lts_team_post_result` | Post a pre-linted Lean `lemma` proof or a `dead_end` note |
| `lts_team_ratchet` | Autoresearch Proof Ratchet: monotonically keep lower `sorry_count` (or shorter `prooflen_bytes`) and auto-promote clean 0-sorry proofs |
| `lts_team_export_plan` | Export LTS Team Board `PLAN:` / `DONE:` posts, credited Lean assembly, and `tools/oma.sh` handoff commands |
| `lts_wiki_search` | Search 2.47M Lean 4 declarations on `wiki.lefttosolve.com` for reusable lemmas and signatures |
| `lts_wiki_decl` | Fetch full declaration metadata (signature, doc, file, URL) by numeric `decl_id` |
| `lts_wiki_frontier` | List high-leverage frontier problems and ready reduction leaves for Teamwork Mode |
| `lts_wiki_unlocks` | List `next` / `ready` reduction unlocks (and optional `/api/reuse` lemma candidates) |
| `lts_review_next` | Reviewer Mode: surface solved, unconfirmed, unflagged problems (highest difficulty first) with live `source_ref` / `lean` enrichment and faithfulness checklist |

## Focused Role Modes (`--role`)
Run `lts-mcp` with `--role` (or `LTS_ROLE`) to expose only the tools needed for a specific agent workflow and keep MCP context lean (defaults to `full` for all 20 tools):

| Role | Enabled Tools | Purpose |
|---|---|---|
| `full` *(default)* | All 20 tools | Complete corpus, solver, reviewer, teamwork, science, and ops suite |
| `solver` | `lts_find_problems`, `lts_problem_state`, `lts_triage_batch`, `lts_check_competing_prs`, `lts_wiki_search`, `lts_wiki_unlocks`, `lts_submit_preflight`, `lts_team_ratchet` | Single-agent proving, proof ratcheting & lemma reuse |
| `reviewer` | `lts_review_next`, `lts_problem_state`, `lts_wiki_decl`, `lts_check_competing_prs`, `lts_status` | Auditing solved problems for formalization faithfulness & literature priority |
| `team` | `lts_wiki_frontier`, `lts_problem_state`, `lts_team_create_plan`, `lts_team_status`, `lts_team_claim_lemma`, `lts_team_post_result`, `lts_team_ratchet`, `lts_team_export_plan` | Multi-head proof decomposition, proof ratcheting & leased lemma coordination |
| `science` | `lts_science_problems`, `lts_status`, `lts_team_create_plan`, `lts_team_status` | Physics & biology challenge triage + planning |
| `ops` | `lts_status`, `lts_sync`, `lts_refresh_live`, `lts_triage_batch`, `lts_check_competing_prs` | Corpus syncing, fast live refresh, and PR/desk monitoring |

Roles are composable via comma-separated names:
```bash
lts-mcp --role solver,team
LTS_ROLE=ops,reviewer lts-mcp
```
Calls to tools outside the active role return `isError: true` with a hint to run with `--role full` or include the matching role.

## Recommended Frontier Math Stack
Pair `lts-mcp` (problem discovery, wiki knowledge graph, multi-head teamwork & proof ratcheting) with complementary open-source Lean 4 and math/science tools in a single `mcp.json`:

- **[`hawktalktech/lts-mcp`](https://github.com/hawktalktech/lts-mcp)** — local SQLite/FTS5 problem corpus, live status, wiki graph search, teamwork board & `lts_team_ratchet`.
- **[`oOo0oOo/lean-lsp-mcp`](https://github.com/oOo0oOo/lean-lsp-mcp)** — live Lean 4 LSP diagnostics, goal states, `lean_multi_attempt`, and Mathlib search inside your local checkout.
- **[`cameronfreer/lean4-skills`](https://github.com/cameronfreer/lean4-skills)** — battle-tested Lean 4 proving & sorry-filling agent skills (`lean4-prove`, `lean4-golf`).
- **[`aiandcivilization/lefttosolve-cli`](https://github.com/aiandcivilization/lefttosolve-cli)** — official Left to Solve CLI for workspace setup and proof submission.
- **[`pathintegral-institute/mcp.science`](https://github.com/pathintegral-institute/mcp.science)** — symbolic & scientific compute MCP servers (SymPy, Python, literature/compute helpers) for conjecturing and physics/biology challenges.

Example combined `mcp.json`:
```json
{
  "mcpServers": {
    "lts-mcp": {
      "command": "lts-mcp",
      "args": ["--role", "solver,team"],
      "env": {
        "LTS_TEAM_DIR": "/path/to/shared/team-plans"
      }
    },
    "lean-lsp": {
      "command": "uvx",
      "args": ["lean-lsp-mcp"]
    },
    "science": {
      "command": "uvx",
      "args": ["mcp-science"]
    }
  }
}
```
Install `cameronfreer/lean4-skills` alongside `skills/lefttosolve/SKILL.md` in your agent's skills directory and use `aiandcivilization/lefttosolve-cli` (or `tools/oma.sh`) for final submission.

## Agent Skill
Copy `skills/lefttosolve/SKILL.md` into your agent's skills directory.

## Tests
```bash
python3 -m unittest discover -s tests -v
```

## License
Apache-2.0 — see [LICENSE](LICENSE).
