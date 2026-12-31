"""Campaign state machine tests; real Lean integration is in lean_smoke.py."""
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from axiomproof.cli import main
from axiomproof.common import read_json, write_json
from axiomproof.proofs import verify_with_retry


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.source = "theorem T : True := by\n  sorry\n"
        for name in ("A.lean", "B.lean"):
            (self.project / name).write_text(self.source)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
        self.selection = self.root / "selection.json"
        write_json(self.selection, {"schema": 1, "tasks": [
            {"id": name, "file": name, "line": 2, "theorem": "T"} for name in ("A.lean", "B.lean")]})
        self.queue = self.root / "queue.json"
        self.assertEqual(main(["campaign-plan", "--project", str(self.project),
                               "--selection", str(self.selection), "--output", str(self.queue)]), 0)
        self.config = self.root / "config.json"
        write_json(self.config, {"schema": 1, "models": [
            {"id": name, "backend": "command", "model": name, "argv": ["unused"]}
            for name in ("a", "b")]})
        self.out = self.root / "out"
        self.loads = []
        self.failure = None

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.project), *args])

    @contextmanager
    def open(self, spec, *args):
        self.loads.append(spec["id"])
        outer = self
        class Provider:
            def generate(self, prompt, **kwargs):
                if outer.failure:
                    raise outer.failure
                return {"text": "exact True.intro", "usage": {"completion_tokens": 3}}
        yield Provider()

    def run_campaign(self, *extra):
        argv = ["campaign", "--project", str(self.project), "--queue", str(self.queue),
                "--config", str(self.config), "--model", "a", "--model", "b",
                "--seconds", "60", "--task-seconds", "10",
                "--output", str(self.out), *extra]
        with patch("axiomproof.campaign.open_model", self.open), patch("axiomproof.campaign.LeanVerifier") as v:
            v.return_value.version = "fake Lean"
            v.return_value.check.side_effect = lambda src, theorem, timeout: (
                (["sorryAx"], "baseline") if "sorry" in src else ([], "proof"))
            return main(argv)

    def test_one_load_for_all_tasks_and_resume(self):
        self.assertEqual(self.run_campaign(), 0)
        self.assertEqual(self.loads, ["a"])
        result = read_json(self.out / "summary.json")
        self.assertEqual(result["verified_tasks"], 2)
        self.assertEqual(result["verified_pairs"], 2)
        self.assertEqual([r["status"] for r in result["rows"]].count("skipped_solved"), 2)
        self.assertEqual(self.run_campaign("--resume"), 0)
        self.assertEqual(self.loads, ["a"])
        for name in ("A.lean", "B.lean"):
            self.assertEqual((self.project / name).read_text(), self.source)
        self.assertEqual(self.git("diff", "HEAD"), b"")

    def test_compare_runs_all_models(self):
        self.assertEqual(self.run_campaign("--mode", "compare"), 0)
        self.assertEqual(self.loads, ["a", "b"])
        self.assertEqual(read_json(self.out / "summary.json")["verified_pairs"], 4)
        self.assertEqual(self.run_campaign("--resume", "--mode", "fallback"), 2)

    def test_screen_all_local_limits_and_resumes(self):
        config = {"schema": 1, "models": [{"id": name, "backend": "llama.cpp",
                  "file": str(self.root / f"{name}.gguf"), "server": "llama-server"}
                 for name in ("a", "b")]}
        config["models"].append({"id": "remote", "backend": "http"})
        write_json(self.config, config)
        argv = ["screen", "--project", str(self.project), "--queue", str(self.queue),
                "--config", str(self.config), "--all-models", "--task-limit", "1",
                "--seconds", "60", "--output", str(self.out)]
        with patch("axiomproof.campaign.open_model", self.open), patch("axiomproof.campaign.LeanVerifier") as v:
            v.return_value.version = "fake Lean"
            v.return_value.check.side_effect = lambda src, theorem, timeout: (
                (["sorryAx"], "baseline") if "sorry" in src else ([], "proof"))
            self.assertEqual(main(argv), 0)
            self.assertEqual(main(argv + ["--resume"]), 0)
        self.assertEqual(self.loads, ["a", "b"])
        self.assertEqual(read_json(self.out / "summary.json")["verified_pairs"], 2)
        self.assertEqual(len(read_json(self.out / "queue.json")["tasks"]), 1)
        state = read_json(self.out / "campaign.json")
        self.assertEqual(state["settings"]["candidates"], 4)
        self.assertEqual(state["settings"]["task_limit"], 1)
        self.assertIn("elapsed_s", state["sessions"][0]["loads"][0])

    def test_llama_override_resume_guard(self):
        # The existing fake provider is enough to exercise frozen settings.
        self.assertEqual(self.run_campaign("--load-mode", "none"), 0)
        settings = read_json(self.out / "campaign.json")["settings"]
        self.assertEqual(settings["llama_overrides"], {"load_mode": "none"})
        self.assertEqual(self.run_campaign("--resume", "--load-mode", "none"), 0)
        self.assertEqual(self.run_campaign("--resume", "--load-mode", "mmap"), 2)

    def test_adapter_failure_can_resume(self):
        self.failure = RuntimeError("offline")
        self.assertEqual(self.run_campaign(), 1)
        self.failure = None
        self.assertEqual(self.run_campaign("--resume"), 0)
        self.assertEqual(self.loads, ["a", "b", "a"])
        self.assertTrue((self.out / "model-001/task-001/attempt-002/proof.patch").exists())
        self.assertTrue((self.out / "model-001/task-001/attempt-001/request-001.error").exists())

    def test_source_change_refused(self):
        (self.project / "A.lean").write_text(self.source + "\n")
        self.assertEqual(self.run_campaign(), 2)
        self.assertEqual(self.loads, [])

    def test_resource_retry(self):
        class Verifier:
            def __init__(self):
                self.calls = 0
            def check(self, *args):
                self.calls += 1
                return (None, "failed to create thread: Resource temporarily unavailable") if self.calls == 1 else ([], "ok")
        result = verify_with_retry(Verifier(), self.source, "T", 10)
        self.assertEqual((result[0], result[2], result[3]), ([], "audited", 2))

    def test_benchmark_preparation(self):
        benchmark = self.root / "benchmark"
        (benchmark / ".lake" / "packages").mkdir(parents=True)
        (benchmark / "benchmark").mkdir()
        for filename in ("lakefile.toml", "lean-toolchain", "lake-manifest.json"):
            (benchmark / filename).write_text("fixture")
        catalog = [{"id": "D1-01", "level": 1, "statement": "True", "prelude": ""},
                   {"id": "D2-01", "level": 2, "statement": "True", "prelude": ""}]
        write_json(benchmark / "benchmark/tasks.json", catalog)
        fixture = self.root / "fixture"
        self.assertEqual(main(["benchmark-prepare", "--benchmark", str(benchmark),
                               "--levels", "1", "--output", str(fixture)]), 0)
        queue = read_json(fixture / "queue.json")
        self.assertEqual(len(queue["tasks"]), 1)
        self.assertEqual(queue["tasks"][0]["id"], "D1-01")
        self.assertEqual((fixture / "project/.lake/packages").resolve(), (benchmark / ".lake/packages").resolve())
        self.assertIn("theorem benchmark_target :\n  True := by\n  sorry", (fixture / "project/Task_D1_01.lean").read_text())


if __name__ == "__main__":
    unittest.main()
