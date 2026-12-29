"""Delegate native verification to the project's trusted, pinned proof runner.

The LLM does not execute Rust, change manifests or choose verification commands.
"""
from pathlib import Path
import os
import shutil
import sys

from .common import digest, execute, git, rooted, write_json
from .proofs import clean_snapshot


def native_run(project, manifest, output, mathlib, aeneas, nightly,
               seconds, memory_mib, run=False):
    project, output = Path(project).resolve(), Path(output).resolve()
    if output.is_relative_to(project):
        raise ValueError("Native output must be outside the original checkout")
    commit = clean_snapshot(project)
    manifest_path = rooted(project, manifest)
    runner = rooted(project, "scripts/proof_batch.py")
    for item in (manifest_path, runner):
        if not item.is_file() or git(project, "show", f"HEAD:{item.relative_to(project)}") != item.read_bytes():
            raise ValueError(f"Native runner and manifest must be committed: {item}")
    roots = {name: str(Path(value).expanduser().resolve()) for name, value in
             (("mathlib", mathlib), ("aeneas", aeneas), ("nightly", nightly))}
    if not all(Path(p).is_dir() for p in roots.values()):
        raise ValueError("Missing pinned Mathlib, Aeneas or nightly installation directory")
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    clone = output / "checkout"
    env = dict(os.environ, CARGO_NET_OFFLINE="true")
    env.pop("GIT_CONFIG_COUNT", None)
    if (project / "lean-toolchain").is_file():
        env["ELAN_TOOLCHAIN"] = (project / "lean-toolchain").read_text().strip()
    receipt = {"commit": commit, "manifest": manifest, "manifest_sha256": digest(manifest_path.read_bytes()),
               "runner_sha256": digest(runner.read_bytes()), "roots": roots, "native_certified": False}
    write_json(output / "native.json", receipt)
    for name, cmd in (
        ("clone", ["git", "clone", "--no-hardlinks", "--no-checkout", str(project), str(clone)]),
        ("checkout", ["git", "-C", str(clone), "checkout", "--detach", commit]),
    ):
        code, log = execute(cmd, 300, env=env)
        (output / (name + ".log")).write_text(log)
        if code:
            raise RuntimeError(f"Native isolated {name} failed; see {output}")
    plan = output / "proof-plan.json"
    commands = [
        ("plan", [sys.executable, "scripts/proof_batch.py", "plan", "--manifest", manifest,
                  "--shards", "1", "--output", str(plan)], 300),
    ]
    if run:
        commands.append(("run", [sys.executable, "scripts/proof_batch.py", "run", "--plan", str(plan),
                         "--shard", "0", "--output", str(output / "results"), "--scratch", str(output / "scratch"),
                         "--mathlib", roots["mathlib"], "--aeneas", roots["aeneas"], "--nightly", roots["nightly"],
                         "--memory-mib", str(memory_mib), "--budget-seconds", str(seconds)], seconds + 300))
    for stage, argv, timeout in commands:
        code, log = execute(argv, timeout, cwd=clone, env=env)
        (output / (stage + ".log")).write_text(log)
        receipt.update(stage=stage, exit_code=code, status="runner_failed" if code else "runner_completed")
        write_json(output / "native.json", receipt)
        if code:
            return 1
    # Native runner exit status is not a substitute for its theorem-level evidence.
    print(f"Native {receipt['stage']} completed. Review project receipts in {output}; not an L4 certification.")
    return 0
