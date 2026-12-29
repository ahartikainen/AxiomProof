"""Frozen proof tasks, sandboxed verification, and bounded search."""
import difflib
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path

from .common import digest, execute, git, rooted, write_json

AXIOMS = frozenset(("propext", "Classical.choice", "Quot.sound"))
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")
HOLE = re.compile(r"( +)sorry(?: +--[^\r\n]*)?")
FORBIDDEN = re.compile(
    r"(?<![\w'])(sorry|sorryAx|admit|axiom|unsafe|run_tac|run_elab|elab|macro|syntax|"
    r"initialize|builtin_initialize|native_decide|set_option|theorem|lemma|def|abbrev|"
    r"constant|opaque|import|namespace|section|instance|attribute|mutual|command|"
    r"declaration|include|omit|private|public|protected|export|open|end|"
    r"trace|dbg_trace|logInfo|logWarning|logError)(?![\w'])")
STRATEGIES = (
    "Find applicable existing lemmas; exact?, apply?, simpa or library_search-like tactics.",
    "Expose hypotheses and normalize arithmetic or algebra.",
    "Decompose into intermediate have lemmas and assemble them.",
    "Try induction, cases, or extensionality, preserving nested indentation.",
    "Rewrite definitions to a different representation.",
    "Work backwards from the goal and establish intermediate facts.",
    "Find a different argument rather than repeating a failed approach.",
)


def clean_snapshot(project):
    project = Path(project).resolve()
    if git(project, "rev-parse", "--show-toplevel").decode().strip() != str(project):
        raise ValueError("--project must be the repository root")
    if git(project, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Commit or stash tracked changes before creating/running tasks")
    return git(project, "rev-parse", "HEAD").decode().strip()


def scan(project):
    result = []
    for rel in git(project, "ls-files", "-z", "--", "*.lean").decode().split("\x00"):
        if not rel:
            continue
        path = rooted(project, rel)
        if not path.is_file():
            continue
        for line, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if HOLE.fullmatch(text):
                result.append({"file": rel, "line": line, "text": text,
                               "review_required": True})
    return result


def make_task(project, file, line, theorem, allowed_axioms, task_id=None):
    if not NAME.fullmatch(theorem):
        raise ValueError("Use a public fully qualified Lean identifier")
    if not set(allowed_axioms) <= AXIOMS:
        raise ValueError("Only standard Lean foundations may be allowed")
    commit = clean_snapshot(project)
    path = rooted(project, file)
    data = path.read_bytes()
    if path.suffix != ".lean" or b"\r" in data or not data.endswith(b"\n"):
        raise ValueError("Expected a UTF-8 LF-terminated .lean file")
    lines = data.decode("utf-8").splitlines()
    if not 1 <= line <= len(lines) or not HOLE.fullmatch(lines[line - 1]):
        raise ValueError("Line must contain an indented standalone sorry")
    if git(project, "show", f"HEAD:{file}") != data:
        raise ValueError("Target file must be tracked and committed")
    return {"schema": 1, "id": task_id or theorem, "commit": commit, "file": file,
            "sha256": digest(data), "line": line, "theorem": theorem,
            "expected": lines[line - 1], "allowed_axioms": sorted(set(allowed_axioms))}


def load_task(project, task):
    if task.get("schema") != 1:
        raise ValueError("Unsupported task schema")
    current = make_task(project, task["file"], task["line"], task["theorem"],
                        task["allowed_axioms"], task["id"])
    if current != task:
        raise ValueError("Task snapshot changed; create a reviewed manifest for current commit")
    return rooted(project, task["file"]).read_text(encoding="utf-8")


def extract(raw, limit):
    if not isinstance(raw, str) or len(raw) > 160_000:
        return [], ["Missing or oversized response"]
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S | re.I)
    if re.search(r"</?think>", raw, re.I):
        return [], ["Unclosed reasoning marker"]
    raw = raw.replace("\r\n", "\n")
    blocks = re.findall(r"^\s*```(?:lean4?|text)?[ \t]*\n(.*?)\n[ \t]*```[ \t]*$", raw, re.M | re.S | re.I)
    if "```" in raw and not blocks:
        return [], ["No complete code fence"]
    result, errors = [], []
    for block in reversed((blocks or [raw])[-16:]):
        try:
            body = textwrap.dedent(block).strip("\n ")
            if body.startswith("by\n"):
                body = textwrap.dedent(body[3:]).strip("\n ")
            elif body.startswith("by ") and "\n" not in body:
                body = body[3:].strip()
            if any(c in body for c in ("#", "/-", "-/", "\r", "\t", '"', "`", "\u2028", "\u2029")):
                raise ValueError("Forbidden command, string, comment or control marker")
            body = textwrap.dedent("\n".join(line for line in body.split("\n")
                                            if not line.lstrip().startswith("--"))).strip()
            if not body or len(body) > 40_000:
                raise ValueError("Empty or oversized proof body")
            forbidden = FORBIDDEN.search(body)
            if forbidden or any(ord(c) < 32 and c != "\n" for c in body):
                raise ValueError("Forbidden token or control character" + (": " + forbidden.group() if forbidden else ""))
            if body not in result:
                result.append(body)
            if len(result) >= limit:
                break
        except ValueError as exc:
            errors.append(str(exc))
    return result, errors


def render(source, task, body):
    lines = source.splitlines(keepends=True)
    index = task["line"] - 1
    old = lines[index].rstrip("\n")
    if old != task["expected"]:
        raise ValueError("Frozen proof hole changed")
    indent = HOLE.fullmatch(old)[1]
    # Every candidate line stays inside the original tactic indentation.
    lines[index] = textwrap.indent(body, indent) + "\n"
    return "".join(lines)


def parse_audit(output, code, theorem):
    if code or re.search(r"\berror:", output):
        return None
    lines = [line.strip() for line in output.splitlines() if line.startswith(f"'{theorem}' ")]
    if len(lines) != 1:
        return None
    if lines[0] == f"'{theorem}' does not depend on any axioms":
        return []
    match = re.fullmatch(re.escape(f"'{theorem}' depends on axioms: ") + r"\[(.*?)\]", lines[0])
    if not match:
        return None
    return [a.strip() for a in match[1].split(",") if a.strip()]


class LeanVerifier:
    """Compile and audit in separate offline sandboxes, using trusted cached imports."""
    def __init__(self, project, memory_mib=8192, dependency_roots=()):
        self.project = Path(project).resolve()
        self.memory_mib = memory_mib
        self.bwrap = shutil.which("bwrap")
        if not self.bwrap or not shutil.which("prlimit"):
            raise RuntimeError("bwrap and prlimit are required; no unsandboxed fallback")
        self.lean = Path(subprocess.check_output(["elan", "which", "lean"], cwd=project, text=True).strip()).resolve()
        self.toolchain = self.lean.parent.parent
        self.version = subprocess.check_output([str(self.lean), "--version"], text=True).strip()
        paths = subprocess.check_output(["lake", "env", "printenv", "LEAN_PATH"], cwd=project, text=True).strip()
        if not (self.project / ".lake").is_dir():
            raise RuntimeError("Build the project and its dependencies with Lake first")
        self.paths = ["/work"]
        self.external = []
        roots = [Path(p).expanduser().resolve() for p in dependency_roots]
        for raw in paths.split(os.pathsep):
            if not raw:
                continue
            p = (self.project / raw).resolve()
            if p.is_relative_to(self.project / ".lake"):
                self.paths.append("/deps/" + str(p.relative_to(self.project)))
            elif p.is_relative_to(self.toolchain):
                self.paths.append("/toolchain/" + str(p.relative_to(self.toolchain)))
            elif p.is_dir() and any(p.is_relative_to(r) for r in roots):
                mount = f"/deps/external-{len(self.external)}"
                self.external.append((str(p), mount))
                self.paths.append(mount)
            else:
                raise RuntimeError(f"Unapproved external LEAN_PATH entry: {p}; approve its exact compiled dependency root with --dependency-root")

    def args(self, work):
        argv = [self.bwrap, "--unshare-all", "--die-with-parent", "--new-session",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--dir", "/home", "--dir", "/etc", "--dir", "/deps"]
        for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache"):
            if Path(path).exists():
                argv += ["--ro-bind", path, path]
        for host, mount in self.external:
            argv += ["--ro-bind", host, mount]
        argv += ["--ro-bind", str(self.project / ".lake"), "/deps/.lake",
                 "--ro-bind", str(self.toolchain), "/toolchain",
                 "--bind", str(work), "/work", "--chdir", "/work",
                 "--setenv", "HOME", "/home", "--setenv", "PATH", "/toolchain/bin:/usr/bin:/bin",
                 "--setenv", "LEAN_PATH", ":".join(self.paths), "--setenv", "LANG", "C.UTF-8",
                 "--", "/usr/bin/prlimit", f"--as={self.memory_mib * 1024**2}",
                 "--fsize=268435456", "--", "/toolchain/bin/lean"]
        return argv

    def check(self, source, theorem, timeout):
        start = time.monotonic()
        # The model cannot write the independent audit program.
        with tempfile.TemporaryDirectory(prefix="axiomproof-compile-") as tmp:
            work = Path(tmp)
            (work / "AxiomProofCandidate.lean").write_text(source, encoding="utf-8")
            code, compile_log = execute(self.args(work) + ["-o", "AxiomProofCandidate.olean", "AxiomProofCandidate.lean"], timeout)
            if code or re.search(r"\berror:", compile_log):
                return None, compile_log
            module = work / "AxiomProofCandidate.olean"
            if not module.is_file() or module.is_symlink():
                return None, compile_log + "\nMissing compiled module"
            with tempfile.TemporaryDirectory(prefix="axiomproof-audit-") as audit:
                target = Path(audit)
                for name in (module.name, module.name + ".private", module.name + ".server"):
                    artifact = work / name
                    if artifact.exists():
                        if artifact.is_symlink() or not artifact.is_file():
                            return None, compile_log + "\nUnsafe module artifact"
                        shutil.copyfile(artifact, target / name)
                (target / "Audit.lean").write_text(f"import AxiomProofCandidate\n#print axioms {theorem}\n", encoding="utf-8")
                left = timeout - (time.monotonic() - start)
                if left <= 0:
                    return None, compile_log + "\nAudit time budget exhausted"
                code, log = execute(self.args(target) + ["Audit.lean"], left)
            return parse_audit(log, code, theorem), compile_log + "\n--- independent audit ---\n" + log


def rank(detail):
    text = detail.lower()
    if "unsolved goals" in text:
        return 0
    if "unknown" in text:
        return 2
    if "unexpected token" in text or "syntax" in text:
        return 3
    return 1


def search(project, task, source, verifier, provider, out, *, candidates, seconds,
           max_tokens, total_tokens, verify_seconds, seed, temperature, knowledge=""):
    start = time.monotonic()
    attempts, seen, repairs = [], set(), {}
    charged = 0
    status = "exhausted"
    def remaining():
        return seconds - (time.monotonic() - start)
    def receipt(final_status):
        row = {"status": final_status, "task": task["id"], "attempts": attempts,
               "charged_tokens": charged, "elapsed_s": round(time.monotonic() - start, 3)}
        write_json(out / "result.json", row)
        return row

    for request in range(candidates):
        if remaining() <= 0 or len(attempts) >= candidates:
            status = "budget_exhausted"
            break
        quota = min(max_tokens, total_tokens - charged)
        if quota <= 0:
            status = "token_budget"
            break
        # First three requests explore, then repair up to two branches per parent.
        viable = [a for a in attempts if a.get("repairable") and repairs.get(a["id"], 0) < 2]
        parent = min(viable, key=lambda a: (repairs.get(a["id"], 0), a["rank"], a["id"]), default=None)
        if request < 3 or request % 5 == 4:
            parent = None
        context = render(source, task, "-- TARGET PROOF BODY HERE")
        prompt = ("Write only the replacement Lean tactic body for the marked hole. "
                  "Keep all definitions, theorem types and imports immutable. No sorry, admit, native_decide, "
                  "new declarations or axioms. Preserve tactic indentation. Use actual imported lemmas.\n"
                  f"Target: {task['theorem']}\nStrategy: {STRATEGIES[request % len(STRATEGIES)]}\n"
                  f"```lean\n{context}```\n")
        if knowledge:
            prompt += "\nReviewed project knowledge (not proof evidence):\n" + knowledge
        if parent:
            repairs[parent["id"]] = repairs.get(parent["id"], 0) + 1
            base = out / f"candidate-{parent['id']:03d}"
            prompt += "\nRepair this previous body:\n" + base.with_suffix(".body").read_text() + "\nLean diagnostic:\n" + base.with_suffix(".log").read_text()[-6000:]
        stem = out / f"request-{request+1:03d}"
        stem.with_suffix(".prompt").write_text(prompt, encoding="utf-8")
        try:
            reply = provider.generate(prompt, max_tokens=quota, timeout=remaining(), seed=seed+request, temperature=temperature)
            write_json(stem.with_suffix(".json"), reply)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            charged += quota
            stem.with_suffix(".error").write_text(type(exc).__name__ + ": model request failed")
            status = "adapter_error"
            break
        tokens = (reply.get("usage") or {}).get("completion_tokens")
        charged += tokens if type(tokens) is int and tokens > 0 else quota
        bodies, errors = extract(reply.get("text"), min(4, candidates - len(attempts)))
        stem.with_suffix(".parse.log").write_text("\n".join(errors))
        for body in bodies:
            if len(attempts) >= candidates or remaining() <= 0:
                break
            if body in seen:
                continue
            seen.add(body)
            idx = len(attempts) + 1
            name = out / f"candidate-{idx:03d}"
            candidate = render(source, task, body)
            name.with_suffix(".body").write_text(body)
            name.with_suffix(".lean").write_text(candidate)
            axioms, detail = verifier.check(candidate, task["theorem"], min(verify_seconds, remaining()))
            name.with_suffix(".log").write_text(detail)
            passed = axioms is not None and set(axioms) <= set(task["allowed_axioms"])
            attempts.append({"id": idx, "parent": parent["id"] if parent else None, "axioms": axioms,
                             "passed": passed, "repairable": axioms is None, "rank": rank(detail)})
            receipt("running")
            print(f"  candidate {idx}: {'VERIFIED' if passed else 'FAILED'}", flush=True)
            if passed:
                # Check that the exact source snapshot remains unchanged.
                load_task(project, task)
                file = task["file"]
                patch = "".join(difflib.unified_diff(source.splitlines(True), candidate.splitlines(True),
                                                    f"a/{file}", f"b/{file}"))
                patch_file = out / "proof.patch"
                patch_file.write_text(patch)
                code, log = execute(["git", "-C", str(project), "apply", "--check", str(patch_file.resolve())], 30)
                if code:
                    patch_file.rename(out / "proof-unchecked.patch")
                    (out / "patch-check.log").write_text(log)
                    return receipt("verified_patch_check_failed")
                return receipt("verified_patch_ready")
    return receipt(status)
