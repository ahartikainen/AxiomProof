"""Offline screening tests using deterministic fake providers and state."""
from contextlib import contextmanager
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from axiomproof.cli import main
from axiomproof.common import digest, read_json, write_json
from axiomproof.screening import screening_ids, summarize


def state_fixture():
    success = {"status": "verified_patch_ready", "requests": 1, "attempts": [
        {"passed": True, "axioms": [], "verification_kind": "audited"}],
        "generation_s": 2, "verification_s": 1, "usage_requests": 1,
        "reported_completion_tokens": 20, "duplicate_bodies": 0}
    failure = {"status": "exhausted", "requests": 4, "attempts": [
        {"passed": False, "axioms": None, "verification_kind": "lean_failure"}],
        "generation_s": 8, "verification_s": 2, "usage_requests": 4,
        "reported_completion_tokens": 40, "duplicate_bodies": 0, "parse_rejections": 1}
    return {
        "settings": {"models": [{"id": name} for name in ("partial", "fast", "slow", "blocked")],
                     "mode": "compare", "candidates": 4, "config_sha256": "digest"},
        "pairs": {"1:1": success, "2:1": success, "2:2": failure,
                  "3:1": success, "3:2": failure},
        "baselines": {"1": {"status": "ready"}, "2": {"status": "ready"},
                      "3": {"status": "baseline_rejected"}},
        "sessions": [{"loads": [
            {"model": "fast", "status": "closed", "startup_s": 2, "elapsed_s": 15},
            {"model": "slow", "status": "closed", "startup_s": 20, "elapsed_s": 40},
            {"model": "partial", "status": "closed", "startup_s": 1, "elapsed_s": 4},
            {"model": "blocked", "status": "blocked", "elapsed_s": 10}]}],
    }, {"tasks": [{"id": name} for name in ("one", "two", "three")]}


class ScreeningTests(unittest.TestCase):
    def test_select_local_and_regex(self):
        config = {"schema": 1, "models": [{"id": "p-Q4", "backend": "llama.cpp"},
                    {"id": "p-Q6", "backend": "llama.cpp"}, {"id": "remote", "backend": "http"}]}
        args = SimpleNamespace(all_models=True, model_match="q[46]", model=None)
        self.assertEqual(screening_ids(config, args), ["p-Q4", "p-Q6"])
        args.model_match = "no-match"
        with self.assertRaises(ValueError):
            screening_ids(config, args)
        args.model_match = "["
        with self.assertRaises(ValueError):
            screening_ids(config, args)

    def test_rank_only_completed_and_exclude_baseline(self):
        state, queue = state_fixture()
        report = summarize(state, queue)
        self.assertEqual(report["shortlist"], ["fast", "slow"])
        self.assertTrue(report["partial"])
        fast = report["models"][0]
        self.assertEqual(fast["eligible_tasks"], 2)
        self.assertEqual(fast["verified_pct_all_tasks"], 50)
        self.assertEqual(fast["verified_per_hour"], 240)
        self.assertEqual(fast["end_to_end_tokens_per_s"], 6)
        self.assertEqual(fast["solved_within_1_requests"], 1)
        self.assertIsNone(fast["solved_within_8_requests"])
        self.assertEqual(fast["lean_failures"], 1)
        blocked = next(r for r in report["models"] if r["model"] == "blocked")
        self.assertEqual(blocked["startup_failures"], 1)
        self.assertFalse(blocked["rankable"])

    def test_fallback_not_ranked_and_missing_metrics_are_unknown(self):
        state, queue = state_fixture()
        state["settings"]["mode"] = "fallback"
        self.assertEqual(summarize(state, queue)["shortlist"], [])
        state["settings"]["mode"] = "compare"
        del state["sessions"][0]["loads"][0]["elapsed_s"]
        del state["pairs"]["2:1"]["generation_s"]
        result = next(r for r in summarize(state, queue)["models"] if r["model"] == "fast")
        self.assertIsNone(result["verified_per_hour"])
        self.assertIsNone(result["end_to_end_tokens_per_s"])

    def test_report_and_shortlist_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, queue = state_fixture()
            config = root / "models.json"
            write_json(config, {"schema": 1, "models": [
                {"id": x["id"], "backend": "llama.cpp"} for x in state["settings"]["models"]]})
            state["settings"]["config_sha256"] = digest(config.read_bytes())
            state["settings"]["project"] = str(root / "project")
            write_json(root / "campaign.json", state)
            write_json(root / "queue.json", queue)
            out = root / "report"
            self.assertEqual(main(["benchmark-report", "--run", str(root), "--output", str(out), "--top", "1"]), 0)
            args = SimpleNamespace(shortlist=out / "shortlist.json", config=config)
            self.assertEqual(screening_ids(read_json(config), args), ["fast"])
            self.assertTrue((out / "report.csv").is_file())
            config.write_text(config.read_text() + "\n")
            with self.assertRaises(ValueError):
                screening_ids(read_json(config), args)

    def test_load_test_continues_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "models.json"
            write_json(config, {"schema": 1, "models": [
                {"id": "p", "backend": "llama.cpp", "file": str(root / "p.gguf"),
                 "server": "llama-server", "args": ["--fit", "on"]}]})
            modes = []

            @contextmanager
            def mock_open(spec, *args):
                mode = spec["args"][spec["args"].index("--load-mode") + 1]
                modes.append(mode)
                if mode == "dio":
                    raise RuntimeError("unsupported")
                yield SimpleNamespace(generate=lambda *a, **k: {
                    "text": "OK", "usage": {"completion_tokens": 1}})

            out = root / "load"
            with patch("axiomproof.screening.open_model", mock_open):
                code = main(["load-test", "--config", str(config), "--model", "p", "--load-modes",
                             "auto", "dio", "mmap", "--output", str(out)])
            self.assertEqual(code, 1)
            self.assertEqual(modes, ["auto", "dio", "mmap"])
            rows = read_json(out / "summary.json")["rows"]
            self.assertEqual([r["status"] for r in rows], ["ok", "startup_failed", "ok"])
            self.assertEqual(rows[0]["reported_completion_tokens"], 1)


if __name__ == "__main__":
    unittest.main()
