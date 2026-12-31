"""Resumable model-major proof campaigns. Never edit the original checkout."""
from datetime import datetime, timezone
from pathlib import Path
import fcntl
import re
import shutil
import subprocess
import time

from . import __version__
from .common import digest, read_json, write_json
from .models import open_model, selected, llama_overrides
from .proofs import AXIOMS, LeanVerifier, load_task, make_task, search, verify_with_retry

COMPLETE = {"verified_patch_ready", "exhausted", "format_exhausted", "token_budget", "baseline_rejected", "task_budget_exhausted"}


def now():
    return datetime.now(timezone.utc).isoformat()


def plan(project, selection):
    if selection.get("schema") != 1 or not isinstance(selection.get("tasks"), list) or not selection["tasks"]:
        raise ValueError("Selection must contain schema=1 and a nonempty tasks list")
    tasks = [make_task(project, row["file"], row["line"], row["theorem"],
                       row.get("allowed_axioms", []), row.get("id")) for row in selection["tasks"]]
    validate_queue(tasks)
    return {"schema": 1, "tasks": tasks}


def validate_queue(tasks):
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Queue must be nonempty")
    if len({t["id"] for t in tasks}) != len(tasks) or len({(t["file"], t["line"]) for t in tasks}) != len(tasks):
        raise ValueError("Queue has duplicate task IDs or proof holes")
    if len({t["commit"] for t in tasks}) != 1:
        raise ValueError("Queue must refer to one commit")


def model_identity(spec):
    """Stable fingerprint of local model shards (metadata, not a full tensor hash)."""
    result = {"id": spec["id"], "backend": spec["backend"]}
    if spec["backend"] == "llama.cpp":
        path = Path(spec["file"])
        match = re.search(r"-00001-of-(\d{5})\.gguf$", path.name)
        parts = [path.with_name(path.name.replace("-00001-of-", f"-{i:05d}-of-"))
                 for i in range(1, int(match[1]) + 1)] if match and 1 <= int(match[1]) <= 1000 else [path]
        result["files"] = []
        for p in parts:
            try:
                info = p.stat()
                result["files"].append({"path": str(p.resolve()), "size": info.st_size,
                                        "mtime_ns": info.st_mtime_ns})
            except OSError:
                result["files"].append({"path": str(p.resolve()), "missing_or_unreadable": True})
        server = shutil.which(spec["server"])
        if server:
            p = Path(server).resolve()
            result["server"] = {"path": str(p), "size": p.stat().st_size, "mtime_ns": p.stat().st_mtime_ns}
    return result


def next_dir(parent, prefix):
    parent.mkdir(parents=True, exist_ok=True)
    index = 1
    while (parent / f"{prefix}-{index:03d}").exists():
        index += 1
    out = parent / f"{prefix}-{index:03d}"
    out.mkdir()
    return out


def campaign(args):
    project, out = args.project.resolve(), args.output.resolve()
    if out.is_relative_to(project):
        raise ValueError("Campaign output must be outside the original checkout")
    if not 0 <= args.temperature <= 2 or not 1 <= args.candidates <= 100:
        raise ValueError("Temperature must be in [0,2], candidates in [1,100]")
    queue = read_json(args.queue)
    if queue.get("schema") != 1:
        raise ValueError("Unsupported queue schema")
    tasks = queue["tasks"]
    validate_queue(tasks)
    limit = getattr(args, "task_limit", None)
    if limit is not None:
        tasks = tasks[:limit]
    sources = [load_task(project, task) for task in tasks]
    if any(len(s) > 160_000 for s in sources):
        raise ValueError("Source file too large; select smaller reviewed modules")
    specs = selected(read_json(args.config), args.model, args)
    knowledge = args.knowledge.read_text() if args.knowledge else ""
    if len(knowledge) > 32_000:
        raise ValueError("Knowledge file must be at most 32,000 characters")
    settings = {
        "version": __version__, "project": str(project),
        "commit": tasks[0]["commit"], "queue_sha256": digest(args.queue.read_bytes()),
        "config_sha256": digest(args.config.read_bytes()),
        "models": [model_identity(s) for s in specs], "mode": args.mode,
        "knowledge_sha256": digest(knowledge.encode()), "task_seconds": args.task_seconds,
        "candidates": args.candidates, "max_tokens": args.max_tokens, "total_tokens": args.total_tokens,
        "verify_seconds": args.verify_seconds, "startup_timeout": args.startup_timeout,
        "memory_mib": args.memory_mib, "lean_threads": args.lean_threads, "seed": args.seed,
        "temperature": args.temperature, "allow_remote": args.allow_remote,
        "dependency_roots": [str(p.resolve()) for p in args.dependency_root],
    }
    if limit is not None:
        settings["task_limit"] = limit
    overrides = llama_overrides(args)
    if overrides:
        settings["llama_overrides"] = overrides
    out.mkdir(parents=True, mode=0o700, exist_ok=args.resume)
    # OS lock is released even after an interrupt or crash.
    with (out / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Campaign is already running")
        state_path = out / "campaign.json"
        if args.resume:
            state = read_json(state_path)
            if state["settings"] != settings:
                raise ValueError("Campaign settings or frozen inputs changed; use a new output directory")
        else:
            state = {"schema": 1, "settings": settings, "created": now(), "pairs": {},
                     "baselines": {}, "sessions": []}
            write_json(out / "queue.json", {**queue, "tasks": tasks})
            write_json(state_path, state)
        start = time.monotonic()
        session = {"started": now(), "seconds": args.seconds, "status": "running", "loads": []}
        state["sessions"].append(session)

        def remaining():
            return args.seconds - (time.monotonic() - start)

        def solved(ti):
            return any(state["pairs"].get(f"{mi}:{ti}", {}).get("status") == "verified_patch_ready"
                       for mi in range(1, len(specs) + 1))

        def pending(mi, ti):
            return (state["baselines"].get(str(ti), {}).get("status") != "baseline_rejected"
                    and state["pairs"].get(f"{mi}:{ti}", {}).get("status") not in COMPLETE
                    and not (args.mode == "fallback" and solved(ti)))

        def checkpoint():
            write_json(state_path, state)
            rows = []
            for ti, task in enumerate(tasks, 1):
                for mi, spec in enumerate(specs, 1):
                    pair = state["pairs"].get(f"{mi}:{ti}", {})
                    base = state["baselines"].get(str(ti), {})
                    status = pair.get("status", "pending")
                    if base.get("status") == "baseline_rejected":
                        status = "baseline_rejected"
                    elif not pair and base.get("status") in ("resource_failure", "verification_timeout"):
                        status = base["status"]
                    elif status == "pending" and args.mode == "fallback" and solved(ti):
                        status = "skipped_solved"
                    rows.append({"task": task["id"], "model": spec["id"], **pair, "status": status})
            write_json(out / "summary.json", {
                "mode": args.mode, "tasks": len(tasks), "models": len(specs),
                "verified_tasks": sum(solved(ti) for ti in range(1, len(tasks) + 1)),
                "verified_pairs": sum(r["status"] == "verified_patch_ready" for r in rows),
                "rows": rows, "sessions": state["sessions"],
            })

        checkpoint()
        try:
            verifier = LeanVerifier(project, args.memory_mib, args.dependency_root, args.lean_threads)
            if state.get("lean") and state["lean"] != verifier.version:
                raise ValueError("Lean version changed since previous session")
            state["lean"] = verifier.version
            # Verify untrusted holes before allocating a model. Baseline receipts survive resume.
            for ti, (task, source) in enumerate(zip(tasks, sources), 1):
                if remaining() <= 0:
                    break
                if state["baselines"].get(str(ti), {}).get("status") in ("ready", "baseline_rejected"):
                    continue
                dest = next_dir(out / "baselines" / f"task-{ti:03d}", "attempt")
                axioms, detail, kind, checks = verify_with_retry(
                    verifier, source, task["theorem"], min(args.verify_seconds, remaining()))
                (dest / "baseline.log").write_text(detail)
                valid = axioms is not None and "sorryAx" in axioms and set(axioms) - {"sorryAx"} <= set(task["allowed_axioms"])
                status = "ready" if valid else (kind if kind in ("resource_failure", "verification_timeout") else "baseline_rejected")
                state["baselines"][str(ti)] = {"status": status, "axioms": axioms,
                    "directory": str(dest.relative_to(out)), "verification_checks": checks}
                write_json(dest / "baseline.json", state["baselines"][str(ti)])
                print(f"Baseline {ti}/{len(tasks)} {task['id']}: {status}", flush=True)
                checkpoint()

            for mi, spec in enumerate(specs, 1):
                if remaining() <= 0:
                    break
                eligible = [ti for ti in range(1, len(tasks) + 1)
                            if pending(mi, ti) and state["baselines"].get(str(ti), {}).get("status") == "ready"]
                if not eligible:
                    continue
                model_dir = out / f"model-{mi:03d}"
                load_dir = next_dir(model_dir, "load")
                if remaining() <= 0:
                    break
                load = {"model": spec["id"], "directory": str(load_dir.relative_to(out)), "status": "loading"}
                session["loads"].append(load)
                checkpoint()
                print(f"Model {mi}/{len(specs)} {spec['id']}: {len(eligible)} tasks", flush=True)
                started = time.monotonic()
                try:
                    with open_model(spec, load_dir, min(args.startup_timeout, remaining()), args.allow_remote) as provider:
                        load.update(status="ready", startup_s=round(time.monotonic() - started, 3))
                        checkpoint()
                        for ti in eligible:
                            if remaining() <= 0:
                                break
                            task, source = tasks[ti-1], sources[ti-1]
                            # Recheck source immediately before submitting to the model.
                            load_task(project, task)
                            dest = next_dir(model_dir / f"task-{ti:03d}", "attempt")
                            key = f"{mi}:{ti}"
                            state["pairs"][key] = {"status": "running", "directory": str(dest.relative_to(out))}
                            checkpoint()
                            print(f"  task {ti}/{len(tasks)}: {task['id']}", flush=True)
                            task_budget = min(args.task_seconds, remaining())
                            row = search(project, task, source, verifier, provider, dest,
                                         candidates=args.candidates, seconds=task_budget, max_tokens=args.max_tokens,
                                         total_tokens=args.total_tokens, verify_seconds=args.verify_seconds,
                                         seed=args.seed, temperature=args.temperature, knowledge=knowledge)
                            # Task-budget exhaustion is finished; a cutoff by the campaign deadline is retryable.
                            if row["status"] == "budget_exhausted" and task_budget >= args.task_seconds:
                                row["status"] = "task_budget_exhausted"
                            if row["status"] == "adapter_error":
                                load["status"] = "adapter_error"
                            state["pairs"][key] = {**row, "directory": str(dest.relative_to(out))}
                            checkpoint()
                            if row["status"] in ("resource_failure", "adapter_error"):
                                break
                        if load["status"] == "ready":
                            load["status"] = "closed"
                except (OSError, RuntimeError, ValueError, KeyError) as exc:
                    load.update(status="blocked", error_type=type(exc).__name__)
                    for task in tasks:
                        load_task(project, task)
                finally:
                    load["elapsed_s"] = round(time.monotonic() - started, 3)
                    checkpoint()
            session["status"] = "complete" if not any(pending(mi, ti) for mi in range(1, len(specs)+1)
                                      for ti in range(1, len(tasks)+1)) else "paused"
        except KeyboardInterrupt:
            session["status"] = "interrupted"
            raise
        except BaseException:
            session["status"] = "error"
            raise
        finally:
            session["elapsed_s"] = round(time.monotonic() - start, 3)
            session["finished"] = now()
            checkpoint()
        print(f"Campaign {session['status']}: {sum(solved(i) for i in range(1, len(tasks)+1))}/{len(tasks)} verified. {out}", flush=True)
        return 0 if session["status"] == "complete" else 1


BENCHMARK_IMPORTS = (
    "import Mathlib.Analysis.SpecialFunctions.ExpDeriv\n"
    "import Mathlib.Tactic.Ring\nimport Mathlib.Tactic.Linarith\n"
    "import Mathlib.Tactic.FieldSimp\nopen scoped BigOperators\n"
    "noncomputable section\n\n"
)


def prepare_benchmark(benchmark, out, levels):
    """Reuse the reviewed v0.2 catalog and existing Lake cache in a new Git fixture."""
    benchmark, out = benchmark.resolve(), out.resolve()
    if out.is_relative_to(benchmark):
        raise ValueError("Benchmark fixture must be outside the existing benchmark")
    catalog = read_json(benchmark / "benchmark/tasks.json")
    rows = [r for r in catalog if r["level"] in levels]
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Empty or duplicate benchmark selection")
    if not (benchmark / ".lake" / "packages").is_dir():
        raise ValueError("Build/cache the existing benchmark first")
    out.mkdir(parents=True, exist_ok=False)
    project = out / "project"
    project.mkdir()
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json"):
        shutil.copyfile(benchmark / name, project / name)
    (project / ".gitignore").write_text(".lake/\n")
    (project / ".lake").mkdir()
    (project / ".lake" / "packages").symlink_to(
        (benchmark / ".lake" / "packages").resolve(), target_is_directory=True)
    selection = []
    for row in rows:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", row["id"]):
            raise ValueError("Invalid benchmark id")
        filename = "Task_" + row["id"].replace("-", "_") + ".lean"
        source = BENCHMARK_IMPORTS + (row["prelude"] + "\n\n" if row["prelude"] else "")
        source += "theorem benchmark_target :\n  " + row["statement"] + " := by\n  sorry\n"
        (project / filename).write_text(source)
        selection.append({"id": row["id"], "file": filename, "line": len(source.splitlines()),
                          "theorem": "benchmark_target", "allowed_axioms": sorted(AXIOMS)})
    for argv in (["git", "init", "-q"], ["git", "add", "."],
                 ["git", "-c", "user.name=AxiomProof fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "-qm", "Frozen benchmark tasks"]):
        subprocess.run(argv, cwd=project, check=True)
    write_json(out / "selection.json", {"schema": 1, "tasks": selection})
    write_json(out / "queue.json", plan(project, {"schema": 1, "tasks": selection}))
    write_json(out / "catalog.json", rows)
    print(f"{len(rows)} frozen benchmark tasks: {out / 'queue.json'}")
    print(f"Project: {project}\nExplicit dependency root: {benchmark / '.lake'}")
    return 0
