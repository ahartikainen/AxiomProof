"""AxiomProof command-line interface."""
import argparse
from datetime import datetime, timezone
import importlib.metadata
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time

from . import __version__
from .common import digest, read_json, write_json
from .models import discover, selected, open_model, llama_overrides
from .proofs import AXIOMS, LeanVerifier, load_task, make_task, scan, search, verify_with_retry
from .campaign import campaign, plan, prepare_benchmark
from .native import native_run
from .screening import report_campaign, load_test, screening_ids


def positive(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def project_arg(parser):
    parser.add_argument("--project", required=True, type=Path)


def output_arg(parser):
    parser.add_argument("--output", required=True, type=Path)


def new_file(path, data):
    if path.exists():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, data)


def nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return number


def llama_args(parser):
    group = parser.add_argument_group("llama.cpp model overrides")
    group.add_argument("--load-mode", choices=["auto", "none", "mmap", "mlock", "mmap+mlock", "dio"])
    group.add_argument("--lazy-mode", choices=["auto", "on", "off"])
    group.add_argument("--gpu-layers", type=nonnegative, help="GPU layers (0 = CPU only)")
    group.add_argument("--threads", "--llama-threads", type=positive, help="Inference threads, not Lean threads")
    group.add_argument("--context", "--ctx-size", type=positive, help="Model context tokens")
    group.add_argument("--fit", choices=["on", "off"], help="Automatic device memory fitting")
    group.add_argument("--warmup", action=argparse.BooleanOptionalAction, default=None)
    group.add_argument("--repack", action=argparse.BooleanOptionalAction, default=None)



def campaign_args(cp, quick=False):
    project_arg(cp)
    llama_args(cp)
    output_arg(cp)
    cp.add_argument("--queue", required=True, type=Path)
    cp.add_argument("--config", required=True, type=Path)
    selection = cp.add_mutually_exclusive_group(required=True)
    selection.add_argument("--model", action="append", help="Exact model ID; repeat to select more")
    selection.add_argument("--all-models", action="store_true", help="Select every local llama.cpp model in config")
    selection.add_argument("--shortlist", type=Path, help="Model IDs from benchmark-report")
    cp.add_argument("--model-match", help="Case-insensitive ID regex, only with --all-models")
    cp.add_argument("--task-limit", type=positive, help="Limit to first N frozen tasks (for screening)")
    cp.add_argument("--mode", choices=["fallback", "compare"], default="compare" if quick else "fallback")
    cp.add_argument("--resume", action="store_true")
    cp.add_argument("--allow-remote", action="store_true")
    cp.add_argument("--dependency-root", action="append", default=[], type=Path)
    cp.add_argument("--knowledge", type=Path)
    cp.add_argument("--seconds", type=positive, default=28800, help="Wall-clock budget per invocation, including startup")
    cp.add_argument("--task-seconds", type=positive, default=60 if quick else 300)
    cp.add_argument("--candidates", type=positive, default=4 if quick else 16)
    cp.add_argument("--startup-timeout", type=positive, default=600)
    cp.add_argument("--max-tokens", type=positive, default=512 if quick else 1024)
    cp.add_argument("--total-tokens", type=positive, default=2048 if quick else 8192)
    cp.add_argument("--verify-seconds", type=positive, default=90)
    cp.add_argument("--memory-mib", type=positive, default=8192)
    cp.add_argument("--lean-threads", type=positive, default=2)
    cp.add_argument("--seed", type=int, default=42)
    cp.add_argument("--temperature", type=float, default=0.4)

def parser():
    p = argparse.ArgumentParser(prog="axiomproof")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="action", required=True)
    c = sub.add_parser("check", help="Inspect active environment")
    c.add_argument("--project", type=Path)
    c.add_argument("--lean-threads", type=positive, default=2)
    c.add_argument("--dependency-root", action="append", default=[], type=Path)
    d = sub.add_parser("discover", help="Inventory local GGUF files and write model config")
    d.add_argument("--root", required=True, type=Path)
    d.add_argument("--server", default="llama-server")
    d.add_argument("--context", type=positive, default=8192)
    d.add_argument("--quant", help="Optional case-insensitive filename regex, e.g. q4|q6")
    output_arg(d)
    m = sub.add_parser("models", help="Show selectable ids")
    m.add_argument("--config", required=True, type=Path)
    s = sub.add_parser("scan", help="List standalone sorry lines for human review")
    project_arg(s)
    output_arg(s)
    t = sub.add_parser("task", help="Freeze one reviewed Lean proof hole")
    project_arg(t)
    output_arg(t)
    t.add_argument("--file", required=True)
    t.add_argument("--line", required=True, type=positive)
    t.add_argument("--theorem", required=True)
    t.add_argument("--allow-axiom", action="append", choices=sorted(AXIOMS), default=[])
    r = sub.add_parser("run", help="Verified patch search; never change project")
    project_arg(r)
    llama_args(r)
    output_arg(r)
    r.add_argument("--task", required=True, type=Path)
    r.add_argument("--config", required=True, type=Path)
    r.add_argument("--model", required=True, action="append", help="Exact id; repeat for fallback models")
    r.add_argument("--allow-remote", action="store_true")
    r.add_argument("--dependency-root", action="append", default=[], type=Path)
    r.add_argument("--knowledge", type=Path, help="Reviewed UTF-8 project guide, max 32k chars")
    r.add_argument("--candidates", type=positive, default=16)
    r.add_argument("--seconds", type=positive, default=900, help="search seconds per model")
    r.add_argument("--startup-timeout", type=positive, default=300)
    r.add_argument("--max-tokens", type=positive, default=2048)
    r.add_argument("--total-tokens", type=positive, default=16384)
    r.add_argument("--verify-seconds", type=positive, default=90)
    r.add_argument("--memory-mib", type=positive, default=8192)
    r.add_argument("--lean-threads", type=positive, default=2)
    r.add_argument("--seed", type=int, default=42)
    r.add_argument("--temperature", type=float, default=0.4)
    replay = sub.add_parser("replay", help="Verify saved responses without inference")
    project_arg(replay)
    output_arg(replay)
    replay.add_argument("--run", required=True, type=Path, help="Previous AxiomProof run directory")
    replay.add_argument("--candidates", type=positive, default=100)
    replay.add_argument("--seconds", type=positive, default=180, help="Verification seconds per model")
    replay.add_argument("--verify-seconds", type=positive, default=90)
    replay.add_argument("--memory-mib", type=positive, default=8192)
    replay.add_argument("--lean-threads", type=positive, default=2)
    replay.add_argument("--dependency-root", action="append", default=[], type=Path)
    q = sub.add_parser("campaign-plan", help="Freeze a reviewed selection of proof holes")
    project_arg(q)
    output_arg(q)
    q.add_argument("--selection", required=True, type=Path)
    bp = sub.add_parser("benchmark-prepare", help="Create isolated fixture from the existing v0.2 benchmark")
    bp.add_argument("--benchmark", required=True, type=Path)
    bp.add_argument("--levels", type=int, nargs="+", choices=range(1, 7), default=[1, 2, 3, 4, 5, 6])
    output_arg(bp)
    campaign_args(sub.add_parser("campaign", help="Run/resume a model-major frozen proof queue"))
    campaign_args(sub.add_parser("screen", help="Quick comparison of local models on a frozen queue"), quick=True)
    report = sub.add_parser("benchmark-report", help="Summarize campaign coverage, verified proofs and throughput")
    report.add_argument("--run", required=True, type=Path)
    report.add_argument("--output", type=Path, help="New directory for report.json, report.csv, shortlist.json")
    report.add_argument("--top", type=positive, default=8)
    lt = sub.add_parser("load-test", help="Compare model loading modes without Lean proof search")
    lt.add_argument("--config", required=True, type=Path)
    lt.add_argument("--model", required=True, action="append", help="Exact local llama.cpp model IDs")
    lt.add_argument("--load-modes", nargs="+", choices=["auto", "none", "mmap", "mlock", "mmap+mlock", "dio"],
                    default=["auto", "none", "mmap", "dio"])
    lt.add_argument("--startup-timeout", type=positive, default=600)
    lt.add_argument("--generation-timeout", type=positive, default=60)
    lt.add_argument("--max-tokens", type=positive, default=32)
    lt.add_argument("--repetitions", type=positive, default=1)
    output_arg(lt)
    llama_args(lt)
    b = sub.add_parser("benchmark", help="Forward to installed S1.1 benchmark (unchanged)")
    project_arg(b)
    b.add_argument("args", nargs=argparse.REMAINDER)
    n = sub.add_parser("native", help="Plan/run existing AxiomAD native proof batch in isolated clone")
    project_arg(n)
    output_arg(n)
    n.add_argument("--manifest", required=True)
    n.add_argument("--mathlib", required=True)
    n.add_argument("--aeneas", required=True)
    n.add_argument("--nightly", required=True)
    n.add_argument("--seconds", type=positive, default=14400)
    n.add_argument("--memory-mib", type=positive, default=8192)
    n.add_argument("--execute", action="store_true", help="Run the trusted native batch, not just plan")
    return p


def check(args):
    print(f"Python: {sys.executable}\nVIRTUAL_ENV: {os.environ.get('VIRTUAL_ENV', '(not active)')}")
    for tool in ("git", "lean", "lake", "elan", "bwrap", "prlimit", "llama-server", "rustc", "cargo",
                 "charon", "aeneas", "cargo-kani", "verus", "lean-lsp-mcp"):
        print(f"{tool}: {shutil.which(tool) or 'MISSING'}")
    try:
        version = importlib.metadata.version("lean-lsp-mcp")
    except importlib.metadata.PackageNotFoundError:
        version = "not installed (optional)"
    print(f"lean-lsp-mcp package: {version}")
    if args.project:
        verifier = LeanVerifier(args.project, dependency_roots=args.dependency_root, threads=args.lean_threads)
        axioms, detail, _, _ = verify_with_retry(verifier, "theorem axiomproof_probe : True := True.intro\n", "axiomproof_probe", 90)
        print(verifier.version)
        if axioms != []:
            print("Isolated compile/audit: FAILED\n" + detail)
            return 1
        print("Isolated compile/audit: PASS")
    return 0


def check_baseline(project, task, source, out, args):
    verifier = LeanVerifier(project, args.memory_mib, args.dependency_root, args.lean_threads)
    axioms, detail, kind, checks = verify_with_retry(verifier, source, task["theorem"], args.verify_seconds)
    (out / "baseline.log").write_text(detail)
    write_json(out / "baseline.json", {"axioms": axioms, "lean": verifier.version, "kind": kind, "verification_checks": checks})
    if axioms is None or "sorryAx" not in axioms or not set(axioms) - {"sorryAx"} <= set(task["allowed_axioms"]):
        raise RuntimeError("Baseline target must compile, depend on sorryAx, and have no other unapproved axioms; see baseline.log")
    return verifier


def run(args):
    project, out = args.project.resolve(), args.output.resolve()
    if out.is_relative_to(project):
        raise ValueError("Output must be outside the original checkout")
    if not 0 <= args.temperature <= 2 or not 1 <= args.candidates <= 100:
        raise ValueError("Temperature must be in [0,2], candidates in [1,100]")
    task = read_json(args.task)
    source = load_task(project, task)
    if len(source) > 160_000:
        raise ValueError("Source file too large for v0.1; select a smaller reviewed proof module")
    specs = selected(read_json(args.config), args.model, args)
    knowledge = args.knowledge.read_text() if args.knowledge else ""
    if len(knowledge) > 32_000:
        raise ValueError("Knowledge file must be at most 32,000 characters")
    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    write_json(out / "task.json", task)
    write_json(out / "settings.json", {
        "config_sha256": digest(args.config.read_bytes()), "model_ids": args.model,
        "llama_overrides": llama_overrides(args),
        "knowledge_sha256": digest(knowledge.encode()), "seed": args.seed,
        "temperature": args.temperature, "max_tokens": args.max_tokens,
        "total_tokens": args.total_tokens, "candidates": args.candidates,
        "seconds_per_model": args.seconds, "verify_seconds": args.verify_seconds,
        "startup_timeout": args.startup_timeout, "memory_mib": args.memory_mib,
        "lean_threads": args.lean_threads, "allow_remote": args.allow_remote, "dependency_roots": [str(p) for p in args.dependency_root],
    })
    verifier = check_baseline(project, task, source, out, args)
    results = []
    summary = {"task": task["id"], "commit": task["commit"], "models": results,
               "created": datetime.now(timezone.utc).isoformat(), "mode": "patch_only"}
    # No model starts until the frozen baseline passes.
    for index, spec in enumerate(specs, 1):
        dest = out / f"model-{index:03d}"
        dest.mkdir()
        print(f"[{index}/{len(specs)}] {spec['id']}", flush=True)
        started = time.monotonic()
        try:
            with open_model(spec, dest, args.startup_timeout, args.allow_remote) as provider:
                elapsed = time.monotonic() - started
                print(f"  model ready in {elapsed:.1f}s", flush=True)
                row = search(project, task, source, verifier, provider, dest,
                             candidates=args.candidates, seconds=args.seconds, max_tokens=args.max_tokens,
                             total_tokens=args.total_tokens, verify_seconds=args.verify_seconds,
                             seed=args.seed, temperature=args.temperature, knowledge=knowledge)
                row["startup_s"] = round(elapsed, 3)
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            row = {"status": "blocked", "error_type": type(exc).__name__}
            # Endpoint credentials and raw HTTP errors are deliberately not echoed.
        row.update(model=spec["id"], backend=spec["backend"], directory=dest.name)
        if spec["backend"] == "llama.cpp" and Path(spec["file"]).is_file():
            stat = Path(spec["file"]).stat()
            row["model_file"] = spec["file"]
            row["model_size_bytes"] = stat.st_size
            row["model_mtime_ns"] = stat.st_mtime_ns
        results.append(row)
        write_json(out / "summary.json", summary)
        if row["status"] == "verified_patch_ready":
            print(f"Verified proof patch: {dest / 'proof.patch'}")
            return 0
    print(f"No verified patch. Results: {out}")
    return 1


def replay_run(args):
    project, previous, out = args.project.resolve(), args.run.resolve(), args.output.resolve()
    if out.is_relative_to(project) or out.is_relative_to(previous):
        raise ValueError("Replay output must be outside the original checkout and run")
    if not 1 <= args.candidates <= 100:
        raise ValueError("Candidates must be in [1,100]")
    task = read_json(previous / "task.json")
    source = load_task(project, task)
    # Only read the documented response file format; never load model config or start a model.
    directories = sorted(p for p in previous.iterdir() if p.is_dir() and not p.is_symlink()
                         and re.fullmatch(r"model-[0-9]+", p.name))
    batches = []
    for directory in directories:
        paths = sorted(p for p in directory.iterdir() if p.is_file() and not p.is_symlink()
                       and re.fullmatch(r"request-[0-9]+\.json", p.name))
        if paths:
            batches.append((directory, paths))
    if not batches:
        raise ValueError("No saved request-NNN.json responses found")
    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    write_json(out / "task.json", task)
    write_json(out / "settings.json", {"source_run": str(previous), "mode": "replay",
               "candidates": args.candidates, "seconds_per_model": args.seconds,
               "verify_seconds": args.verify_seconds, "memory_mib": args.memory_mib,
               "lean_threads": args.lean_threads, "dependency_roots": [str(p) for p in args.dependency_root]})
    verifier = check_baseline(project, task, source, out, args)
    results = []
    summary = {"task": task["id"], "commit": task["commit"], "models": results,
               "created": datetime.now(timezone.utc).isoformat(), "mode": "replay",
               "source_run": str(previous)}
    for directory, paths in batches:
        dest = out / directory.name
        dest.mkdir()
        print(f"Replaying {directory.name}: {len(paths)} saved responses", flush=True)
        row = search(project, task, source, verifier, None, dest,
                     candidates=args.candidates, seconds=args.seconds, max_tokens=0,
                     total_tokens=0, verify_seconds=args.verify_seconds,
                     seed=0, temperature=0, replay_paths=paths)
        row.update(directory=dest.name, source_directory=str(directory), backend="replay")
        results.append(row)
        write_json(out / "summary.json", summary)
        if row["status"] == "verified_patch_ready":
            print(f"Verified proof patch: {dest / 'proof.patch'}")
            return 0
    print(f"No verified patch from saved responses. Results: {out}")
    return 1


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.action == "check":
            return check(args)
        if args.action == "discover":
            config = discover(args.root, args.server, args.context, args.quant)
            new_file(args.output, config)
            for m in config["models"]:
                print(f"{m['id']}  {m['size_bytes']/1024**3:.2f} GiB  ({m['shards']} shard(s))")
            print(f"{len(config['models'])} selectable models; {len(config['skipped'])} skipped. Headers/shards only, not full tensor integrity.")
            return 0
        if args.action == "models":
            for m in read_json(args.config)["models"]:
                print(f"{m['id']}\t{m['backend']}")
            return 0
        if args.action == "scan":
            rows = scan(args.project)
            new_file(args.output, rows)
            print(f"{len(rows)} possible holes; review manually: {args.output}")
            return 0
        if args.action == "task":
            new_file(args.output, make_task(args.project, args.file, args.line, args.theorem, args.allow_axiom))
            print(f"Frozen task: {args.output}")
            return 0
        if args.action == "run":
            return run(args)
        if args.action == "replay":
            return replay_run(args)
        if args.action == "campaign-plan":
            new_file(args.output, plan(args.project, read_json(args.selection)))
            print(f"Frozen campaign queue: {args.output}")
            return 0
        if args.action == "benchmark-prepare":
            return prepare_benchmark(args.benchmark, args.output, args.levels)
        if args.action in ("campaign", "screen"):
            args.model = screening_ids(read_json(args.config), args)
            return campaign(args)
        if args.action == "benchmark-report":
            return report_campaign(args)
        if args.action == "load-test":
            return load_test(args)
        if args.action == "benchmark":
            forwarded = args.args[1:] if args.args and args.args[0] == "--" else args.args
            return subprocess.call([sys.executable, "-m", "runner.proof_generator", *forwarded], cwd=args.project)
        if args.action == "native":
            return native_run(args.project, args.manifest, args.output, args.mathlib, args.aeneas,
                              args.nightly, args.seconds, args.memory_mib, args.execute)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted; existing evidence retained.", file=sys.stderr)
        return 130
    return 2
