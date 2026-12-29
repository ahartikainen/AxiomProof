import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from axiomproof.models import CommandModel, HTTPModel, discover, request, selected
from axiomproof.proofs import frozen_header, extract, load_task, make_task, parse_audit, render, scan, search


class Parsing(unittest.TestCase):
    def test_last_valid_fence(self):
        raw = "<think>thinking</think>\n```lean\n  sorry\n```\n\n```lean\n    induction n with\n    | zero => rfl\n    | succ n ih => exact ih\n```"
        bodies, errors = extract(raw, 4)
        self.assertEqual(len(bodies), 1)
        self.assertIn("\n| succ", bodies[0])
        self.assertTrue(errors)

    def test_escapes(self):
        for body in ("sorry", "exact sorryAx", "native_decide", "run_tac x", "exact x\n#print axioms x",
                     "exact x\naxiom y : False", 'exact "x"', "<think>unclosed", "exact\tx"):
            self.assertFalse(extract(body, 3)[0], body)

    def test_echoed_frozen_declaration(self):
        source = "theorem demo_swap (p q : Prop) (h : p ∧ q) : q ∧ p := by\n  sorry\n"
        header = frozen_header(source, {"theorem": "demo_swap", "line": 2})
        self.assertIsNotNone(header)
        for reply in (
            header + "\n  exact ⟨h.2, h.1⟩",
            header + " exact ⟨h.2, h.1⟩",
            "```lean\n" + header.replace(" : q", "\n  : q") + "\n    exact ⟨h.2, h.1⟩\n```",
        ):
            self.assertEqual(extract(reply, 3, header)[0], ["exact ⟨h.2, h.1⟩"], reply)
        for reply in (
            header.replace("q ∧ p :=", "p ∧ q :=") + "\n  exact h",
            header.replace("demo_swap", "different") + "\n  exact h",
            header + "\n  sorry",
            header + "\n  exact ⟨h.2, h.1⟩\naxiom bad : False",
            "import Lean\n" + header + "\n  exact ⟨h.2, h.1⟩",
            header + "\n  exact ⟨h.2, h.1⟩\n#print axioms demo_swap",
        ):
            self.assertFalse(extract(reply, 3, header)[0], reply)
        self.assertFalse(extract(header + "\n  exact h", 3)[0])
        self.assertIsNone(frozen_header("theorem T : True := by\n  have h : True := by\n    sorry\n", {"theorem": "T", "line": 3}))

    def test_audit(self):
        self.assertEqual(parse_audit("'T' does not depend on any axioms", 0, "T"), [])
        self.assertEqual(parse_audit("'T' depends on axioms: [propext, Quot.sound]", 0, "T"), ["propext", "Quot.sound"])
        self.assertEqual(parse_audit("'T' depends on axioms: [sorryAx]", 0, "T"), ["sorryAx"])
        self.assertIsNone(parse_audit("'T' does not depend on any axioms\n'T' does not depend on any axioms", 0, "T"))
        self.assertIsNone(parse_audit("'T' does not depend on any axioms", 1, "T"))
        self.assertIsNone(parse_audit("'Other' does not depend on any axioms", 0, "T"))


class Models(unittest.TestCase):
    def test_shards_and_selection(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            header = struct.pack("<4sIQQ", b"GGUF", 3, 10, 1) + b"x"
            for name in ("model-q4.gguf", "model-q6.gguf", "split-00001-of-00002.gguf",
                         "split-00002-of-00002.gguf", "bad-00002-of-00002.gguf"):
                (root / name).write_bytes(header)
            (root / "broken.gguf").write_bytes(b"bad")
            cfg = discover(root, "llama-server")
            self.assertEqual(len(cfg["models"]), 3)
            self.assertEqual(len(cfg["skipped"]), 2)
            self.assertEqual(len(discover(root, "llama-server", quant="q6")["models"]), 1)
            self.assertEqual(selected(cfg, ["model-q4.gguf"])[0]["id"], "model-q4.gguf")
            with self.assertRaises(ValueError):
                selected(cfg, [])
            with self.assertRaises(ValueError):
                selected(cfg, ["nonexistent"])

    def test_remote_requires_opt_in(self):
        with self.assertRaises(ValueError):
            request("https://example.com/v1/chat/completions", {}, 1)

    @patch("axiomproof.models.request")
    def test_chat_and_completion(self, req):
        req.return_value = {"choices": [{"message": {"content": "rfl"}, "finish_reason": "stop"}], "usage": {"completion_tokens": 1}}
        model = HTTPModel({"url": "http://127.0.0.1:8080/v1/chat/completions", "model": "chosen-model"})
        result = model.generate("task", max_tokens=50, temperature=.4, seed=2, timeout=1)
        self.assertEqual(result["text"], "rfl")
        self.assertEqual(req.call_args.args[1]["model"], "chosen-model")
        req.return_value = {"content": "simp", "tokens_predicted": 4}
        model = HTTPModel({"url": "http://127.0.0.1:8080/completion", "protocol": "completion"})
        self.assertEqual(model.generate("task", max_tokens=50, temperature=.4, seed=2, timeout=1)["text"], "simp")
        self.assertEqual(req.call_args.args[1]["n_predict"], 50)

    def test_command(self):
        import sys
        model = CommandModel({"model": "any", "argv": [sys.executable, "-c",
                             "import json,sys; p=json.load(sys.stdin); print(json.dumps({'text':p['model']}))"]})
        self.assertEqual(model.generate("task", max_tokens=10, temperature=0, seed=1, timeout=5)["text"], "any")


class Tasks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.project = self.base / "repo"
        self.project.mkdir()
        self.source = "theorem T : True := by\n  sorry\n"
        (self.project / "T.lean").write_text(self.source)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.git("add", "T.lean")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
        self.task = make_task(self.project, "T.lean", 2, "T", [])
    def tearDown(self):
        self.tmp.cleanup()
    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.project), *args])

    def test_snapshot_and_render(self):
        self.assertEqual(scan(self.project)[0]["line"], 2)
        self.assertEqual(load_task(self.project, self.task), self.source)
        self.assertEqual(render(self.source, self.task, "exact True.intro"), "theorem T : True := by\n  exact True.intro\n")
        (self.project / "T.lean").write_text(self.source + "\n")
        with self.assertRaises(ValueError):
            load_task(self.project, self.task)

    def test_search_rejects_bad_axioms_then_patch(self):
        class Provider:
            def __init__(self):
                self.n = 0
            def generate(self, prompt, **kwargs):
                self.n += 1
                return {"text": "exact bad" if self.n == 1 else "exact True.intro", "usage": {"completion_tokens": 3}}
        class Verifier:
            def check(self, source, theorem, timeout):
                return (["sorryAx"], "bad") if "exact bad" in source else ([], "ok")
        out = self.base / "out"
        out.mkdir()
        result = search(self.project, self.task, self.source, Verifier(), Provider(), out,
                        candidates=4, seconds=10, max_tokens=20, total_tokens=100,
                        verify_seconds=2, seed=42, temperature=.4)
        self.assertEqual(result["status"], "verified_patch_ready")
        self.assertEqual(len(result["attempts"]), 2)
        self.assertFalse(result["attempts"][0]["passed"])
        self.assertEqual((self.project / "T.lean").read_text(), self.source)
        self.assertIn("+  exact True.intro", (out / "proof.patch").read_text())
        self.git("apply", "--check", str(out / "proof.patch"))

    def test_replay_preserves_source_and_rejects_modified_headers(self):
        class Verifier:
            def check(self, source, theorem, timeout):
                return (["sorryAx"], "bad") if "exact bad" in source else ([], "ok")
        previous = self.base / "old"
        previous.mkdir()
        replies = [
            "theorem T : False := by\n  exact bad",
            "theorem T : True := by\n  exact bad",
            "theorem T : True := by\n  exact True.intro",
        ]
        paths = []
        for i, body in enumerate(replies, 1):
            p = previous / f"request-{i:03d}.json"
            p.write_text(json.dumps({"text": body, "usage": {"completion_tokens": 30}}))
            paths.append(p)
        original = [p.read_bytes() for p in paths]
        out = self.base / "replay"
        out.mkdir()
        result = search(self.project, self.task, self.source, Verifier(), None, out,
                        candidates=4, seconds=10, max_tokens=0, total_tokens=0,
                        verify_seconds=2, seed=0, temperature=0, replay_paths=paths)
        self.assertEqual(result["status"], "verified_patch_ready")
        self.assertEqual(result["parse_rejections"], 1)
        self.assertEqual(result["charged_tokens"], 0)
        self.assertEqual(result["requests"], 3)
        self.assertTrue(result["replay"])
        self.assertEqual([a["passed"] for a in result["attempts"]], [False, True])
        self.assertEqual([p.read_bytes() for p in paths], original)
        self.assertEqual((self.project / "T.lean").read_text(), self.source)
        self.assertIn("+  exact True.intro", (out / "proof.patch").read_text())
        self.git("apply", "--check", str(out / "proof.patch"))

    def test_replay_cli_checks_baseline_without_model(self):
        from axiomproof.cli import main
        old = self.base / "old"
        directory = old / "model-001"
        directory.mkdir(parents=True)
        (old / "task.json").write_text(json.dumps(self.task))
        (directory / "request-001.json").write_text(json.dumps({
            "text": "theorem T : True := by\n  exact True.intro"}))
        output = self.base / "replay-cli"
        with patch("axiomproof.cli.LeanVerifier") as verifier, patch("axiomproof.cli.open_model") as model:
            verifier.return_value.version = "test Lean"
            verifier.return_value.check.side_effect = [(["sorryAx"], "baseline"), ([], "proof")]
            self.assertEqual(main(["replay", "--project", str(self.project), "--run", str(old),
                                   "--output", str(output)]), 0)
            model.assert_not_called()
            self.assertEqual(verifier.return_value.check.call_count, 2)
        summary = json.loads((output / "summary.json").read_text())
        self.assertEqual(summary["mode"], "replay")
        self.assertEqual(summary["models"][0]["status"], "verified_patch_ready")

    def test_live_parser_feedback(self):
        class Provider:
            def __init__(self):
                self.n = 0
            def generate(self, prompt, **kwargs):
                self.n += 1
                if self.n == 1:
                    return {"text": "theorem T : False := by\n  exact bad"}
                assert "previous response was rejected" in prompt
                return {"text": "theorem T : True := by\n  exact True.intro"}
        class Verifier:
            def check(self, source, theorem, timeout):
                return [], "ok"
        out = self.base / "out"
        out.mkdir()
        result = search(self.project, self.task, self.source, Verifier(), Provider(), out,
                        candidates=2, seconds=10, max_tokens=20, total_tokens=100,
                        verify_seconds=2, seed=42, temperature=.4)
        self.assertEqual(result["status"], "verified_patch_ready")
        self.assertEqual(result["parse_rejections"], 1)

    def test_feedback_repair(self):
        class Provider:
            def __init__(self):
                self.n = 0
            def generate(self, prompt, **kwargs):
                self.n += 1
                if self.n == 4:
                    assert "Lean diagnostic:" in prompt
                    return {"text": "exact True.intro"}
                return {"text": f"exact bad{self.n}"}
        class Verifier:
            def check(self, source, theorem, timeout):
                return ([], "ok") if "exact True.intro" in source else (None, "unsolved goals")
        out = self.base / "out"
        out.mkdir()
        result = search(self.project, self.task, self.source, Verifier(), Provider(), out,
                        candidates=5, seconds=10, max_tokens=20, total_tokens=100,
                        verify_seconds=2, seed=42, temperature=.4)
        self.assertEqual(result["status"], "verified_patch_ready")
        self.assertEqual(result["attempts"][-1]["parent"], 1)


if __name__ == "__main__":
    unittest.main()
