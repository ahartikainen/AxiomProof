"""Model loading diagnostics and coverage-aware benchmark reports."""
from collections import Counter
import csv
import json
from pathlib import Path
import re
from types import SimpleNamespace
import time

from . import __version__
from .campaign import COMPLETE, model_identity
from .common import digest, read_json, write_json
from .models import llama_overrides, open_model, selected


def screening_ids(config, args):
    """Select explicit IDs, all local models, or a reviewed report shortlist."""
    match = getattr(args, "model_match", None)
    if match and not getattr(args, "all_models", False):
        raise ValueError("--model-match requires --all-models")
    if getattr(args, "all_models", False):
        if config.get("schema") != 1 or not isinstance(config.get("models"), list):
            raise ValueError("Invalid models configuration")
        try:
            pattern = re.compile(match, re.I) if match else None
        except re.error as exc:
            raise ValueError(f"Invalid --model-match regex: {exc}") from exc
        ids = [m["id"] for m in config["models"] if m["backend"] == "llama.cpp"
               and (pattern is None or pattern.search(m["id"]))]
    elif getattr(args, "shortlist", None):
        shortlist = read_json(args.shortlist)
        if shortlist.get("schema") != 1 or not isinstance(shortlist.get("model_ids"), list):
            raise ValueError("Invalid benchmark shortlist")
        if shortlist.get("config_sha256") != digest(args.config.read_bytes()):
            raise ValueError("Shortlist config differs from the original benchmark config")
        ids = shortlist["model_ids"]
    else:
        ids = args.model
    # Reject duplicate or unknown IDs rather than silently dropping models.
    selected(config, ids)
    return ids


def measured_sum(rows, key):
    """Return unknown, not zero, when a metric was not recorded."""
    if not rows or any(type(r.get(key)) not in (int, float) for r in rows):
        return None
    return round(sum(r[key] for r in rows), 3)


def ratio(num, den, scale=1):
    return round(scale * num / den, 3) if num is not None and den and den > 0 else None


def summarize(state, queue, top=8):
    """Summarize one atomic state snapshot; never rank unfinished model rows."""
    settings = state["settings"]
    tasks = queue["tasks"]
    if settings.get("task_limit"):
        tasks = tasks[:settings["task_limit"]]
    report = []
    baseline_status = Counter(state["baselines"].get(str(i), {}).get("status", "pending")
                              for i in range(1, len(tasks) + 1))
    eligible = len(tasks) - baseline_status["baseline_rejected"]
    for mi, spec in enumerate(settings["models"], 1):
        outcomes = []
        statuses = Counter()
        for ti, task in enumerate(tasks, 1):
            base = state["baselines"].get(str(ti), {}).get("status", "pending")
            pair = state["pairs"].get(f"{mi}:{ti}", {})
            if base == "baseline_rejected":
                statuses[base] += 1
                continue
            status = pair.get("status", base if base in ("resource_failure", "verification_timeout") else "pending")
            if status == "pending" and settings["mode"] == "fallback" and any(
                state["pairs"].get(f"{other}:{ti}", {}).get("status") == "verified_patch_ready"
                for other in range(1, len(settings["models"]) + 1)
            ):
                status = "skipped_solved"
            statuses[status] += 1
            if pair and "requests" in pair:
                outcomes.append(pair)
        finished = sum(statuses[s] for s in COMPLETE if s != "baseline_rejected")
        verified = statuses["verified_patch_ready"]
        loads = [load for session in state["sessions"] for load in session["loads"]
                 if load["model"] == spec["id"]]
        startup = [load for load in loads if type(load.get("startup_s")) in (float, int)]
        active_s = measured_sum(loads, "elapsed_s")
        generation_s = measured_sum(outcomes, "generation_s")
        requests = sum(r["requests"] for r in outcomes)
        usage_requests = measured_sum(outcomes, "usage_requests")
        completion_tokens = measured_sum(outcomes, "reported_completion_tokens")
        verification_s = measured_sum(outcomes, "verification_s")
        # A reported rate uses only runs where every request reported token usage.
        tokens_per_s = ratio(completion_tokens, generation_s) if requests and usage_requests == requests else None
        full = eligible > 0 and finished == eligible and settings["mode"] == "compare"
        rankable = full and verified > 0
        attempts = [a for row in outcomes for a in row.get("attempts", [])]
        result = {
            "model": spec["id"], "eligible_tasks": eligible, "completed_tasks": finished,
            "verified": verified, "coverage_pct": ratio(finished, eligible, 100),
            "verified_pct_all_tasks": ratio(verified, eligible, 100),
            "verified_pct_completed": ratio(verified, finished, 100),
            "rankable": rankable,
            "startup_attempts": len(loads), "startup_failures": sum(
                load.get("status") == "blocked" and "startup_s" not in load for load in loads),
            "startup_s_mean": ratio(measured_sum(startup, "startup_s"), len(startup)),
            "model_active_s": active_s,
            "verified_per_hour": ratio(verified, active_s, 3600),
            "requests": requests,
            "checked_candidates": len(attempts),
            "format_rejections": sum(r.get("parse_rejections", 0) for r in outcomes),
            "lean_failures": sum(a.get("verification_kind") == "lean_failure" for a in attempts),
            "axiom_rejections": sum(a.get("axioms") is not None and not a.get("passed") for a in attempts),
            "generation_s": generation_s, "verification_s": verification_s,
            "reported_completion_tokens": completion_tokens,
            "reported_usage_requests": usage_requests,
            "end_to_end_tokens_per_s": tokens_per_s,
            "duplicate_bodies": measured_sum(outcomes, "duplicate_bodies"),
            "status_counts": dict(sorted(statuses.items())),
        }
        for k in (1, 4, 8, 16, 32, 64, 100):
            # Observed solve within K generation requests, not independent-sampling pass@K.
            # Do not extrapolate beyond the actual configured request budget.
            result[f"solved_within_{k}_requests"] = (
                sum(r["status"] == "verified_patch_ready" and r["requests"] <= k for r in outcomes)
                if k <= settings["candidates"] else None)
        report.append(result)
    # Prefer coverage/quality, then throughput including startup and shutdown.
    report.sort(key=lambda r: (not r["rankable"], -r["verified"],
                               -(r["verified_per_hour"] or 0), r["model"]))
    shortlist = [row["model"] for row in report if row["rankable"]][:top]
    return {"schema": 1, "version": __version__, "mode": settings["mode"],
            "config_sha256": settings["config_sha256"], "tasks": len(tasks),
            "baseline_status": dict(baseline_status), "candidates": settings["candidates"],
            "partial": any(row["completed_tasks"] != eligible for row in report),
            "models": report, "shortlist": shortlist}


def report_campaign(args):
    run = args.run.resolve()
    state = read_json(run / "campaign.json")
    data = summarize(state, read_json(run / "queue.json"), args.top)
    print(f"Mode: {data['mode']}; {data['tasks']} tasks; baselines: {data['baseline_status']}")
    if data["partial"]:
        print("Partial campaign: shortlist is provisional; unfinished models excluded.")
    print("Verified/eligible    Done     Startup(s)   Proofs/h  Model")
    for row in data["models"]:
        def display(name):
            value = row[name]
            return f"{value:.2f}" if value is not None else "-"
        print(f'{row["verified"]:>3}/{row["eligible_tasks"]:<3}             '
              f'{row["completed_tasks"]:>3}     '
              f'{display("startup_s_mean"):>10}   {display("verified_per_hour"):>8}  {row["model"]}')
    if args.output:
        out = args.output.resolve()
        if out.is_relative_to(Path(state["settings"]["project"]).resolve()):
            raise ValueError("Report output must be outside the original checkout")
        out.mkdir(parents=True, exist_ok=False)
        write_json(out / "report.json", data)
        write_json(out / "shortlist.json", {"schema": 1, "config_sha256": data["config_sha256"],
                    "partial": data["partial"], "model_ids": data["shortlist"]})
        if data["models"]:
            with (out / "report.csv").open("w", newline="", encoding="utf-8") as f:
                columns = list(data["models"][0])
                writer = csv.DictWriter(f, fieldnames=columns)
                writer.writeheader()
                writer.writerows({**row, "status_counts": json.dumps(row["status_counts"])}
                                 for row in data["models"])
        print(f"Saved report: {out}")
    return 0


def load_test(args):
    """Compare local llama-server readiness and first request independently of Lean."""
    if args.load_mode is not None:
        raise ValueError("Use --load-modes for load-test, not --load-mode")
    if len(set(args.load_modes)) != len(args.load_modes):
        raise ValueError("Duplicate load mode")
    raw = read_json(args.config)
    specs = selected(raw, args.model)
    if any(s["backend"] != "llama.cpp" for s in specs):
        raise ValueError("load-test requires local llama.cpp models")
    out = args.output.resolve()
    out.mkdir(parents=True, mode=0o700, exist_ok=False)
    result = {"schema": 1, "version": __version__,
              "config_sha256": digest(args.config.read_bytes()), "model_ids": args.model,
              "llama_overrides": llama_overrides(args), "load_modes": args.load_modes,
              "repetitions": args.repetitions, "max_tokens": args.max_tokens,
              "startup_timeout": args.startup_timeout, "generation_timeout": args.generation_timeout,
              "cache": "uncontrolled; no cache flushing; order may influence timings", "rows": []}
    index = 0
    for repeat in range(1, args.repetitions + 1):
        for base in specs:
            for mode in args.load_modes:
                index += 1
                dest = out / f"test-{index:03d}"
                dest.mkdir()
                options = SimpleNamespace(**{**vars(args), "load_mode": mode})
                spec = selected(raw, [base["id"]], options)[0]
                row = {"model": spec["id"], "mode": mode, "repetition": repeat,
                       "directory": dest.name, "status": "loading"}
                result["rows"].append(row)
                write_json(out / "summary.json", result)
                print(f"{spec['id']}  {mode}  repetition {repeat}", flush=True)
                started = time.monotonic()
                phase = "startup"
                try:
                    row["identity"] = model_identity(spec)
                    with open_model(spec, dest, args.startup_timeout, False) as provider:
                        row["startup_s"] = round(time.monotonic() - started, 3)
                        phase = "generation"
                        write_json(out / "summary.json", result)
                        gen_start = time.monotonic()
                        try:
                            reply = provider.generate("Reply with the single word OK.", max_tokens=args.max_tokens,
                                                      temperature=0, seed=42, timeout=args.generation_timeout)
                            row["status"] = "ok" if reply.get("text", "").strip() else "empty_response"
                            tokens = (reply.get("usage") or {}).get("completion_tokens")
                            row["reported_completion_tokens"] = tokens if type(tokens) is int and tokens >= 0 else None
                            write_json(dest / "response.json", reply)
                        finally:
                            row["generation_s"] = round(time.monotonic() - gen_start, 3)
                            row["end_to_end_tokens_per_s"] = ratio(row.get("reported_completion_tokens"), row["generation_s"])
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                    row.update(status=phase + "_failed", error_type=type(exc).__name__)
                except KeyboardInterrupt:
                    row["status"] = "interrupted"
                    raise
                finally:
                    row["elapsed_s"] = round(time.monotonic() - started, 3)
                    write_json(dest / "result.json", row)
                    write_json(out / "summary.json", result)
                print(f"  {row['status']}; startup={row.get('startup_s', '-')}s, generation={row.get('generation_s', '-')}s", flush=True)
    return 0 if all(row["status"] == "ok" for row in result["rows"]) else 1
