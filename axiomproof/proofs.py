"""Frozen proof tasks, sandboxed verification, and bounded search."""
import difflib
import json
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


def frozen_header(source, task):
    """Recognize a declaration only when the reviewed hole starts its tactic body.

    Do not guess headers for holes buried inside an already-started proof.
    The returned text is used solely to discard echoed headers, never as Lean input.
    """
    prefix = "\n".join(source.splitlines()[:task["line"] - 1]).rstrip()
    matches = list(re.finditer(r"^[ ]*(?:theorem|lemma) +(" + NAME.pattern + r")(?=[ \n(:{])",
                              prefix, re.M))
    if not matches:
        return None
    match = matches[-1]
    if match[1] not in (task["theorem"], task["theorem"].rsplit(".", 1)[-1]):
        return None
    header = prefix[match.start():].strip()
    if not re.search(r":=\s*by$", header) or len(header) > 16000:
        return None
    # A preceding tactic script or intervening declaration is not a header.
    if len(re.findall(r":=\s*by\b", header)) != 1:
        return None
    return header


def discard_echo(block, header):
    """Discard only an exact frozen declaration, allowing whitespace variation."""
    if not re.match(r"^(?:theorem|lemma)\b", block):
        return block
    if not header:
        raise ValueError("Declaration echo not supported for this proof hole")
    # Match whitespace runs, not Lean syntax or logical equivalence.
    pattern = r"[ \n]+".join(re.escape(part) for part in header.split())
    match = re.match(pattern + r"(?=[ \n]|$)", block)
    if not match:
        raise ValueError("Repeated declaration does not match frozen theorem header")
    rest = block[match.end():]
    if rest.startswith("\n") or rest.lstrip(" ").startswith("\n"):
        return textwrap.dedent(rest.lstrip(" ")).strip("\n ")
    if "\n" in rest:
        raise ValueError("Repeated declaration has ambiguous inline proof indentation")
    return rest.strip()


def extract(raw, limit, header=None):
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
            body = discard_echo(body, header)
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
    def __init__(self, project, memory_mib=8192, dependency_roots=(), threads=2):
        self.project = Path(project).resolve()
        self.memory_mib = memory_mib
        self.threads = threads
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
        lake_root = (self.project / ".lake").resolve()
        if lake_root != self.project / ".lake" and not any(lake_root.is_relative_to(r) for r in roots):
            raise RuntimeError("External .lake cache requires explicit --dependency-root approval")
        for raw in paths.split(os.pathsep):
            if not raw:
                continue
            p = (self.project / raw).resolve()
            if p.is_relative_to(lake_root):
                self.paths.append("/deps/.lake/" + str(p.relative_to(lake_root)))
            elif p.is_relative_to(self.toolchain):
                self.paths.append("/toolchain/" + str(p.relative_to(self.toolchain)))
            elif any(p.is_relative_to(r) for r in roots):
                # Lake lists build directories even for packages with no compiled modules.
                # A missing search directory contributes no imports and cannot be mounted.
                if not p.exists():
                    continue
                if not p.is_dir():
                    raise RuntimeError(f"Approved LEAN_PATH entry is not a directory: {p}")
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
                 "--setenv", "LEAN_NUM_THREADS", str(self.threads),
                 "--setenv", "LEAN_PATH", ":".join(self.paths), "--setenv", "LANG", "C.UTF-8",
                 "--", "/usr/bin/prlimit", f"--as={self.memory_mib * 1024**2}",
                 "--fsize=268435456", "--", "/toolchain/bin/lean", f"--threads={self.threads}"]
        return argv

    def check(self, source, theorem, timeout):
        start = time.monotonic()
        # The model cannot write the independent audit program.
        with tempfile.TemporaryDirectory(prefix="axiomproof-compile-") as tmp:
            work = Path(tmp)
            (work / "AxiomProofCandidate.lean").write_text(source, encoding="utf-8")
            code, compile_log = execute(self.args(work) + ["-o", "AxiomProofCandidate.olean", "AxiomProofCandidate.lean"], timeout)
            if code or re.search(r"\berror:", compile_log):
                return None, compile_log + ("\nVerification process timed out" if code == 124 else "")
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
            return parse_audit(log, code, theorem), compile_log + "\n--- independent audit ---\n" + log + ("\nVerification process timed out" if code == 124 else "")


def verification_kind(axioms, detail):
    if axioms is not None:
        return "audited"
    lower = detail.lower()
    if any(x in lower for x in ("failed to create thread", "resource temporarily unavailable",
                               "out of memory", "std::bad_alloc", "cannot allocate memory",
                               "bwrap:", "prlimit:", "permission denied")):
        return "resource_failure"
    if "verification process timed out" in lower or "audit time budget exhausted" in lower:
        return "verification_timeout"
    return "lean_failure"


def verify_with_retry(verifier, source, theorem, timeout):
    """Retry infrastructure resource failures once, sharing the same time budget."""
    start = time.monotonic()
    axioms, detail = verifier.check(source, theorem, timeout)
    kind = verification_kind(axioms, detail)
    checks = 1
    left = timeout - (time.monotonic() - start)
    if kind == "resource_failure" and left > 0.1:
        axioms, second = verifier.check(source, theorem, left)
        kind = verification_kind(axioms, second)
        detail = detail + "\n--- resource retry ---\n" + second
        checks = 2
    return axioms, detail, kind, checks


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
           max_tokens, total_tokens, verify_seconds, seed, temperature, knowledge="",
           replay_paths=None):
    start = time.monotonic()
    attempts, seen, repairs = [], set(), {}
    charged = 0
    parse_rejections = 0
    request_count = 0
    generation_s = verification_s = 0.0
    reported_completion_tokens = reported_prompt_tokens = 0
    usage_requests = 0
    duplicate_bodies = 0
    replay = replay_paths is not None
    header = frozen_header(source, task)
    last_parse_error = None
    status = "exhausted"
    def remaining():
        return seconds - (time.monotonic() - start)
    def receipt(final_status):
        row = {"status": final_status, "task": task["id"], "attempts": attempts,
               "charged_tokens": charged, "elapsed_s": round(time.monotonic() - start, 3),
               "requests": request_count, "parse_rejections": parse_rejections,
               "generation_s": round(generation_s, 3), "verification_s": round(verification_s, 3),
               "reported_completion_tokens": reported_completion_tokens,
               "reported_prompt_tokens": reported_prompt_tokens, "usage_requests": usage_requests,
               "duplicate_bodies": duplicate_bodies,
               "replay": replay}
        write_json(out / "result.json", row)
        return row

    for request in range(min(candidates, len(replay_paths)) if replay else candidates):
        if len(attempts) >= candidates:
            break
        if remaining() <= 0:
            status = "budget_exhausted"
            break
        if replay:
            parent = None
            previous = replay_paths[request]
            stem = out / f"request-{request+1:03d}"
            request_count += 1
            print(f"  replay {previous.name}", flush=True)
            try:
                if previous.stat().st_size > 4 * 1024**2:
                    raise ValueError("Saved response too large")
                raw = previous.read_bytes()
                reply = json.loads(raw)
                if not isinstance(reply, dict):
                    raise ValueError("Saved response is not a JSON object")
                write_json(stem.with_suffix(".json"), reply)
                write_json(stem.with_suffix(".source.json"), {
                    "source": str(previous), "sha256": digest(raw)})
            except (OSError, ValueError, TypeError) as exc:
                stem.with_suffix(".error").write_text(type(exc).__name__ + ": cannot read saved response")
                parse_rejections += 1
                continue
        else:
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
            if last_parse_error:
                prompt += "\nYour previous response was rejected by the parser: " + last_parse_error + ". Return only the tactic body."
            if knowledge:
                prompt += "\nReviewed project knowledge (not proof evidence):\n" + knowledge
            if parent:
                repairs[parent["id"]] = repairs.get(parent["id"], 0) + 1
                base = out / f"candidate-{parent['id']:03d}"
                prompt += "\nRepair this previous body:\n" + base.with_suffix(".body").read_text() + "\nLean diagnostic:\n" + base.with_suffix(".log").read_text()[-6000:]
            stem = out / f"request-{request+1:03d}"
            stem.with_suffix(".prompt").write_text(prompt, encoding="utf-8")
            request_count += 1
            print(f"  request {request+1}/{candidates}: generating (up to {quota} tokens)", flush=True)
            gen_start = time.monotonic()
            try:
                reply = provider.generate(prompt, max_tokens=quota, timeout=remaining(), seed=seed+request, temperature=temperature)
                write_json(stem.with_suffix(".json"), reply)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                charged += quota
                stem.with_suffix(".error").write_text(type(exc).__name__ + ": model request failed")
                # A request that consumes the task deadline is a budget outcome,
                # not an incompatible model; let the campaign continue to the next task.
                status = "budget_exhausted" if remaining() <= 0 else "adapter_error"
                break
            finally:
                generation_s += time.monotonic() - gen_start
            usage = reply.get("usage") or {}
            tokens = usage.get("completion_tokens")
            if type(tokens) is int and tokens >= 0:
                reported_completion_tokens += tokens
                usage_requests += 1
            prompt_tokens = usage.get("prompt_tokens")
            if type(prompt_tokens) is int and prompt_tokens >= 0:
                reported_prompt_tokens += prompt_tokens
            charged += tokens if type(tokens) is int and tokens > 0 else quota
        bodies, errors = extract(reply.get("text"), min(4, candidates - len(attempts)), header)
        stem.with_suffix(".parse.log").write_text("\n".join(errors) + ("\n" if errors else ""))
        if not bodies:
            parse_rejections += 1
            last_parse_error = errors[0] if errors else "No candidate body"
            print(f"  request {request+1}: FORMAT_REJECTED ({last_parse_error})", flush=True)
        else:
            last_parse_error = None
        for body in bodies:
            if len(attempts) >= candidates or remaining() <= 0:
                break
            if body in seen:
                duplicate_bodies += 1
                continue
            seen.add(body)
            idx = len(attempts) + 1
            name = out / f"candidate-{idx:03d}"
            candidate = render(source, task, body)
            name.with_suffix(".body").write_text(body)
            name.with_suffix(".lean").write_text(candidate)
            verify_start = time.monotonic()
            axioms, detail, kind, checks = verify_with_retry(verifier, candidate, task["theorem"], min(verify_seconds, remaining()))
            verification_s += time.monotonic() - verify_start
            name.with_suffix(".log").write_text(detail)
            passed = axioms is not None and set(axioms) <= set(task["allowed_axioms"])
            attempts.append({"id": idx, "request": request_count, "parent": parent["id"] if parent else None, "axioms": axioms,
                             "passed": passed, "repairable": kind == "lean_failure", "rank": rank(detail),
                             "verification_kind": kind, "verification_checks": checks})
            receipt("running")
            print(f"  candidate {idx}: {'VERIFIED' if passed else 'FAILED'}", flush=True)
            if kind in ("resource_failure", "verification_timeout"):
                if kind == "verification_timeout" and remaining() <= 0:
                    return receipt("budget_exhausted")
                return receipt(kind)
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
    if status == "exhausted" and remaining() <= 0 and len(attempts) < candidates:
        status = "budget_exhausted"
    if status == "exhausted" and not attempts and parse_rejections:
        status = "format_exhausted"
    return receipt(status)
