#!/usr/bin/env python3
"""Checked-in Lean 4 kernel verifier wrapper for lts-mcp.

Used as `LTS_VERIFY_CMD` (lts-mcp appends the temp `.lean` file path) or via the
`lts-lean-verify` console script. This module is intentionally standalone (stdlib only,
no relative imports) so it can also be run directly as a script in CI/tests.

Verification succeeds only when:
- Lean exits 0 with no errors and no `sorry`/`admit` warning;
- every theorem/lemma in the file receives an axiom report from `#print axioms`;
- every reported axiom is in Lean's standard allowed set:
  `propext`, `Classical.choice`, `Quot.sound`.

If `LTS_LEAN_PROJECT` points at a Lake project (or the target file lives inside one),
verification runs `lake env lean --json` from that project so imports such as Mathlib
resolve. Otherwise it runs the pinned Lean binary standalone, which only resolves core
Lean modules and fails closed on unresolved imports.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PINNED_LEAN_TOOLCHAIN = "leanprover/lean4:v4.33.1"
ALLOWED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_DECL_RE = re.compile(
    r"^[ \t]*(?:@\[[^\]]*\]\s*)?((?:(?:private|protected|noncomputable)\s+)*)"
    r"(?:theorem|lemma)\s+((?:«[^»\n]+»|[^\s:({[])+)"
)
_NAMESPACE_RE = re.compile(r"^[ \t]*(namespace|section)\s+([^\s]+)")
_END_RE = re.compile(r"^[ \t]*end(?:\s+([^\s]+))?[ \t]*$")
_LEMMA_KW_LINE_RE = re.compile(
    r"^([ \t]*(?:@\[[^\]]*\]\s*)?(?:(?:private|protected|noncomputable)\s+)*)lemma\b"
)
_AXIOM_NONE_RE = re.compile(r"'(.+)' does not depend on any axioms")
_AXIOM_LIST_RE = re.compile(r"'(.+)' depends on axioms: \[([^\]]*)\]")
_DECL_KEYWORD_RE = re.compile(r"\b(?:theorem|lemma)\b")

_VERSION_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


def _env_true(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in _TRUE_VALUES


def strict_verifier_required() -> bool:
    """Return True when production fail-closed verifier mode is enabled."""
    return _env_true("LTS_REQUIRE_VERIFIER") or _env_true("LTS_REQUIRE_VERIFIERS")


def _toolchain_version(toolchain: str) -> str | None:
    marker = ":v"
    if marker in toolchain:
        return toolchain.rsplit(marker, 1)[1]
    return None


def _resolve_binary(name: str, env_var: str) -> tuple[str | None, str | None]:
    explicit = (os.environ.get(env_var) or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate), None
        return None, f"{env_var}={explicit!r} is not an executable file"
    candidates: list[Path] = []
    elan_home = (os.environ.get("ELAN_HOME") or "").strip()
    if elan_home:
        candidates.append(Path(elan_home).expanduser() / "bin" / name)
    candidates.append(Path.home() / ".elan" / "bin" / name)
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate), None
    found = shutil.which(name)
    if found:
        return found, None
    return None, f"{name} executable not found (install the pinned toolchain or set {env_var})"


def _binary_version(binary: str) -> dict[str, Any]:
    try:
        st = os.stat(binary)
        cache_key = (binary, int(st.st_mtime_ns), int(st.st_size))
    except OSError as exc:
        return {"version": None, "raw": None, "error": str(exc)}
    cached = _VERSION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    info: dict[str, Any] = {"version": None, "raw": None, "error": None}
    try:
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        raw = ((proc.stdout or "") + (proc.stderr or "")).strip()
        info["raw"] = raw[:300] if raw else None
        if proc.returncode != 0:
            info["error"] = raw[-300:] if raw else f"{binary} --version exited {proc.returncode}"
        else:
            m = re.search(r"version\s+([^,\s]+)", raw)
            if m:
                info["version"] = m.group(1)
    except (OSError, subprocess.SubprocessError) as exc:
        info["error"] = str(exc)
    _VERSION_CACHE[cache_key] = info
    return info


def _resolve_project(project: str | None, target: Path | None = None) -> tuple[Path | None, str | None]:
    raw = (project or os.environ.get("LTS_LEAN_PROJECT") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_dir():
            return None, f"LTS_LEAN_PROJECT={raw!r} is not a directory"
        if not ((candidate / "lakefile.toml").is_file() or (candidate / "lakefile.lean").is_file()):
            return None, f"LTS_LEAN_PROJECT={raw!r} has no lakefile.toml or lakefile.lean"
        return candidate.resolve(), None
    if target is not None:
        try:
            start = target.resolve().parent
        except OSError:
            start = target.parent
        for directory in (start, *start.parents):
            if (directory / "lakefile.toml").is_file() or (directory / "lakefile.lean").is_file():
                return directory, None
    return None, None


def lean_status(project: str | None = None) -> dict[str, Any]:
    """Report local Lean/Lake availability without compiling anything."""
    lean_bin, lean_err = _resolve_binary("lean", "LTS_LEAN_BIN")
    lake_bin, lake_err = _resolve_binary("lake", "LTS_LAKE_BIN")
    project_dir, project_err = _resolve_project(project)
    version_info: dict[str, Any] = (
        _binary_version(lean_bin)
        if lean_bin
        else {"version": None, "raw": None, "error": None}
    )
    expected = _toolchain_version(PINNED_LEAN_TOOLCHAIN)
    return {
        "available": bool(lean_bin and not version_info.get("error")),
        "binary": lean_bin,
        "version": version_info.get("version"),
        "version_raw": version_info.get("raw"),
        "error": lean_err or version_info.get("error"),
        "pinned_toolchain": PINNED_LEAN_TOOLCHAIN,
        "expected_version": expected,
        "matches_pinned": bool(expected and version_info.get("version") == expected),
        "lake_binary": lake_bin,
        "lake_available": bool(lake_bin and not lake_err),
        "lake_error": lake_err,
        "project": str(project_dir) if project_dir else None,
        "project_valid": project_err is None,
        "project_error": project_err,
    }


def _strip_lean_comments(src: str) -> str:
    """Mask Lean comments and string/char literals with spaces, preserving newlines."""
    out: list[str] = []
    i, n = 0, len(src)
    mode = "normal"
    depth = 0
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if mode == "normal":
            if ch == "/" and nxt == "-":
                mode = "block"
                depth = 1
                out.append("  ")
                i += 2
                continue
            if ch == "-" and nxt == "-":
                mode = "line"
                out.append("  ")
                i += 2
                continue
            if ch == '"':
                mode = "string"
                out.append(" ")
                i += 1
                continue
            if ch == "'" and (i == 0 or not (src[i - 1].isalnum() or src[i - 1] in "_'")):
                # Lean char literal: '\n' / 'a' / '"' (avoid identifier primes like h').
                if i + 3 < n and src[i + 1] == "\\" and src[i + 3] == "'":
                    out.append("    ")
                    i += 4
                    continue
                if i + 2 < n and src[i + 2] == "'" and src[i + 1] != "\n":
                    out.append("   ")
                    i += 3
                    continue
            out.append(ch)
            i += 1
        elif mode == "line":
            if ch == "\n":
                mode = "normal"
                out.append("\n")
            else:
                out.append(" ")
            i += 1
        elif mode == "block":
            if ch == "/" and nxt == "-":
                depth += 1
                out.append("  ")
                i += 2
                continue
            if ch == "-" and nxt == "/":
                depth -= 1
                out.append("  ")
                i += 2
                if depth == 0:
                    mode = "normal"
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
        else:  # string literal
            if ch == "\\" and i + 1 < n:
                out.append(" " if src[i + 1] != "\n" else " \n")
                i += 2
                continue
            out.append("\n" if ch == "\n" else " ")
            if ch == '"':
                mode = "normal"
            i += 1
    return "".join(out)


def _extract_declaration_records(src: str) -> tuple[list[tuple[str, bool]], int]:
    """Return `(name, is_private)` declaration records and raw theorem/lemma keyword count."""
    clean = _strip_lean_comments(src)
    block_stack: list[tuple[str, str]] = []
    records: list[tuple[str, bool]] = []
    seen: set[tuple[str, bool]] = set()
    for line in clean.splitlines():
        ns_match = _NAMESPACE_RE.match(line)
        if ns_match:
            block_stack.append((ns_match.group(1), ns_match.group(2)))
            continue
        end_match = _END_RE.match(line)
        if end_match:
            if block_stack:
                block_stack.pop()
            continue
        decl_match = _DECL_RE.match(line)
        if not decl_match:
            continue
        modifiers = decl_match.group(1).split()
        is_private = "private" in modifiers
        raw_name = decl_match.group(2).strip()
        if raw_name.startswith("_root_."):
            full_name = raw_name[len("_root_."):]
        else:
            prefix = [name for kind, name in block_stack if kind == "namespace"]
            full_name = ".".join([*prefix, raw_name])
        if full_name and (full_name, is_private) not in seen:
            records.append((full_name, is_private))
            seen.add((full_name, is_private))
    keyword_count = len(_DECL_KEYWORD_RE.findall(clean))
    return records, keyword_count


def extract_declarations(src: str) -> list[str]:
    """Return fully-qualified non-private theorem/lemma names (comments/strings ignored)."""
    records, _ = _extract_declaration_records(src)
    return [name for name, is_private in records if not is_private]


def _rewrite_lemma_keyword(src: str) -> str:
    """Rewrite Mathlib `lemma` commands to core `theorem` outside comments/strings."""
    masked_lines = _strip_lean_comments(src).splitlines(keepends=True)
    source_lines = src.splitlines(keepends=True)
    out_lines: list[str] = []
    for orig, masked in zip(source_lines, masked_lines):
        m = _LEMMA_KW_LINE_RE.match(masked)
        if m:
            pos = m.end(1)
            if orig[pos:pos + 5] == "lemma":
                orig = orig[:pos] + "theorem" + orig[pos + 5:]
        out_lines.append(orig)
    return "".join(out_lines)


def _format_message(target: Path, msg: dict[str, Any]) -> str:
    raw_pos = msg.get("pos")
    pos: dict[str, Any] = raw_pos if isinstance(raw_pos, dict) else {}
    line = pos.get("line")
    col = pos.get("column")
    data = str(msg.get("data") or "").strip()
    caption = str(msg.get("caption") or "").strip()
    text = f"{caption}:\n{data}" if caption else data
    if line is not None and col is not None:
        return f"{target}:{line}:{col}: {text}"
    return f"{target}: {text}"


def _run_lean_command(
    cmd: list[str],
    *,
    cwd: Path | None,
    timeout: int,
) -> tuple[int | None, str, str, bool]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            start_new_session=(os.name == "posix"),
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            return proc.returncode, stdout or "", stderr or "", False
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
            return None, "", "", True
    except OSError as exc:
        return None, "", str(exc), False
    finally:
        if proc is not None:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass


def verify_lean_file(
    target: Path | str,
    *,
    timeout: int = 120,
    project: str | None = None,
) -> dict[str, Any]:
    """Kernel-check a Lean file via Lean/--json plus `#print axioms` audit."""
    started = time.monotonic()
    target_path = Path(target)
    result: dict[str, Any] = {
        "ok": False,
        "verifier": "lean-kernel",
        "mode": None,
        "project": None,
        "target": str(target_path),
        "declarations": [],
        "axioms": {},
        "errors": [],
        "warnings": [],
        "elapsed_ms": 0,
    }
    try:
        if not target_path.is_file():
            result["errors"].append(f"target file not found: {target_path}")
            return result
        raw_bytes = target_path.read_bytes()
        if len(raw_bytes) > 5 * 1024 * 1024:
            result["errors"].append("target file exceeds 5 MiB verifier limit")
            return result
        source = raw_bytes.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError) as exc:
        result["errors"].append(f"could not read target file: {exc}")
        return result
    if not source.strip():
        result["errors"].append("empty Lean file")
        return result

    records, keyword_count = _extract_declaration_records(source)
    declarations = [name for name, is_private in records if not is_private]
    result["declarations"] = declarations
    if keyword_count > len(records):
        result["errors"].append(
            "could not audit every theorem/lemma declaration (unsupported declaration syntax); "
            "place each declaration at the start of its own line"
        )
    if not declarations and not result["errors"]:
        result["errors"].append("no non-private theorem or lemma declaration found")
    if result["errors"]:
        return result

    project_dir, project_err = _resolve_project(project, target_path)
    if project_err:
        result["errors"].append(project_err)
        return result
    lake_bin: str | None = None
    if project_dir is not None:
        lake_bin, lake_err = _resolve_binary("lake", "LTS_LAKE_BIN")
        if not lake_bin:
            result["errors"].append(lake_err or "lake executable not found for project verification")
            return result
        result["project"] = str(project_dir)
        result["mode"] = "lake-project"
        compile_source = source
    else:
        lean_bin, lean_err = _resolve_binary("lean", "LTS_LEAN_BIN")
        if not lean_bin:
            result["errors"].append(lean_err or "lean executable not found")
            return result
        result["mode"] = "standalone-lean"
        # Lean core has `theorem` but not Mathlib's `lemma` command alias.
        compile_source = _rewrite_lemma_keyword(source)

    audit_text = compile_source.rstrip() + "\n"
    for decl in declarations:
        audit_text += f"\n#print axioms _root_.{decl}\n"

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".lean",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(audit_text)
            fh.flush()
            os.fsync(fh.fileno())
        if project_dir is not None:
            assert lake_bin is not None
            cmd = [lake_bin, "env", "lean", "--json", tmp_path]
            cwd = project_dir
        else:
            lean_bin, _ = _resolve_binary("lean", "LTS_LEAN_BIN")
            assert lean_bin is not None
            cmd = [lean_bin, "--json", tmp_path]
            cwd = None
        rc, stdout, stderr, timed_out = _run_lean_command(cmd, cwd=cwd, timeout=timeout)
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        if timed_out:
            result["errors"].append(f"Lean verification timed out after {timeout}s")
            return result
        if rc is None:
            result["errors"].append(f"Lean verifier failed to execute: {stderr[-500:].strip()}")
            return result

        errors: list[str] = []
        warnings: list[str] = []
        axioms: dict[str, list[str]] = {}
        non_json_lines: list[str] = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                non_json_lines.append(line)
                continue
            if not isinstance(msg, dict):
                non_json_lines.append(line)
                continue
            severity = msg.get("severity")
            data = str(msg.get("data") or "")
            if severity == "error":
                errors.append(_format_message(target_path, msg))
            elif severity == "warning":
                warnings.append(_format_message(target_path, msg))
                if msg.get("kind") == "hasSorry" or re.search(r"\b(?:sorry|admit)\b", data):
                    errors.append(f"forbidden sorry/admit warning: {_format_message(target_path, msg)}")
            elif severity == "information":
                none_match = _AXIOM_NONE_RE.search(data)
                list_match = _AXIOM_LIST_RE.search(data)
                if none_match:
                    axioms[none_match.group(1)] = []
                elif list_match:
                    name = list_match.group(1)
                    raw_axioms = list_match.group(2).replace("\n", " ")
                    items = [part.strip() for part in raw_axioms.split(",") if part.strip()]
                    axioms[name] = items
                    disallowed = sorted(set(items) - ALLOWED_AXIOMS)
                    if disallowed:
                        errors.append(
                            f"{name} depends on disallowed axioms: {', '.join(disallowed)}"
                        )
        if non_json_lines:
            # Lake/Lean can emit plain warnings; never let unknown output hide a failure.
            joined = "\n".join(non_json_lines)
            if rc != 0:
                errors.append(joined[-1000:])

        if rc != 0 and not errors:
            tail = (stderr.strip() or stdout.strip())[-1000:]
            errors.append(tail or f"Lean exited with code {rc}")
        if rc != 0 and stderr.strip():
            warnings.extend(line for line in stderr.strip().splitlines() if line.strip())

        if not errors:
            for decl in declarations:
                if decl not in axioms:
                    errors.append(f"missing axiom audit result for declaration: {decl}")

        result["axioms"] = axioms
        result["warnings"] = warnings[:20]
        result["errors"] = errors[:20]
        result["ok"] = not errors
        return result
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Lean 4 kernel verifier wrapper for lts-mcp (LTS_VERIFY_CMD)."
    )
    ap.add_argument("target", nargs="?", help="Lean .lean file to verify")
    ap.add_argument(
        "--timeout",
        type=int,
        default=int(os.environ.get("LTS_LEAN_VERIFY_TIMEOUT", "120") or "120"),
        help="Verification timeout in seconds (default: LTS_LEAN_VERIFY_TIMEOUT or 120)",
    )
    ap.add_argument("--project", default=None, help="Lake project directory (else LTS_LEAN_PROJECT or target parent)")
    ap.add_argument("--probe", action="store_true", help="Only report Lean/Lake availability as JSON")
    args = ap.parse_args(argv)

    if args.probe:
        status = lean_status(project=args.project)
        ok = bool(status["available"] and status["project_valid"])
        print(json.dumps({"ok": ok, "lean": status}, ensure_ascii=False))
        return 0 if ok else 1
    if not args.target:
        ap.error("target .lean file is required unless --probe is used")
    if args.timeout <= 0:
        ap.error("--timeout must be > 0")
    result = verify_lean_file(args.target, timeout=args.timeout, project=args.project)
    print(json.dumps(result, ensure_ascii=False))
    if not result["ok"]:
        for err in result["errors"]:
            print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
