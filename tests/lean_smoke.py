"""Opt-in real Lean smoke test; the command adapter is deterministic, not an LLM."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(exist_ok=False, parents=True)
    evidence = root / "evidence"
    evidence.mkdir()
    project = root / "project"
    project.mkdir()

    def run(name, *argv, cwd=project):
        process = subprocess.run(
            argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", timeout=240, check=False,
        )
        (evidence / f"{name}.log").write_text(process.stdout, encoding="utf-8")
        print(process.stdout, end="", flush=True)
        process.check_returncode()

    def cli(name, *argv):
        run(name, sys.executable, "-m", "axiomproof", *argv)

    demo = Path(__file__).resolve().parents[1] / "examples" / "demo"
    for filename in ("lean-toolchain", "lakefile.toml"):
        shutil.copyfile(demo / filename, project / filename)
    # A deliberately unapproved axiom makes the negative audit control meaningful.
    source = "axiom ciForbidden : False\n\n" + (demo / "Demo.lean").read_text(
        encoding="utf-8"
    )
    target = project / "Demo.lean"
    target.write_text(source, encoding="utf-8")
    (project / "Second.lean").write_text(source, encoding="utf-8")
    (project / ".gitignore").write_text(".lake/\nlake-manifest.json\n", encoding="utf-8")
    run("git-init", "git", "init", "-q")
    run("git-add", "git", "add", ".")
    run("git-commit", "git", "-c", "user.name=AxiomProof CI", "-c",
        "user.email=ci@example.invalid", "commit", "-qm", "Smoke-test fixture")
    run("lean-version", "lean", "--version")
    run("lake-build", "lake", "build")
    cli("check", "check", "--project", str(project))
    cli("scan", "scan", "--project", str(project), "--output", str(evidence / "holes.json"))
    holes = json.loads((evidence / "holes.json").read_text())
    assert len(holes) == 2 and holes[0]["file"] == "Demo.lean", holes
    task = evidence / "task.json"
    cli("task", "task", "--project", str(project), "--file", "Demo.lean",
        "--line", str(holes[0]["line"]), "--theorem", "demo_swap",
        "--output", str(task))

    adapter = root / "adapter.py"
    adapter.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "body = {42: 'exact h', 43: 'exact False.elim ciForbidden', "
        "44: 'theorem demo_swap (p q : Prop) (h : p ∧ q) : q ∧ p := by\\n  exact ⟨h.2, h.1⟩'}[request['seed']]\n"
        "print(json.dumps({'text': body, 'usage': {'completion_tokens': 16}}))\n",
        encoding="utf-8",
    )
    config = root / "models.json"
    config.write_text(json.dumps({"schema": 1, "models": [{
        "id": "ci-fixture", "backend": "command", "model": "ci-fixture",
        "argv": [sys.executable, str(adapter)],
    }]}), encoding="utf-8")
    output = evidence / "proof-run"
    cli("proof-search", "run", "--project", str(project), "--task", str(task),
        "--config", str(config), "--model", "ci-fixture", "--seed", "42",
        "--candidates", "3", "--seconds", "180", "--verify-seconds", "45",
        "--max-tokens", "64", "--total-tokens", "192", "--output", str(output))

    baseline = json.loads((output / "baseline.json").read_text())
    assert "sorryAx" in baseline["axioms"], baseline
    result = json.loads((output / "model-001" / "result.json").read_text())
    assert result["status"] == "verified_patch_ready", result
    attempts = result["attempts"]
    assert len(attempts) == 3, attempts
    assert attempts[0]["axioms"] is None and not attempts[0]["passed"], attempts
    assert attempts[1]["axioms"] == ["ciForbidden"] and not attempts[1]["passed"], attempts
    assert attempts[2]["axioms"] == [] and attempts[2]["passed"], attempts
    assert target.read_text(encoding="utf-8") == source
    patch = output / "model-001" / "proof.patch"
    run("patch-check", "git", "apply", "--check", str(patch))
    run("original-checkout-clean", "git", "diff", "--exit-code", "HEAD")
    replay_output = evidence / "replay-run"
    cli("replay", "replay", "--project", str(project), "--run", str(output),
        "--candidates", "3", "--seconds", "180", "--verify-seconds", "45",
        "--output", str(replay_output))
    replay = json.loads((replay_output / "model-001" / "result.json").read_text())
    assert replay["status"] == "verified_patch_ready", replay
    assert replay["charged_tokens"] == 0 and replay["replay"], replay
    assert (replay_output / "model-001" / "proof.patch").read_bytes() == patch.read_bytes()
    assert target.read_text(encoding="utf-8") == source
    selection = evidence / "campaign-selection.json"
    selection.write_text(json.dumps({"schema": 1, "tasks": [
        {"id": f"task-{i}", "file": hole["file"], "line": hole["line"],
         "theorem": "demo_swap"} for i, hole in enumerate(holes, 1)]}))
    queue = evidence / "campaign-queue.json"
    cli("campaign-plan", "campaign-plan", "--project", str(project),
        "--selection", str(selection), "--output", str(queue))
    campaign = evidence / "campaign-run"
    campaign_args = ["screen", "--mode", "compare", "--project", str(project), "--queue", str(queue),
        "--config", str(config), "--model", "ci-fixture", "--seed", "42",
        "--candidates", "3", "--seconds", "200", "--task-seconds", "80",
        "--verify-seconds", "45", "--max-tokens", "64", "--total-tokens", "192",
        "--output", str(campaign)]
    cli("campaign-run", *campaign_args)
    summary = json.loads((campaign / "summary.json").read_text())
    assert summary["verified_tasks"] == 2 and summary["verified_pairs"] == 2, summary
    assert len(summary["sessions"][0]["loads"]) == 1, summary
    cli("campaign-resume", *campaign_args, "--resume")
    summary = json.loads((campaign / "summary.json").read_text())
    assert summary["verified_tasks"] == 2 and not summary["sessions"][-1]["loads"], summary
    report = evidence / "screen-report"
    cli("campaign-report", "benchmark-report", "--run", str(campaign), "--output", str(report))
    leaderboard = json.loads((report / "report.json").read_text())
    assert leaderboard["models"][0]["verified"] == 2, leaderboard
    assert leaderboard["shortlist"] == ["ci-fixture"], leaderboard
    run("campaign-checkout-clean", "git", "diff", "--exit-code", "HEAD")
    (evidence / "smoke-result.json").write_text(json.dumps({
        "result": "PASS",
        "baseline_sorry": True,
        "type_error_rejected": True,
        "unapproved_axiom_rejected": True,
        "axiom_free_proof_verified": True,
        "source_unchanged": True,
        "patch_applicable": True,
        "echoed_declaration_verified": True,
        "saved_responses_replayed": True,
        "multi_task_campaign_verified": True,
        "resume_skipped_completed": True,
        "screen_report_shortlist": True,
    }, indent=2) + "\n", encoding="utf-8")
    print("Real Lean smoke test passed.", flush=True)


if __name__ == "__main__":
    main()
