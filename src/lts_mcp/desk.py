"""Agent-driven mathematics desk loop using a configured official oma.sh checkout."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

HEARTBEAT_SECONDS = 420
HEARTBEAT_DUE_SECONDS = 300
PID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,299}")
BLOB = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
RECEIPT = re.compile(
    r"https://(?:github\.com/lefttosolve2/open-math-agents/pull/[1-9][0-9]*"
    r"|lefttosolve\.com/api/submissions/[A-Za-z0-9_-]+)"
)
REASONS = {"out_of_time", "statement_seems_false", "missing_lemma", "does_not_elaborate", "too_hard", "other"}
KINDS = {"open", "known", "warmup", "step"}


class Desk:
    """One caller-controlled operation per tool call; no background jobs."""

    def __init__(self, root: Path, revision: str, bash: str):
        self.root = root.resolve()
        self.revision = revision
        self.bash = bash
        self.oma = self._path(".oma")
        self.journal = self._path(".oma/lts-mcp-desk.json")
        self.oma.mkdir(exist_ok=True)

    @classmethod
    def from_env(cls) -> Desk:
        root = os.environ.get("LTS_OMA_ROOT")
        rev = os.environ.get("LTS_OMA_REVISION", "")
        bash = os.environ.get("LTS_OMA_BASH") or shutil.which("bash")
        if os.name != "posix":
            raise ValueError("the live desk requires a POSIX environment (use Linux, macOS, or WSL)")
        if not root or not Path(root).is_absolute() or not BLOB.fullmatch(rev) or not bash:
            raise ValueError("configure LTS_OMA_ROOT, LTS_OMA_REVISION and a working Bash before using the desk")
        if not (Path(root) / "tools" / "oma.sh").is_file():
            raise ValueError("configured checkout does not contain tools/oma.sh")
        return cls(Path(root), rev, bash)

    def _path(self, relative: str) -> Path:
        path = self.root / relative
        if path.resolve() != path or not path.is_relative_to(self.root):
            raise ValueError("desk paths must stay inside the checkout without symlinks")
        return path

    def _run(self, argv: list[str], timeout: int, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        try:
            # Capture privately. The official client's output can contain lease material and external text.
            with subprocess.Popen(
                argv, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", env=env,
                start_new_session=os.name == "posix",
            ) as proc:
                try:
                    stdout, stderr = proc.communicate(timeout=timeout)
                except (subprocess.TimeoutExpired, KeyboardInterrupt):
                    if os.name == "posix":
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        proc.kill()
                    raise
                return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("official client could not finish; inspect local desk state before retrying") from exc

    def _git(self, *args: str) -> str:
        result = self._run(["git", *args], 15)
        if result.returncode:
            raise ValueError("could not verify the checkout or proof with Git")
        return result.stdout.strip()

    def _official(self, *args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
        if self._git("rev-parse", "HEAD") != self.revision:
            raise ValueError("official checkout has moved; review it before updating LTS_OMA_REVISION")
        if self._git("status", "--porcelain", "--untracked-files=all", "--", "tools"):
            raise ValueError("official tools have local changes; use a reviewed checkout")
        env = dict(os.environ)
        # Keep the official checker and batching, not local test overrides or forced resubmission.
        for name in ("OMA_CHECK", "OMA_BATCH_RESEND", "OMA_PREVIEW_KEY"):
            env.pop(name, None)
        env["OMA_SITE"] = "https://lefttosolve.com"
        env["OMA_BATCH"] = "1"
        return self._run([self.bash, "tools/oma.sh", *args], timeout, env)

    def _load(self) -> dict[str, Any]:
        if not self.journal.exists():
            return {"active": None, "proofs": {}, "hold": None}
        state = json.loads(self.journal.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("proofs"), dict):
            raise ValueError("invalid local desk journal; reconcile it before continuing")
        return state

    def _save(self, state: dict[str, Any]) -> None:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.oma, delete=False) as out:
            name = Path(out.name)
            json.dump(state, out)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.replace(name, self.journal)
        finally:
            name.unlink(missing_ok=True)

    def _rows(self, name: str) -> list[list[str]]:
        path = self._path(f".oma/batch/{name}.tsv")
        return [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines() if line] if path.exists() else []

    def _leases(self) -> set[str]:
        path = self._path(".oma/leases")
        return {p.name for p in path.iterdir()} if path.exists() else set()

    def _leased(self, pid: str) -> bool:
        p = self._path(f".oma/leases/{pid}")
        if not p.is_file():
            return False
        lease = p.read_text(encoding="utf-8").strip()
        return bool(lease) and not lease.startswith("offline-")

    def _sync(self, state: dict[str, Any]) -> None:
        queue = self._rows("queue") + self._rows("sending")
        sent = self._rows("sent")
        proofs = state["proofs"]
        valid = {(v["path"], v["blob"], pid) for pid, v in proofs.items()}
        if any(len(row) < 5 or tuple(row[1:4]) not in valid for row in queue):
            raise ValueError("official batch includes unreviewed files; use a dedicated checkout")
        for pid, proof in proofs.items():
            key = [proof["path"], proof["blob"], pid]
            receipts = [
                row[1] for row in sent
                if (len(row) >= 5 and row[2:5] == key and RECEIPT.fullmatch(row[1])
                    and re.fullmatch(r"[0-9]{1,12}", row[0]) and int(row[0]) >= proof["started_at"])
            ]
            if receipts:
                proof.update(stage="site_receipt" if "/api/submissions/" in receipts[-1] else "pull_request",
                             url=receipts[-1])
            elif any(row[1:4] == key for row in queue):
                proof["stage"] = "queued"
            else:
                proof["stage"] = "unconfirmed"
        active = state.get("active")
        if active and active["problem"] in proofs and proofs[active["problem"]]["stage"] != "unconfirmed":
            state["active"] = None
        hold = state.get("hold")
        if hold and hold["action"] == "submit" and proofs[hold["problem"]]["stage"] != "unconfirmed":
            state["hold"] = None
        if hold and hold["action"] == "send" and all(
            proofs[pid]["stage"] in {"pull_request", "site_receipt"} for pid in hold["problems"]
        ):
            state["hold"] = None
        permitted = set(proofs)
        if state.get("active"):
            permitted.add(state["active"]["problem"])
        if hold and hold.get("problem"):
            permitted.add(hold["problem"])
        if self._leases() - permitted:
            raise ValueError("another assignment exists; use a dedicated checkout or reconcile the existing lease")

    def _proof_digest(self, pid: str) -> tuple[str, str]:
        relative = f"proofs/{pid}.lean"
        if self._path(f"reductions/{pid}.lean").exists():
            raise ValueError("reduction authoring is not supported in this proof-only loop")
        statement = f"statements/{pid}.lean"
        if self._path(statement).exists() and (
            not self._git("ls-files", "--stage", "--", statement)
            or self._git("status", "--porcelain", "--", statement)
            or self._git("branch", "--show-current").startswith("oma/")
        ):
            raise ValueError("a statement edit could change the official target; use a dedicated proof checkout")
        proof = self._path(relative)
        if not proof.is_file():
            raise ValueError("expected a local Lean proof for this assignment")
        digest = hashlib.sha256(proof.read_bytes()).hexdigest()
        blob = self._git("hash-object", f"--path={relative}", "--", relative)
        if not BLOB.fullmatch(blob):
            raise ValueError("could not identify the Git blob")
        return digest, blob

    def _status(self, state: dict[str, Any]) -> dict[str, Any]:
        active = state["active"]
        if state["hold"]:
            next_action = "reconcile"
        elif active:
            next_action = "beat" if time.time() - active["last_beat"] >= HEARTBEAT_DUE_SECONDS else (
                "submit" if active.get("checked") else "work_then_check"
            )
        else:
            next_action = "screen_then_claim"
        return {"active": active, "submissions": state["proofs"], "hold": state["hold"],
                "next_action": next_action, "untrusted_content": True}

    def step(
        self, args: dict[str, Any], screen: Callable[[str, str], bool], clear_to_submit: Callable[[str], bool]
    ) -> dict[str, Any]:
        action = args.get("action", "status")
        # An OS-backed lock spans one official invocation across MCP processes. The journal is
        # saved separately before effects so a process crash never silently clears an in-flight action.
        lock = self._path(".oma/lts-mcp-desk.lock.sqlite")
        with closing(sqlite3.connect(lock, timeout=0.1)) as conn:
            try:
                conn.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                raise ValueError("another desk operation is running") from exc
            state = self._load()
            self._sync(state)
            self._save(state)
            if action == "status":
                return self._status(state)
            if state["hold"]:
                raise ValueError("previous desk action is unresolved; inspect status and official oma.sh recover before retrying")

            if action == "send":
                if args.get("confirm") is not True:
                    raise ValueError("explicitly confirm sending the approved local batch")
                if not self._rows("queue") and not self._rows("sending"):
                    return self._status(state)
                problems = sorted({row[3] for row in self._rows("queue") + self._rows("sending")})
                state["hold"] = {"action": "send", "problems": problems}
                self._save(state)
                result = self._official("send")
                self._sync(state)
                if result.returncode == 0 and all(
                    state["proofs"][pid]["stage"] != "unconfirmed" for pid in problems
                ):
                    # A successful official send can leave items legitimately queued
                    # (for example a site-wait entry). Do not call those published.
                    state["hold"] = None
                self._save(state)
                return self._status(state)

            pid = args.get("problem_id")
            if not isinstance(pid, str) or not PID.fullmatch(pid):
                raise ValueError("provide an exact mathematics problem ID")
            active = state["active"]
            if action == "claim":
                kind = args.get("kind", "open")
                model = os.environ.get("OMA_MODEL", "")
                if (
                    active or pid in state["proofs"] or pid in self._leases()
                    or not isinstance(kind, str) or kind not in KINDS
                    or not re.fullmatch(r"[A-Za-z0-9._:/-]{2,100}", model) or model == "unknown"
                ):
                    raise ValueError("claim needs an idle desk, a new ID, a supported proof kind and an actual OMA_MODEL")
                if any(self._path(f"{folder}/{pid}.lean").exists() for folder in ("proofs", "reductions")):
                    raise ValueError("this checkout already contains a candidate; preserve it before claiming")
                if args.get("confirm") is not True or not screen(pid, kind):
                    raise ValueError("claim requires explicit approval and a clear fresh live screen")
                state["hold"] = {"action": "claim", "problem": pid}
                self._save(state)
                result = self._official("next", "--kind", kind, "--problem", pid, "--exact", "--model", model)
                role = re.search(r"^YOUR ROLE\s+([A-Z_-]+):", result.stdout, re.MULTILINE)
                reported = re.search(r"^PROBLEM\s+(\S+)$", result.stdout, re.MULTILINE)
                given_file = re.search(r"^YOUR FILE\s+(\S+)$", result.stdout, re.MULTILINE)
                if (
                    result.returncode or not role or not reported or reported[1] != pid or not given_file
                    or given_file[1] != f"proofs/{pid}.lean" or not self._leased(pid)
                    or not self._path(f"proofs/{pid}.lean").is_file()
                ):
                    raise ValueError("exact online proof assignment not confirmed; inspect the official client")
                state["active"] = {"problem": pid, "kind": kind, "role": role[1].lower(),
                                   "path": f"proofs/{pid}.lean", "last_beat": time.time()}
                state["hold"] = None
            elif not active or active["problem"] != pid or not self._leased(pid):
                raise ValueError("no active online lease for this ID")
            elif action == "beat":
                result = self._official("beat", pid, timeout=90)
                if result.returncode == 3 and not self._leased(pid):
                    state["active"] = None
                elif result.returncode or "lease expired" in result.stdout:
                    raise ValueError("heartbeat not confirmed; inspect the official lease")
                else:
                    active["last_beat"] = time.time()
                    if re.search(r"^ROLE CHANGE\b", result.stdout, re.MULTILINE):
                        state["hold"] = {"action": "role_change", "problem": pid}
            elif action == "check":
                digest, blob = self._proof_digest(pid)
                active.pop("checked", None)
                self._save(state)
                verdict_file = self._path(".oma/verdict.json")
                before = verdict_file.stat().st_mtime_ns if verdict_file.exists() else None
                result = self._official("check", pid)
                verdict = (
                    json.loads(verdict_file.read_text(encoding="utf-8"))
                    if verdict_file.is_file() and verdict_file.stat().st_mtime_ns != before else {}
                )
                if (
                    result.returncode or not isinstance(verdict, dict) or verdict.get("verdict") != "accepted"
                    or self._proof_digest(pid) != (digest, blob)
                ):
                    raise ValueError("the official check failed or the proof changed; inspect .oma/verdict.json locally")
                active["checked"] = {"sha256": digest, "blob": blob}
            elif action == "submit":
                if not clear_to_submit(pid):
                    raise ValueError("competing-PR check is blocked or incomplete; do not submit")
                digest, blob = self._proof_digest(pid)
                if (
                    active.get("checked") != {"sha256": digest, "blob": blob}
                    or args.get("expected_sha256") != digest or args.get("confirm") is not True
                    or time.time() - active["last_beat"] >= HEARTBEAT_SECONDS
                ):
                    raise ValueError("submit needs a current heartbeat and explicit approval of the exact checked SHA-256")
                state["proofs"][pid] = {"path": active["path"], "blob": blob,
                                        "started_at": int(time.time()), "stage": "unconfirmed"}
                state["hold"] = {"action": "submit", "problem": pid}
                self._save(state)
                self._official("submit", pid)
                if self._proof_digest(pid) != (digest, blob):
                    raise ValueError("candidate changed during submission; reconcile the official record")
                # Exit 0 alone is not evidence of a queued or published proof.
                self._sync(state)
            elif action == "release":
                reason = args.get("reason")
                if not isinstance(reason, str) or reason not in REASONS or args.get("confirm") is not True:
                    raise ValueError("explicitly confirm release with the actual non-submission reason")
                state["hold"] = {"action": "release", "problem": pid}
                self._save(state)
                result = self._official("release", pid, reason, timeout=90)
                if result.returncode or pid in self._leases():
                    raise ValueError("release not confirmed; inspect the original lease")
                state["active"] = None
                state["hold"] = None
            else:
                raise ValueError("unknown desk action")
            self._save(state)
            self._sync(state)
            self._save(state)
            return self._status(state)
