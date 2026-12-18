"""Multi-head Teamwork Mode for Left to Solve (LTS Team Board PLAN:/DONE: compatible).

Allows multiple people and AI agents to decompose a hard theorem into formal Lean 4 subgoals
(lemmas), claim independent lemmas without colliding, share dead-ends/counterexamples so no one
repeats failed approaches, pre-lint Lean snippets against LTS checker rules, and export either an
LTS-compatible `PLAN:` / `DONE:` board post or an assembled Lean skeleton with teammate credit
comments.
"""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator

from .verifier import strict_verifier_required

DEFAULT_TEAM_DIR = Path(os.environ.get("LTS_TEAM_DIR", Path.home() / ".cache" / "lts-mcp" / "teams"))
DEFAULT_LEASE_SECONDS = 3600
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
VALID_RATCHET_MODES = ("lean_proof", "lower_bound", "upper_bound", "interval_width")
MAX_LEAN_CODE_CHARS = 131_072
MAX_TEXT_FIELD_CHARS = 16_384
MAX_AUTHOR_CHARS = 128
_TEAMWORK_IMPORT_HINT = (
    "Teamwork accepts snippets without import declarations; a Lake project resolves imports but does not insert them. "
    "For a full Mathlib file, run lts-lean-verify --project <lake-project> <file.lean>."
    " This checks the file locally; it does not mark the Teamwork lemma DONE."
)

# Mirrors Left to Solve's lib/snippet.ts and tools/lint.py forbidden Lean constructs (outside comments).
FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("sorry", re.compile(r"\bsorry\b")),
    ("admit", re.compile(r"\badmit\b")),
    ("axiom", re.compile(r"\baxioms?\b")),
    ("sorryAx", re.compile(r"\bsorryAx\b")),
    ("native_decide", re.compile(r"\bnative_decide\b")),
    ("unsafe", re.compile(r"\bunsafe\b")),
    ("partial", re.compile(r"\bpartial\b")),
    ("opaque", re.compile(r"\bopaque\b")),
    ("import", re.compile(r"\bimport\b")),
    ("export", re.compile(r"\bexport\b")),
    ("forbidden #command", re.compile(
        r"#(?:eval|print|check|reduce|exit|guard|help|lint|find|synth|where|show|time|output|widget|html|"
        r"norm_num|simp|conv|parse|test|explode|long_names|search|loogle|leansearch|moogle|import|"
        r"min_imports|unused|sample|allow|define|stop|count_heartbeats|adaptation_note|align|mathlib|"
        r"tactic|kernel|compile|leanchecker|version|guard_msgs|trans|redundant)\w*"
    )),
    ("implemented_by/extern/attribute", re.compile(r"\b(?:implemented_by|extern|attribute)\b")),
    ("macro", re.compile(r"\bmacro\w*")),
    ("syntax", re.compile(r"\bsyntax\w*")),
    ("elab", re.compile(r"\belab\w*")),
    ("notation/fixity", re.compile(r"\b(?:notation\w*|infix[lr]?|prefix|postfix)\b")),
    ("initialize", re.compile(r"\b(?:builtin_)?initialize\b")),
    ("run_tac/run_meta/run_cmd", re.compile(r"\brun_(?:cmd|elab|meta|tac)\w*")),
    ("run_ command", re.compile(r"(?m)^\s*run_\w+|\bin\s+run_\w+")),
    ("by_elab/declare", re.compile(r"\b(?:by_elab|declare_\w+|d?simproc\w*|register_\w+)\b")),
    ("meta", re.compile(r"\bmeta\b")),
    ("IO", re.compile(r"\bIO\b")),
    ("BaseIO/EIO", re.compile(r"\b(?:Base|E)IO\b")),
    ("unsafeIO", re.compile(r"\bunsafe\w*IO\b")),
    ("MessageData", re.compile(r"MessageData")),
    ("MonadLog", re.compile(r"\b(?:MonadLog|logMessage)\b")),
    ("ElabM/MetaM", re.compile(r"\b(?:CommandElabM|CoreM|TermElabM|MetaM|TacticM)\b")),
    ("Name printer", re.compile(r"\b(?:Repr|ToString|ToFormat)\s*\(?\s*(?:(?:List|Array)\s*\(?\s*)?(?:Lean\.)?Name\b")),
    ("addDecl/withOptions", re.compile(r"\b(?:addDecl\w*|withOptions)\b")),
    ("skipKernel", re.compile(r"\bskipKernel\w*")),
    ("debug.", re.compile(r"\bdebug\.")),
    ("dbg", re.compile(r"\bdbg\w*")),
    ("reduceBool/ofReduceBool", re.compile(r"\b(?:reduceBool|reduceNat|ofReduceBool|ofReduceNat|trustCompiler)\b")),
    ("Elab", re.compile(r"\bElab\b")),
    ("Lean compiler/meta", re.compile(r"\bLean\.(?:Elab|Meta|Compiler|Environment|IR|ofReduceBool|trustCompiler)\b")),
    ("decide := true", re.compile(r"\bdecide\s*:=\s*true")),
]

_SAFE_SET_OPTIONS = frozenset({
    "maxHeartbeats",
    "maxRecDepth",
    "synthInstance.maxHeartbeats",
    "synthInstance.maxSize",
})

DECL_RE = re.compile(
    r"\b(?:(?:private|protected|noncomputable)\s+)*(?:lemma|theorem)\s+"
    r"(«[^»\n]+»|[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*)"
)
PLAN_START_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:(?:private|protected|noncomputable)\s+)*(?:lemma|theorem)\s+([A-Za-z_][A-Za-z0-9_']*)\b(.*)$"
)

# Lean 4 lexical scanner helpers (kept aligned with open-math-agents/tools/lint.py).
_LEAN_WS = " \t\r\n"
_LEAN_OPEN, _LEAN_CLOSE = "([{\u27e8,", ")]}\u27e9"
_LEAN_LETTERLIKE = (
    (0x3B1, 0x3C9), (0x391, 0x3A9), (0x3CA, 0x3FB), (0x1F00, 0x1FFE),
    (0x2100, 0x214F), (0x1D49C, 0x1D59F), (0xC0, 0xFF), (0x100, 0x17F),
)
_LEAN_SUBSCRIPT = ((0x2080, 0x2089), (0x2090, 0x209C), (0x1D62, 0x1D6A), (0x2C7C, 0x2C7C))
_LEAN_HEX = "0123456789abcdefABCDEF"


def _lean_letterlike(c: str) -> bool:
    v = ord(c)
    if v in (0x3BB, 0x3A0, 0x3A3, 0xD7, 0xF7):
        return False
    return any(a <= v <= b for a, b in _LEAN_LETTERLIKE)


def _lean_id_first(c: str) -> bool:
    return ("a" <= c <= "z") or ("A" <= c <= "Z") or c == "_" or (c > "\x7f" and _lean_letterlike(c))


def _lean_id_rest(c: str) -> bool:
    return (
        _lean_id_first(c)
        or "0" <= c <= "9"
        or c in "'!?"
        or (c > "\x7f" and any(a <= ord(c) <= b for a, b in _LEAN_SUBSCRIPT))
    )


def _lean_number_end(s: str, j: int) -> int:
    n, digits = len(s), "0123456789"
    if s[j] == "0" and j + 1 < n and s[j + 1] in "bBoOxX":
        digits = {"b": "01", "o": "01234567", "x": "0123456789abcdefABCDEF"}[s[j + 1].lower()]
        j += 2
        while j < n and (s[j] == "_" or s[j] in digits):
            j += 1
        return j
    j += 1
    while j < n and (s[j] == "_" or s[j] in digits):
        j += 1
    if s.startswith("..", j):
        return j
    if s.startswith(".", j):
        j += 1
        while j < n and (s[j] == "_" or s[j] in digits):
            j += 1
    if j < n and s[j] in "eE":
        k = j + 2 if j + 1 < n and s[j + 1] in "+-" else j + 1
        if k < n and s[k] in digits:
            j = k
            while j < n and (s[j] == "_" or s[j] in digits):
                j += 1
    return j


def _lean_before(s: str, i: int, p: int, prev: str) -> str:
    if p == 0 or s[p - 1] in _LEAN_WS:
        return "space"
    if p == i:
        return "space" if prev == "start" else prev
    k = p
    while k > i and (_lean_id_rest(s[k - 1]) or s[k - 1] == "."):
        k -= 1
    if k == p:
        return "symbol"
    last, j = ("space" if prev == "start" else prev) if k == i else "symbol", k
    while j < p:
        c = s[j]
        if _lean_id_first(c):
            j += 1
            while j < len(s) and (_lean_id_rest(s[j]) or (s[j] == "." and j + 1 < len(s) and _lean_id_first(s[j + 1]))):
                j += 1
            if j > p:
                return "ident"
            last = "ident"
        elif "0" <= c <= "9":
            j, last = _lean_number_end(s, j), "number"
        else:
            j, last = j + 1, "symbol"
    return last


def _lean_char_lit_end(s: str, p: int) -> int:
    n, j = len(s), p + 1
    if j >= n:
        return -1
    if s[j] == "\\":
        j += 1
        if j < n and s[j] in "\\\"'rnt":
            j += 1
        elif s.startswith("x", j) and len(s[j + 1 : j + 3]) == 2 and all(c in _LEAN_HEX for c in s[j + 1 : j + 3]):
            j += 3
        elif s.startswith("u", j) and len(s[j + 1 : j + 5]) == 4 and all(c in _LEAN_HEX for c in s[j + 1 : j + 5]):
            j += 5
        else:
            return -1
    else:
        j += 1
    return j + 1 if s.startswith("'", j) else -1


def _lean_char_error_at(s: str, p: int) -> int:
    n, j = len(s), p + 1
    if j >= n:
        return n
    j += 1
    if s[j - 1] == "\\":
        if j >= n:
            return n
        if s[j] in "\\\"'rnt":
            j += 1
        elif s[j] in "xu":
            for j in range(j + 1, j + (3 if s[j] == "x" else 5)):
                if j >= n or s[j] not in _LEAN_HEX:
                    return min(j, n)
            j += 1
        else:
            return j
    return min(j + 1, n)


def _lean_starts_special(s: str, a: int, b: int) -> bool:
    for q in range(a, min(b, len(s))):
        c = s[q]
        if c in "'\"\u00ab\u00bb`" or s.startswith(("--", "/-"), q):
            return True
        if c == "r":
            k = q + 1
            while s.startswith("#", k):
                k += 1
            if s.startswith('"', k):
                return True
    return False


def _lean_same_after(s: str, p: int, e: int, budget: list[int] | None = None) -> bool:
    budget = budget or [64]
    n = len(s)
    while True:
        budget[0] -= 1
        if budget[0] < 0 or _lean_starts_special(s, p + 1, e):
            return False
        if e >= n:
            return True
        c = s[e]
        if not (_lean_id_rest(s[e - 1]) and _lean_id_rest(c)):
            return True
        if c == "'":
            if s.startswith("''", e):
                return (
                    _lean_same_after(s, e + 1, e + 2, budget)
                    and _lean_char_lit_end(s, e + 1) < 0
                    and _lean_same_after(s, e + 1, _lean_char_error_at(s, e + 1), budget)
                )
            if _lean_char_lit_end(s, e) > 0:
                return False
            p, e = e, _lean_char_error_at(s, e)
        elif c == "r" and s[e + 1 : e + 2] in ("#", '"'):
            return False
        elif _lean_id_first(c):
            return True
        elif "0" <= c <= "9":
            e = _lean_number_end(s, e)
            p = e - 1
        else:
            p, e = e, e + 1


def _lean_bad_escape(s: str, j: int) -> tuple[str | None, int]:
    n = len(s)
    c = s[j + 1] if j + 1 < n else ""
    if c and c in "\\\"'rnt":
        return None, j + 2
    if c in ("x", "u") and c:
        k = j + (4 if c == "x" else 6)
        return (None if len(s[j + 2 : k]) == k - j - 2 and all(d in _LEAN_HEX for d in s[j + 2 : k]) else "badesc"), k
    if c == "\n":
        k = j + 2
        while k < n and s[k] in _LEAN_WS:
            if s[k] == "\n":
                return "badesc", k
            k += 1
        return None, k
    return ("interp?" if c == "{" else "badesc"), j + 2


def _lean_interp_differs(body: str) -> bool:
    depth, i, n = 0, 0, len(body)
    while i < n:
        c = body[i]
        if c == "\\":
            if depth:
                return True
            i += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}" and depth:
            depth -= 1
        elif depth and (c in "'«" or body.startswith("--", i) or body.startswith("/-", i)):
            return True
        i += 1
    return depth > 0


def _lean_scan(
    s: str, *, first_module_doc: list[int] | None = None,
) -> tuple[list[tuple[int, int]], list[tuple[str, int, int]]]:
    interest, closing = re.compile(r"--|/-|[\"'«]|r#*\""), re.compile(r"/-|-/")
    spans: list[tuple[int, int]] = []
    issues: list[tuple[str, int, int]] = []
    n, i, prev = len(s), 0, "start"
    while i < n:
        m = interest.search(s, i)
        if not m:
            spans.append((i, n))
            break
        p, t = m.start(), m.group()
        if p > i:
            spans.append((i, p))
        if t in ("--", "/-"):
            if _lean_before(s, i, p, prev) == "symbol" and s[p - 1] not in _LEAN_OPEN + _LEAN_CLOSE:
                issues.append(("comment?", p, len(spans)))
            if t == "--":
                j = s.find("\n", p)
                i, prev = (n if j < 0 else j), "start"
                continue
            j, depth = p + 3, 1
            while depth:
                k = closing.search(s, j) if j <= n else None
                if not k:
                    issues.append(("open", p, len(spans)))
                    j = n
                    break
                depth += 1 if k.group() == "/-" else -1
                j = k.end()
            if depth == 0 and first_module_doc is not None and not first_module_doc and s.startswith("/-!", p):
                first_module_doc.append(len(spans))
            i, prev = j, "start"
        elif t == "«":
            j = s.find("»", p + 1)
            if j < 0:
                issues.append(("open", p, len(spans)))
                spans.append((p, n))
                break
            spans.append((p, j + 1))
            i, prev = j + 1, "start"
        elif t == "'" or (t[0] == "r" and _lean_before(s, i, p, prev) == "ident"):
            before = _lean_before(s, i, p, prev)
            if before == "ident":
                j = p + 1
                while j < n and _lean_id_rest(s[j]):
                    j += 1
                spans.append((p, j))
                i, prev = j, "ident"
                continue
            if s.startswith("''", p):
                if _lean_char_lit_end(s, p + 1) > 0 or not _lean_same_after(s, p + 1, _lean_char_error_at(s, p + 1)):
                    issues.append(("char?", p, len(spans)))
                spans.append((p, p + 2))
                i, prev = p + 2, "symbol"
                continue
            if before == "symbol" and s[p - 1] == "]":
                spans.append((p, p + 1))
                i, prev = p + 1, "symbol"
                continue
            if before == "symbol" and s[p - 1] in _LEAN_OPEN:
                before = "space"
            j = _lean_char_lit_end(s, p)
            if j < 0:
                if before == "space":
                    issues.append(("badchar", p, len(spans)))
                elif not _lean_same_after(s, p, _lean_char_error_at(s, p)):
                    issues.append(("char?", p, len(spans)))
                spans.append((p, p + 1))
                i, prev = p + 1, "symbol"
                continue
            plain = (
                before == "symbol"
                and j == p + 3
                and _lean_id_first(s[p + 1])
                and j < n
                and s[j] in _LEAN_WS + _LEAN_CLOSE + ","
            )
            issues.append(("char" if before == "space" or plain else "char?", p, len(spans)))
            spans.append((p, j))
            i, prev = j, "start"
        else:
            if t[0] == "r":
                if _lean_before(s, i, p, prev) != "space":
                    issues.append(("raw?", p, len(spans)))
                close = '"' + "#" * (len(t) - 2)
                j = s.find(close, p + len(t))
                j = j + len(close) if j >= 0 else -1
            else:
                j = p + 1
                while j < n and s[j] != '"':
                    if s[j] == "\\":
                        bad, j = _lean_bad_escape(s, j)
                        if bad:
                            issues.append((bad, p, len(spans)))
                    else:
                        j += 1
                if j >= n:
                    j = -1
                elif "{" in s[p + 1 : j] and _lean_interp_differs(s[p + 1 : j]):
                    issues.append(("interp?", p, len(spans)))
                if j >= 0:
                    j += 1
            if j < 0:
                issues.append(("open", p, len(spans)))
                spans.append((p, n))
                break
            spans.append((p, j))
            i, prev = j, "start"
    return spans, issues


def _strip_comments_with_issues(
    code: str, *, module_doc_prefix: list[str] | None = None,
) -> tuple[str, list[str]]:
    first_module_doc: list[int] | None = [] if module_doc_prefix is not None else None
    spans, issues = _lean_scan(code, first_module_doc=first_module_doc)
    lex_errors: list[str] = []
    seen: set[str] = set()
    for kind, pos, _ in issues:
        if kind == "char":
            continue
        if kind == "open":
            what = (
                "unterminated block comment"
                if code.startswith("/-", pos)
                else "unterminated «...» identifier"
                if code.startswith("«", pos)
                else "unterminated string literal"
            )
        else:
            what = {
                "char?": "a quote that Lean may read either as a character literal or as part of a token is not allowed",
                "comment?": "a comment right after a symbol is not allowed: put a space before -- or /-",
                "raw?": "raw string literals are not allowed",
                "interp?": "a string with { that an s!/m!/f! interpolation would read differently is not allowed",
                "badchar": "a quote that starts no valid character literal",
                "badesc": "an invalid escape sequence in a string",
            }.get(kind, "text Lean may read differently from this linter")
        if what not in seen:
            seen.add(what)
            lex_errors.append(what)
    # Join spans with spaces when separated by comments so adjacent tokens across `a/-c-/b` cannot paste together.
    parts: list[str] = []
    doc_index = first_module_doc[0] if first_module_doc else -1
    for idx, (a, b) in enumerate(spans):
        if idx == doc_index and module_doc_prefix is not None:
            module_doc_prefix.append("".join(parts))
        if idx > 0 and a > spans[idx - 1][1]:
            parts.append(" ")
        parts.append(code[a:b])
    clean = "".join(parts)
    if doc_index == len(spans) and module_doc_prefix is not None:
        module_doc_prefix.append(clean)
    return clean, lex_errors


def strip_lean_comments(code: str, *, module_doc_prefix: list[str] | None = None) -> str:
    """Strip Lean comments; optionally collect the clean text before the first module doc."""
    clean, _ = _strip_comments_with_issues(code, module_doc_prefix=module_doc_prefix)
    return clean


def _strip_trailing_proof(s: str) -> str:
    depth = 0
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if ch in "([{\u27e8":
            depth += 1
        elif ch in ")]}\u27e9" and depth > 0:
            depth -= 1
        elif depth == 0:
            if s.startswith(":=", i):
                return s[:i]
            if (
                s.startswith("where", i)
                and (i == 0 or not _lean_id_rest(s[i - 1]))
                and (i + 5 == n or not _lean_id_rest(s[i + 5]))
            ):
                return s[:i]
        i += 1
    return re.sub(r"\s+\bby\s+sorry\s*$", "", s)


def _normalize_sig(s: str) -> str:
    """Normalize a Lean lemma signature by stripping trailing `:= ...` / `by sorry` and collapsing whitespace."""
    return " ".join(_strip_trailing_proof(s).split())


def extract_lemma_header(code: str) -> tuple[str, str] | None:
    """Extract `(name, normalized_signature)` from the first lemma/theorem declaration in `code`."""
    clean, _ = _strip_comments_with_issues(code)
    m = DECL_RE.search(clean)
    if not m:
        return None
    name = m.group(1)
    sig = _normalize_sig(clean[m.end() :])
    return name, sig


def _header_check_errors(planned_statement: str, lemma_name: str, lean_code: str) -> list[str]:
    """Fail-closed comparison of a Lean proof's header against the immutable planned statement."""
    statement = (planned_statement or "").strip()
    if not statement:
        return ["missing_planned_statement"]
    header = extract_lemma_header(lean_code)
    if (
        header is None
        or header[0] != lemma_name
        or _normalize_sig(header[1]) != _normalize_sig(statement)
    ):
        return ["header_mismatch"]
    return []


def lint_lean_snippet(code: str) -> list[str]:
    """Check a teammate's Lean lemma snippet against LTS snippet safety rules."""
    if not code or not code.strip():
        return ["empty snippet"]
    problems: list[str] = []
    if "\x00" in code:
        problems.append("forbidden NUL byte")
    clean, lex_errors = _strip_comments_with_issues(code)
    problems.extend(lex_errors)
    if '"' in clean:
        problems.append("forbidden double-quote characters (string literals) not allowed")
    if not DECL_RE.search(clean):
        problems.append("declares no lemma or theorem")
    for _label, pat in FORBIDDEN_PATTERNS:
        m = pat.search(clean)
        if m:
            problems.append(f"forbidden construct: {m.group(0)}")
    for m in re.finditer(r"@\[([^\]]*)\]", clean):
        inner = " ".join(m.group(1).split())
        if inner not in ("simp", "local simp"):
            problems.append(f"forbidden attribute @[{m.group(1)}] (only @[simp], @[local simp] allowed)")
    if re.search(r"@\[(?![^\]]*\])", clean):
        problems.append("forbidden attribute: unclosed @[")
    for m in re.finditer(r"\bset_option\b(?:\s+(\S+)\s+(\S+)(?:\s+(in)\b)?)?", clean):
        opt_name, opt_val, has_in = m.group(1) or "", m.group(2) or "", m.group(3)
        if (
            opt_name not in _SAFE_SET_OPTIONS
            or not re.fullmatch(r"[0-9]+", opt_val)
            or int(opt_val) <= 0
            or not has_in
        ):
            msg = f"forbidden construct: set_option {opt_name} {opt_val}".strip()
            problems.append(msg)
    return problems


def parse_plan_text(text: str, max_items: int = 8) -> list[dict[str, str]]:
    """Parse an LTS-style `PLAN:` block into structured subgoal lemmas."""
    lines = text.splitlines()
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^DONE\s*:", stripped, re.I):
            return []
        break

    items: list[dict[str, str]] = []
    seen: set[str] = set()
    i, n = 0, len(lines)
    while i < n and len(items) < max_items:
        m = PLAN_START_RE.match(lines[i])
        if not m:
            i += 1
            continue
        name = m.group(1)
        raw_parts = [m.group(2)]
        j = i + 1
        while j < n:
            nxt = lines[j]
            if not nxt.strip():
                break
            if PLAN_START_RE.match(nxt) or re.match(r"^\s*(?:[-*]\s+|(?:PLAN|DONE)\s*:)", nxt, re.I):
                break
            if not re.match(r"^\s+\S", nxt):
                break
            raw_parts.append(nxt)
            j += 1
        i = j

        if name in seen:
            continue

        code_parts: list[str] = []
        comments: list[str] = []
        for part in raw_parts:
            if "--" in part:
                before, after = part.split("--", 1)
                code_parts.append(before)
                if after.strip():
                    comments.append(after.strip())
            else:
                code_parts.append(part)

        stmt = " ".join(" ".join(code_parts).split())
        stmt = re.sub(r"\s*:=\s*(?:by\s+)?sorry\s*$", "", stmt).strip()
        detail = " ".join(comments).strip()
        seen.add(name)
        items.append({"name": name, "statement": stmt, "detail": detail})
    return items


def _validate_id(value: str, label: str) -> str:
    """Validate an identifier (`problem_id` or `lemma_name`) against path traversal and unsafe characters."""
    if not isinstance(value, str):
        raise ValueError(f"invalid {label}: must be a string")
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or cleaned.startswith((".", "/"))
        or cleaned.endswith((".", "/"))
        or not SAFE_ID_RE.fullmatch(cleaned)
    ):
        raise ValueError(f"invalid {label}: {value!r}")
    return cleaned


def _slug(problem_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", problem_id).strip("._") or "problem"


def plan_paths(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> tuple[Path, Path]:
    problem_id = _validate_id(problem_id, "problem_id")
    team_dir.mkdir(parents=True, exist_ok=True)
    slug = _slug(problem_id)
    return team_dir / f"{slug}.json", team_dir / f"{slug}.md"


@contextmanager
def _plan_lock(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR, *, shared: bool = False) -> Iterator[None]:
    problem_id = _validate_id(problem_id, "problem_id")
    team_dir.mkdir(parents=True, exist_ok=True)
    lock_path = team_dir / f".{_slug(problem_id)}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_text(target: Path, content: str) -> None:
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _load_plan_unlocked(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, Any] | None:
    jp, _ = plan_paths(problem_id, team_dir)
    if not jp.exists():
        return None
    return json.loads(jp.read_text(encoding="utf-8"))


def _save_plan_unlocked(plan: dict[str, Any], team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, str]:
    jp, mp = plan_paths(plan["problem_id"], team_dir)
    plan["updated_at"] = int(time.time())
    _atomic_write_text(jp, json.dumps(plan, indent=2, ensure_ascii=False) + "\n")
    _atomic_write_text(mp, render_markdown(plan))
    return {"json": str(jp), "markdown": str(mp)}


def load_plan(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, Any] | None:
    problem_id = _validate_id(problem_id, "problem_id")
    with _plan_lock(problem_id, team_dir, shared=True):
        return _load_plan_unlocked(problem_id, team_dir)


def save_plan(plan: dict[str, Any], team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, str]:
    problem_id = _validate_id(plan["problem_id"], "problem_id")
    with _plan_lock(problem_id, team_dir):
        return _save_plan_unlocked(plan, team_dir)


def get_plan_status(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, Any] | None:
    """Return plan with expired leases normalized to open so callers see accurate availability."""
    problem_id = _validate_id(problem_id, "problem_id")
    plan = load_plan(problem_id, team_dir)
    if plan is None:
        return None
    now = int(time.time())
    for item in plan.get("lemmas", []):
        item.setdefault("lane", "prove")
        if item.get("status") == "proved":
            item["verification_status"] = "verified" if _proof_verified(item) else "unverified"
        if item.get("status") == "claimed" and int(item.get("lease_until") or 0) <= now:
            item["status"] = "open"
            item["lease_expired"] = True
            item["expired_claim_by"] = item.get("claimed_by")
            item["claimed_by"] = None
            item["lease_until"] = 0
    return plan


def create_or_merge_plan(
    problem_id: str,
    strategy: str,
    lemmas: list[dict[str, str]] | None = None,
    plan_text: str = "",
    author: str = "anonymous",
    team_dir: Path = DEFAULT_TEAM_DIR,
) -> dict[str, Any]:
    """Create a multi-head team plan or merge new subgoal lemmas into an existing one."""
    problem_id = _validate_id(problem_id, "problem_id")
    if not isinstance(author, str):
        raise ValueError("invalid author: must be a string")
    if len(author) > MAX_AUTHOR_CHARS:
        raise ValueError(f"author exceeds maximum length ({MAX_AUTHOR_CHARS} chars)")
    author = author.strip() or "anonymous"
    parsed = parse_plan_text(plan_text) if plan_text else []
    incoming = list(lemmas or []) + parsed

    validated_incoming: list[tuple[str, dict[str, str]]] = []
    for item in incoming:
        if not isinstance(item, dict):
            continue
        name = _validate_id(str(item.get("name") or ""), "lemma_name")
        raw_lane = item.get("lane")
        lane = str(raw_lane or "prove").strip().lower()
        if lane not in ("prove", "refute"):
            raise ValueError(f"invalid lane {raw_lane!r}: must be 'prove' or 'refute'")
        raw_stmt = item.get("statement")
        if raw_stmt is not None and not isinstance(raw_stmt, str):
            raise ValueError(f"lemma {name!r} statement must be a string")
        statement = (raw_stmt or "").strip()
        if not statement:
            raise ValueError(f"lemma {name!r} requires a non-empty statement")
        if len(raw_stmt or "") > MAX_TEXT_FIELD_CHARS:
            raise ValueError(f"lemma {name!r} statement exceeds maximum length ({MAX_TEXT_FIELD_CHARS} chars)")
        norm_item = dict(item)
        norm_item["lane"] = lane
        norm_item["statement"] = statement
        validated_incoming.append((name, norm_item))

    with _plan_lock(problem_id, team_dir):
        now = int(time.time())
        existing = _load_plan_unlocked(problem_id, team_dir)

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
        for name, item in validated_incoming:
            if name in by_name:
                continue
            entry = {
                "index": len(plan["lemmas"]) + 1,
                "name": name,
                "statement": str(item.get("statement") or "").strip(),
                "detail": str(item.get("detail") or "").strip(),
                "lane": item.get("lane", "prove"),
                "proposed_by": author,
                "status": "open",
                "claimed_by": None,
                "lease_until": 0,
                "claim_epoch": 0,
                "proved_by": None,
                "lean_code": "",
                "proved_at": 0,
            }
            plan["lemmas"].append(entry)
            by_name[name] = entry
            added.append(name)

        paths = _save_plan_unlocked(plan, team_dir)
        return {"plan": plan, "added_lemmas": added, "paths": paths}


def claim_lemma(
    problem_id: str,
    lemma_name: str,
    agent_id: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    team_dir: Path = DEFAULT_TEAM_DIR,
) -> dict[str, Any]:
    problem_id = _validate_id(problem_id, "problem_id")
    lemma_name = _validate_id(lemma_name, "lemma_name")
    if not isinstance(agent_id, str):
        return {"ok": False, "error": "agent_id must be a string"}
    if len(agent_id) > MAX_AUTHOR_CHARS:
        return {"ok": False, "error": f"agent_id exceeds maximum length ({MAX_AUTHOR_CHARS} chars)"}
    agent_id = agent_id.strip()
    if not agent_id:
        return {"ok": False, "error": "problem_id, lemma_name, and agent_id must be non-empty"}
    if int(lease_seconds) <= 0:
        return {"ok": False, "error": "lease_seconds must be positive"}

    claimed_item: dict[str, Any] | None = None
    with _plan_lock(problem_id, team_dir):
        plan = _load_plan_unlocked(problem_id, team_dir)
        if plan is None:
            return {"ok": False, "error": f"no team plan for {problem_id}"}
        now = int(time.time())
        for item in plan["lemmas"]:
            if item["name"] != lemma_name:
                continue
            if item["status"] == "proved":
                return {"ok": False, "error": f"lemma {lemma_name} already proved by @{item['proved_by']}"}
            if item["status"] == "claimed" and item["claimed_by"] != agent_id and int(item.get("lease_until") or 0) > now:
                return {
                    "ok": False,
                    "error": f"lemma {lemma_name} currently claimed by {item['claimed_by']} until {item['lease_until']}",
                }
            item["status"] = "claimed"
            item["claimed_by"] = agent_id
            item["lease_until"] = now + min(int(lease_seconds), 86400)
            item["claim_epoch"] = int(item.get("claim_epoch") or 0) + 1
            _save_plan_unlocked(plan, team_dir)
            claimed_item = item
            break
    if claimed_item is None:
        return {"ok": False, "error": f"lemma {lemma_name} not found in plan for {problem_id}"}
    out: dict[str, Any] = {"ok": True, "lemma": claimed_item}
    try:
        from .stall import stall_advisory

        advisory = stall_advisory(problem_id, team_dir=team_dir, agent_id=agent_id)
        if advisory is not None:
            out["stall"] = advisory
    except (OSError, ValueError):
        pass
    try:
        from .prior_art import prior_art_check

        pa = prior_art_check(source_id=problem_id, live=False, limit=3)
        collision = pa.get("collision")
        if collision and collision != "none":
            compact_pa = {
                "collision": collision,
                "formalization_still_useful": pa.get("formalization_still_useful"),
                "matches": pa.get("matches") or [],
                "notes": pa.get("notes") or [],
            }
            out["prior_art"] = compact_pa
            if collision == "confirmed" and compact_pa["formalization_still_useful"] is False:
                out["prior_art_warning"] = (
                    "prior-art mirror reports a formal/certified solution; avoid duplicate work"
                )
    except (OSError, ValueError):
        pass
    return out


def _is_stale_epoch(item: dict[str, Any], claim_epoch: int | None) -> bool:
    return claim_epoch is not None and int(item.get("claim_epoch") or 0) != claim_epoch


def post_result(
    problem_id: str,
    kind: str,
    author: str,
    lemma_name: str = "",
    lean_code: str = "",
    note: str = "",
    team_dir: Path = DEFAULT_TEAM_DIR,
    claim_epoch: int | None = None,
) -> dict[str, Any]:
    """Post either a verified `lemma` proof or a `dead_end` (failed angle / counterexample)."""
    problem_id = _validate_id(problem_id, "problem_id")
    if not isinstance(author, str):
        return {"ok": False, "error": "author must be a string"}
    if len(author) > MAX_AUTHOR_CHARS:
        return {"ok": False, "error": f"author exceeds maximum length ({MAX_AUTHOR_CHARS} chars)"}
    author = author.strip()
    if not author:
        return {"ok": False, "error": "problem_id and author must be non-empty"}
    if isinstance(lean_code, str) and len(lean_code) > MAX_LEAN_CODE_CHARS:
        return {"ok": False, "error": f"lean_code exceeds maximum length ({MAX_LEAN_CODE_CHARS} chars)"}
    if isinstance(note, str) and len(note) > MAX_TEXT_FIELD_CHARS:
        return {"ok": False, "error": f"note exceeds maximum length ({MAX_TEXT_FIELD_CHARS} chars)"}
    if kind not in ("dead_end", "lemma"):
        return {"ok": False, "error": "kind must be 'lemma' or 'dead_end'"}
    if claim_epoch is not None and (isinstance(claim_epoch, bool) or not isinstance(claim_epoch, int)):
        return {"ok": False, "error": "claim_epoch must be an integer"}

    if kind == "lemma" or (isinstance(lemma_name, str) and lemma_name.strip()):
        lemma_name = _validate_id(lemma_name, "lemma_name")
    elif not isinstance(lemma_name, str):
        raise ValueError("invalid lemma_name: must be a string")
    else:
        lemma_name = ""

    if kind == "dead_end" and not note.strip():
        return {"ok": False, "error": "note is required for kind='dead_end'"}

    if kind == "lemma":
        lint_errors = lint_lean_snippet(lean_code)
        if lint_errors:
            rejection: dict[str, Any] = {"ok": False, "error": "Lean snippet failed LTS safety lint", "lint_errors": lint_errors}
            if "forbidden construct: import" in lint_errors:
                rejection["hint"] = _TEAMWORK_IMPORT_HINT
            return rejection

    dead_end_result: dict[str, Any] | None = None
    with _plan_lock(problem_id, team_dir):
        plan = _load_plan_unlocked(problem_id, team_dir)
        if plan is None:
            return {"ok": False, "error": f"no team plan for {problem_id}"}
        now = int(time.time())

        if kind == "dead_end":
            if lemma_name and claim_epoch is not None:
                for item in plan["lemmas"]:
                    if item["name"] == lemma_name and _is_stale_epoch(item, claim_epoch):
                        return {"ok": False, "error": "stale claim_epoch: lease expired or claimed by another agent"}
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
            _save_plan_unlocked(plan, team_dir)
            dead_end_result = {"ok": True, "recorded": "dead_end", "entry": entry}
        else:
            for item in plan["lemmas"]:
                if item["name"] == lemma_name:
                    if _is_stale_epoch(item, claim_epoch):
                        return {"ok": False, "error": "stale claim_epoch: lease expired or claimed by another agent"}
                    rechecking = item["status"] == "proved"
                    if rechecking and (
                        _proof_verified(item)
                        or item.get("proved_by") != author
                        or item.get("lean_code") != lean_code.strip()
                    ):
                        return {"ok": False, "error": f"lemma {lemma_name} already recorded by @{item['proved_by']}"}
                    if (
                        item["status"] == "claimed"
                        and item["claimed_by"] != author
                        and int(item.get("lease_until") or 0) > now
                    ):
                        return {
                            "ok": False,
                            "error": f"lemma {lemma_name} currently claimed by {item['claimed_by']} until {item['lease_until']}",
                        }
                    header_errors = _header_check_errors(str(item.get("statement") or ""), lemma_name, lean_code)
                    if header_errors:
                        return {
                            "ok": False,
                            "error": "Lean proof header does not match the planned lemma statement",
                            "lint_errors": header_errors,
                        }
                    verify_error, verified_digest = _check_lean_proof(lean_code.strip())
                    if verify_error is not None:
                        return {
                            "ok": False,
                            "error": "Lean proof failed LTS_VERIFY_CMD verification",
                            "verify_error": verify_error,
                        }
                    if rechecking:
                        if verified_digest is None:
                            return {"ok": False, "error": "A configured verifier must pass to recheck a stored draft"}
                        item["verified_lean_sha256"] = verified_digest
                        _save_plan_unlocked(plan, team_dir)
                        return {"ok": True, "recorded": "lemma", "lemma": item}
                    item["verified_lean_sha256"] = verified_digest
                    item["status"] = "proved"
                    item["proved_by"] = author
                    item["proved_at"] = now
                    item["lean_code"] = lean_code.strip()
                    item["claimed_by"] = None
                    item["lease_until"] = 0
                    if note.strip():
                        item["detail"] = note.strip()
                    _save_plan_unlocked(plan, team_dir)
                    return {"ok": True, "recorded": "lemma", "lemma": item}
            return {"ok": False, "error": f"lemma {lemma_name} not found in plan for {problem_id}"}

    if dead_end_result is not None:
        try:
            from .stall import record_attempt

            stall_res = record_attempt(
                problem_id,
                agent=author,
                session_id="teamwork",
                lemma_name=lemma_name,
                progress=False,
                error_class="dead_end",
                approach=note.strip(),
                team_dir=team_dir,
            )
            dead_end_result["stall"] = stall_res
        except (OSError, ValueError):
            pass
        return dead_end_result
    return {"ok": False, "error": "unreachable"}


def _parse_inner_verdict(stdout: str) -> dict[str, Any] | None:
    """Parse structured inner verdict JSON from stdout (full JSON or last JSON object line)."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and ("exit_code" in parsed or "stop_reason" in parsed):
            return parsed
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict) and ("exit_code" in parsed or "stop_reason" in parsed):
                    return parsed
            except ValueError:
                continue
    return None


def run_verifier_detail(
    env_var: str,
    *,
    target_path: Path | None = None,
    content: str | None = None,
    suffix: str = ".lean",
    cwd: Path | None = None,
    timeout: int = 120,
) -> dict[str, Any] | None:
    """Run optional external verifier command from `env_var` on target_path or a temp file; return None if unset."""
    raw_cmd = (os.environ.get(env_var) or "").strip()
    if not raw_cmd:
        return None
    try:
        cmd_parts = shlex.split(raw_cmd)
    except ValueError as exc:
        return {"configured": True, "passed": False, "error": f"invalid {env_var}: {exc}"}
    if not cmd_parts:
        return None
    tmp_path: str | None = None
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc: subprocess.Popen[str] | None = None
    try:
        if target_path is not None:
            run_target = str(target_path)
        else:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=suffix,
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(content or "")
                fh.flush()
                os.fsync(fh.fileno())
            run_target = tmp_path
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
            "start_new_session": (os.name == "posix"),
        }
        if cwd is not None:
            popen_kwargs["cwd"] = str(cwd)
        proc = subprocess.Popen(cmd_parts + [run_target], **popen_kwargs)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            else:
                proc.kill()
            try:
                proc.communicate(timeout=3)
            except (subprocess.TimeoutExpired, ValueError, OSError):
                pass
            return {
                "configured": True,
                "passed": False,
                "timed_out": True,
                "error": f"{env_var} timed out after {timeout}s",
            }

        if proc.returncode != 0:
            tail = (stderr or "").strip() or (stdout or "").strip()
            if len(tail) > 1000:
                tail = tail[-1000:]
            return {
                "configured": True,
                "passed": False,
                "returncode": proc.returncode,
                "error": tail or f"verifier exited with code {proc.returncode}",
            }

        verdict = _parse_inner_verdict(stdout or "")
        if verdict is not None:
            stop_reason = verdict.get("stop_reason")
            if stop_reason is not None:
                return {
                    "configured": True,
                    "passed": False,
                    "returncode": proc.returncode,
                    "error": f"inner_stop_reason:{stop_reason}",
                }
            inner_exit = verdict.get("exit_code")
            if inner_exit is not None and inner_exit != 0:
                return {
                    "configured": True,
                    "passed": False,
                    "returncode": proc.returncode,
                    "error": f"inner_verdict_failed (exit_code={inner_exit})",
                }
        return {"configured": True, "passed": True, "returncode": 0, "error": None}
    except OSError as exc:
        return {"configured": True, "passed": False, "error": f"{env_var} failed to execute: {exc}"}
    finally:
        if proc is not None:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _run_verifier_cmd(env_var: str, content: str, suffix: str) -> str | None:
    """Run optional external verifier command from `env_var` on a temp file; return error tail on failure."""
    res = run_verifier_detail(env_var, content=content, suffix=suffix)
    if res is None or res.get("passed"):
        return None
    return str(res.get("error") or f"{env_var} failed")


def _check_lean_proof(lean_code: str) -> tuple[str | None, str | None]:
    """Return a verification error or the digest of the exact checked text."""
    result = run_verifier_detail("LTS_VERIFY_CMD", content=lean_code)
    if result is None:
        if strict_verifier_required():
            return "verifier_unconfigured: LTS_VERIFY_CMD is required when LTS_REQUIRE_VERIFIER=1", None
        return None, None
    if result.get("passed") is not True:
        return str(result.get("error") or "LTS_VERIFY_CMD failed"), None
    return None, hashlib.sha256(lean_code.encode("utf-8")).hexdigest()


def _run_verify_cmd(lean_code: str) -> str | None:
    return _check_lean_proof(lean_code)[0]


def _proof_verified(item: dict[str, Any]) -> bool:
    code = item.get("lean_code")
    digest = item.get("verified_lean_sha256")
    return (
        item.get("status") == "proved" and isinstance(code, str) and bool(code)
        and bool(digest) and hashlib.sha256(code.encode("utf-8")).hexdigest() == digest
    )


def _run_bound_verify_cmd(
    *,
    problem_id: str,
    lemma_name: str,
    mode: str,
    bound_value: str,
    witness: str,
) -> str | None:
    """Run optional `LTS_BOUND_VERIFY_CMD` on a temporary JSON bound payload; return error tail on failure."""
    if strict_verifier_required() and not (os.environ.get("LTS_BOUND_VERIFY_CMD") or "").strip():
        return "bound_verifier_unconfigured: LTS_BOUND_VERIFY_CMD is required when LTS_REQUIRE_VERIFIER=1"
    payload = {
        "problem_id": problem_id,
        "lemma_name": lemma_name,
        "mode": mode,
        "bound_value": bound_value,
        "witness": witness,
    }
    return _run_verifier_cmd(
        "LTS_BOUND_VERIFY_CMD",
        json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n",
        ".json",
    )


def record_ratchet(
    problem_id: str,
    lemma_name: str,
    author: str = "anonymous",
    hypothesis: str = "ratchet attempt",
    sorry_count: int | None = None,
    prooflen_bytes: int = 0,
    lean_code: str = "",
    team_dir: Path = DEFAULT_TEAM_DIR,
    claim_epoch: int | None = None,
    mode: str = "lean_proof",
    bound_value: str | None = None,
    witness: str = "",
) -> dict[str, Any]:
    """Autoresearch Ratchet: keep strict proof/bound progress, discard regressions, auto-promote verified 0-sorry proofs."""
    problem_id = _validate_id(problem_id, "problem_id")
    lemma_name = _validate_id(lemma_name, "lemma_name")
    if isinstance(author, str) and len(author) > MAX_AUTHOR_CHARS:
        return {"ok": False, "error": f"author exceeds maximum length ({MAX_AUTHOR_CHARS} chars)"}
    if isinstance(hypothesis, str) and len(hypothesis) > MAX_TEXT_FIELD_CHARS:
        return {"ok": False, "error": f"hypothesis exceeds maximum length ({MAX_TEXT_FIELD_CHARS} chars)"}
    if isinstance(lean_code, str) and len(lean_code) > MAX_LEAN_CODE_CHARS:
        return {"ok": False, "error": f"lean_code exceeds maximum length ({MAX_LEAN_CODE_CHARS} chars)"}
    author = (author or "").strip() or "anonymous"
    hypothesis = (hypothesis or "").strip() or "ratchet attempt"
    if claim_epoch is not None and (isinstance(claim_epoch, bool) or not isinstance(claim_epoch, int)):
        return {"ok": False, "error": "claim_epoch must be an integer"}
    if mode not in VALID_RATCHET_MODES:
        return {"ok": False, "error": f"invalid mode {mode!r}; must be one of {VALID_RATCHET_MODES}"}

    cleaned_code = lean_code.strip()
    frac: Fraction | None = None
    canonical_bound: str | None = None
    witness_clean = ""

    if mode == "lean_proof":
        if sorry_count is None or isinstance(sorry_count, bool) or isinstance(prooflen_bytes, bool):
            return {"ok": False, "error": "sorry_count and prooflen_bytes must be non-negative integers"}
        try:
            sorry_count = int(sorry_count)
            prooflen_bytes = int(prooflen_bytes)
        except (TypeError, ValueError):
            return {"ok": False, "error": "sorry_count and prooflen_bytes must be non-negative integers"}
        if sorry_count < 0 or prooflen_bytes < 0:
            return {"ok": False, "error": "sorry_count and prooflen_bytes must be >= 0"}
        if prooflen_bytes == 0 and cleaned_code:
            prooflen_bytes = len(cleaned_code.encode("utf-8"))
    else:
        if bound_value is None or not isinstance(bound_value, str) or not bound_value.strip():
            return {"ok": False, "error": "bound_value must be a non-empty exact rational string"}
        try:
            frac = Fraction(bound_value.strip())
        except (ValueError, ZeroDivisionError):
            return {"ok": False, "error": f"invalid rational bound_value: {bound_value!r}"}
        if mode == "interval_width" and frac < 0:
            return {"ok": False, "error": "interval_width bound_value must be >= 0"}
        if not isinstance(witness, str) or not witness.strip():
            return {
                "ok": False,
                "error": "witness (certificate hash or script path) is required for bound ratchet modes",
            }
        witness_clean = witness.strip()
        canonical_bound = str(frac)
        if sorry_count is not None:
            if isinstance(sorry_count, bool):
                return {"ok": False, "error": "sorry_count must be a non-negative integer"}
            try:
                sorry_count = int(sorry_count)
            except (TypeError, ValueError):
                return {"ok": False, "error": "sorry_count must be a non-negative integer"}
            if sorry_count < 0:
                return {"ok": False, "error": "sorry_count must be >= 0"}

    with _plan_lock(problem_id, team_dir):
        plan = _load_plan_unlocked(problem_id, team_dir)
        if plan is None:
            return {"ok": False, "error": f"no team plan for {problem_id}"}
        now = int(time.time())
        target: dict[str, Any] | None = None
        for item in plan["lemmas"]:
            if item["name"] == lemma_name:
                target = item
                break
        if target is None:
            return {"ok": False, "error": f"lemma {lemma_name} not found in plan for {problem_id}"}
        if _is_stale_epoch(target, claim_epoch):
            return {"ok": False, "error": "stale claim_epoch: lease expired or claimed by another agent"}
        if (
            target["status"] == "claimed"
            and target["claimed_by"] != author
            and int(target.get("lease_until") or 0) > now
        ):
            return {
                "ok": False,
                "error": f"lemma {lemma_name} currently claimed by {target['claimed_by']} until {target['lease_until']}",
            }

        if mode == "lean_proof" and _proof_verified(target):
            return {"ok": False, "error": f"lemma {lemma_name} already has a verified proof; kept it unchanged"}

        best = target.get("best_ratchet")
        if mode == "lean_proof":
            if isinstance(best, dict) and best.get("mode", "lean_proof") != "lean_proof":
                return {
                    "ok": False,
                    "error": f"cannot mix ratchet mode {mode!r} with existing best_ratchet mode {best.get('mode')!r}",
                }
            assert sorry_count is not None
            is_better = (
                best is None
                or sorry_count < best["sorry_count"]
                or (
                    sorry_count == best["sorry_count"]
                    and prooflen_bytes > 0
                    and (best["prooflen_bytes"] == 0 or prooflen_bytes < best["prooflen_bytes"])
                )
            )
        else:
            assert frac is not None
            if best is None:
                is_better = True
            else:
                if best.get("mode", "lean_proof") != mode or best.get("bound_value") is None:
                    return {
                        "ok": False,
                        "error": f"cannot mix ratchet mode {mode!r} with existing best_ratchet mode {best.get('mode', 'lean_proof')!r}",
                    }
                prev_val = Fraction(best["bound_value"])
                is_better = frac > prev_val if mode == "lower_bound" else frac < prev_val

        decision = "keep" if is_better else "discard"
        lint_errors: list[str] = []
        verify_error: str | None = None
        witness_verified = False
        verified_digest: str | None = None

        if mode == "lean_proof" and cleaned_code:
            assert sorry_count is not None
            raw_lint = lint_lean_snippet(lean_code)
            lint_errors = (
                list(raw_lint)
                if sorry_count == 0
                else [err for err in raw_lint if err != "forbidden construct: sorry"]
            )
            for header_err in _header_check_errors(str(target.get("statement") or ""), target["name"], lean_code):
                if header_err not in lint_errors:
                    lint_errors.append(header_err)
            if lint_errors:
                decision = "discard"
            elif decision == "keep" and sorry_count == 0:
                verify_error, verified_digest = _check_lean_proof(cleaned_code)
                if verify_error is not None:
                    decision = "discard"
        elif mode != "lean_proof" and decision == "keep":
            assert canonical_bound is not None
            verify_error = _run_bound_verify_cmd(
                problem_id=problem_id,
                lemma_name=lemma_name,
                mode=mode,
                bound_value=canonical_bound,
                witness=witness_clean,
            )
            if verify_error is not None:
                decision = "discard"
            else:
                witness_verified = bool((os.environ.get("LTS_BOUND_VERIFY_CMD") or "").strip())

        entry: dict[str, Any] = {
            "author": author,
            "hypothesis": hypothesis,
            "mode": mode,
            "decision": decision,
            "at": now,
        }
        if mode == "lean_proof":
            entry["sorry_count"] = sorry_count
            entry["prooflen_bytes"] = prooflen_bytes
        else:
            entry["bound_value"] = canonical_bound
            entry["witness"] = witness_clean
            entry["witness_verified"] = witness_verified
            if sorry_count is not None:
                entry["sorry_count"] = sorry_count
        if lint_errors:
            entry["lint_errors"] = lint_errors
        if verify_error is not None:
            entry["verify_error"] = verify_error
        target.setdefault("ratchet_log", []).append(entry)

        if decision == "keep":
            if mode == "lean_proof":
                target["best_ratchet"] = {
                    "author": author,
                    "hypothesis": hypothesis,
                    "mode": mode,
                    "sorry_count": sorry_count,
                    "prooflen_bytes": prooflen_bytes,
                    "lean_code": cleaned_code,
                    "at": now,
                }
            else:
                target["best_ratchet"] = {
                    "author": author,
                    "hypothesis": hypothesis,
                    "mode": mode,
                    "bound_value": canonical_bound,
                    "witness": witness_clean,
                    "witness_verified": witness_verified,
                    "certification_status": "witness_verified" if witness_verified else "reported_unverified",
                    "at": now,
                }

        promoted = bool(mode == "lean_proof" and decision == "keep" and sorry_count == 0 and cleaned_code)
        if promoted:
            target["status"] = "proved"
            target["proved_by"] = author
            target["proved_at"] = now
            target["lean_code"] = cleaned_code
            target["verified_lean_sha256"] = verified_digest
            target["claimed_by"] = None
            target["lease_until"] = 0

        _save_plan_unlocked(plan, team_dir)
        out: dict[str, Any] = {
            "ok": True,
            "decision": decision,
            "promoted_to_proved": promoted,
            "best_ratchet": target.get("best_ratchet"),
            "attempts": len(target["ratchet_log"]),
        }
        if mode != "lean_proof":
            out["witness_verified"] = witness_verified
            out["certification_status"] = (
                "witness_verified" if witness_verified else "reported_unverified"
            )
        if lint_errors:
            out["lint_errors"] = lint_errors
            if "forbidden construct: import" in lint_errors:
                out["hint"] = _TEAMWORK_IMPORT_HINT
        if verify_error is not None:
            out["verify_error"] = verify_error

    try:
        from .stall import record_attempt

        stall_progress = decision == "keep" or promoted
        error_class = ""
        if promoted:
            error_class = ""
        elif verify_error is not None:
            error_class = "verify_error"
        elif lint_errors:
            error_class = "lint_error"
        elif decision != "keep":
            error_class = "ratchet_discard"
        stall_res = record_attempt(
            problem_id,
            agent=author,
            session_id="teamwork",
            lemma_name=lemma_name,
            progress=stall_progress,
            sorry_count=sorry_count if mode == "lean_proof" else None,
            error_class=error_class,
            approach=hypothesis,
            team_dir=team_dir,
        )
        out["stall"] = stall_res
    except (OSError, ValueError):
        pass
    return out


def _statement_to_prop(statement: str) -> str:
    """Convert a lemma signature fragment into a Lean 4 Prop expression for `def Hk : Prop := ...`."""
    s = (statement or "").strip()
    if not s:
        return "True"
    if s.startswith(":"):
        return s[1:].strip() or "True"
    depth = 0
    for idx, ch in enumerate(s):
        if ch in "([{\u27e8":
            depth += 1
        elif ch in ")]}\u27e9" and depth > 0:
            depth -= 1
        elif ch == ":" and depth == 0:
            binders = s[:idx].strip()
            body = s[idx + 1 :].strip() or "True"
            if binders:
                return f"∀ {binders}, {body}"
            return body
    return s


def _build_reduction_lean(problem_id: str, lemmas: list[dict[str, Any]]) -> str:
    """Emit a sorry-free LTS reduction skeleton (`reductions/{id}.R.lean`) for open subgoals."""
    lines: list[str] = [
        f"/-! LTS Reduction skeleton for `{problem_id}` (`reductions/{problem_id}.R.lean`). -/",
        f"-- Auto-generated from Teamwork plan for {problem_id}",
    ]
    open_items = [x for x in lemmas if not _proof_verified(x)]
    proved_items = [x for x in lemmas if _proof_verified(x)]

    if proved_items:
        lines.append("")
        for item in proved_items:
            lines.append(f"-- uses board #{item['index']} {item['name']} · by @{item['proved_by']}")
            lines.append(str(item["lean_code"]).strip())

    h_names: list[str] = []
    if open_items:
        lines.append("")
        for idx, item in enumerate(open_items, 1):
            h_name = f"H{idx}"
            h_names.append(h_name)
            lane = item.get("lane", "prove")
            prop_expr = _statement_to_prop(str(item.get("statement") or ""))
            detail = f" -- {item['detail']}" if item.get("detail") else ""
            lines.append(f"-- Subgoal #{item['index']} `{item['name']}` (lane: {lane}){detail}")
            lines.append(f"def {h_name} : Prop := {prop_expr}")

        params = " ".join(f"(h{i} : {h})" for i, h in enumerate(h_names, 1))
        if len(h_names) == 1:
            target_type = h_names[0]
            proof_term = "h1"
        else:
            target_type = " ∧ ".join(h_names)
            proof_term = "⟨" + ", ".join(f"h{i}" for i in range(1, len(h_names) + 1)) + "⟩"
        lines.append("")
        lines.append(f"theorem main {params} : {target_type} := {proof_term}")
    else:
        lines.append("")
        lines.append("theorem main : True := trivial")

    return "\n".join(lines) + "\n"


def export_lts_board(problem_id: str, team_dir: Path = DEFAULT_TEAM_DIR) -> dict[str, Any]:
    """Export the team plan as an LTS Team Board `PLAN:` block + assembled Lean skeleton with credit."""
    problem_id = _validate_id(problem_id, "problem_id")
    plan = load_plan(problem_id, team_dir)
    if plan is None:
        return {"ok": False, "error": f"no team plan for {problem_id}"}

    head_strat = plan["strategies"][-1]["text"] if plan.get("strategies") else f"Multi-head plan for {problem_id}"
    plan_lines = [f"PLAN: {head_strat}"]
    done_blocks: list[str] = []
    done_cmds: list[str] = []
    drafts: list[dict[str, Any]] = []
    lean_parts: list[str] = [f"-- Multi-head assembly for {problem_id}"]

    for item in plan["lemmas"]:
        suffix = f" -- {item['detail']}" if item.get("detail") else ""
        plan_lines.append(f"- lemma {item['name']} {item['statement']}{suffix}")
        if _proof_verified(item):
            done_blocks.append(f"DONE: board #{item['index']} {item['name']}\n{item['lean_code']}")
            done_cmds.append(f"tools/oma.sh done {problem_id} {item['index']} -")
            lean_parts.append(f"-- uses board #{item['index']} {item['name']} · by @{item['proved_by']}\n{item['lean_code']}")
        elif item["status"] == "proved" and item.get("lean_code"):
            drafts.append({
                "lemma_name": item["name"],
                "author": item["proved_by"],
                "lean_code": item["lean_code"],
                "verification_status": "unverified",
            })

    proved = len(done_blocks)
    reduction_lean = _build_reduction_lean(problem_id, plan["lemmas"])
    return {
        "ok": True,
        "problem_id": problem_id,
        "progress": f"{proved}/{len(plan['lemmas'])} lemmas proved",
        "lts_plan_post": "\n".join(plan_lines),
        "lts_done_posts": done_blocks,
        "draft_proofs": drafts,
        "assembled_lean": "\n\n".join(lean_parts) + "\n",
        "reduction_lean": reduction_lean,
        "oma_commands": {
            "taken": f"tools/oma.sh taken {problem_id}",
            "plan": f"tools/oma.sh plan {problem_id} -",
            "done": done_cmds,
            "bundle_check": f"tools/oma.sh bundle {problem_id} --check",
            "send_batch": "OMA_SUBMIT=shadow tools/oma.sh send",
        },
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
        best = item.get("best_ratchet")
        if isinstance(best, dict):
            b_mode = best.get("mode", "lean_proof")
            if b_mode == "lean_proof":
                ratchet_suffix = f" [ratchet: {best.get('sorry_count', 0)} sorry, {best.get('prooflen_bytes', 0)}B]"
            else:
                witness_info = f", witness: {best['witness']}" if best.get("witness") else ""
                if best.get("witness") and best.get("witness_verified") is not True:
                    witness_info += " (unverified)"
                ratchet_suffix = f" [ratchet: {b_mode}={best.get('bound_value')}{witness_info}]"
        else:
            ratchet_suffix = ""
        lines.append(
            f"- [ ] #{item['index']} `{item['name']}` — **{st}**{who}: `{item['statement']}`{ratchet_suffix}"
            if item["status"] != "proved"
            else (
                f"- [{'x' if _proof_verified(item) else ' '}] #{item['index']} `{item['name']}` — "
                f"**{'verified' if _proof_verified(item) else 'draft (unverified)'}**{who}: "
                f"`{item['statement']}`{ratchet_suffix}"
            )
        )
    lines.append("")
    if plan.get("dead_ends"):
        lines.append("## Dead Ends & Counterexamples (do not repeat)")
        for d in plan["dead_ends"]:
            lines.append(f"- `{d['lemma']}` (**@{d['author']}**): {d['note']}")
        lines.append("")
    return "\n".join(lines)
