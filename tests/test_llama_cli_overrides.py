"""CLI override parsing and managed server argument forwarding."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from axiomproof.cli import parser
from axiomproof.models import apply_llama_overrides, llama_overrides, open_model, selected


class LlamaCLIOverridesTests(unittest.TestCase):
    def parse(self, action, *options):
        inputs = ["--task", "task.json"] if action == "run" else ["--queue", "queue.json"]
        return parser().parse_args([action, "--project", "project", "--output", "out",
                                    "--config", "models.json", "--model", "model",
                                    *inputs, *options])

    def test_both_commands(self):
        for action in ("run", "campaign"):
            with self.subTest(action=action):
                args = self.parse(action, "--load-mode", "none", "--lazy-mode", "off",
                                  "--gpu-layers", "0", "--threads", "16", "--context", "4096",
                                  "--fit", "off", "--no-warmup", "--repack")
                self.assertEqual(llama_overrides(args), {
                    "load_mode": "none", "lazy_mode": "off", "gpu_layers": 0,
                    "threads": 16, "context": 4096, "fit": "off",
                    "warmup": False, "repack": True})
                self.assertEqual(llama_overrides(self.parse(action)), {})

    def test_override_aliases_and_config_immutability(self):
        spec = {"backend": "llama.cpp", "context": 8192,
                "args": ["--fit", "on", "-lm", "mmap", "--load-mode=dio",
                         "-lzm", "auto", "-ngl", "20", "--n-gpu-layers=40",
                         "-t", "8", "-c", "2048", "--warmup", "-nr", "--other"]}
        original = spec["args"].copy()
        opts = self.parse("campaign", "--load-mode", "none", "--lazy-mode", "off",
                          "--gpu-layers", "99", "--threads", "16", "--context", "4096",
                          "--fit", "off", "--no-warmup", "--repack")
        result = apply_llama_overrides(spec, opts)
        self.assertEqual(result["context"], 4096)
        self.assertEqual(result["args"], ["--other", "--load-mode", "none", "--lazy-mode", "off",
                                         "--gpu-layers", "99", "--threads", "16", "--fit", "off",
                                         "--no-warmup", "--repack"])
        self.assertEqual(spec["args"], original)
        self.assertEqual(spec["context"], 8192)

    def test_no_override_and_remote_backend(self):
        spec = {"backend": "llama.cpp", "args": []}
        self.assertIs(apply_llama_overrides(spec, None), spec)
        http = {"id": "remote", "backend": "http"}
        config = {"schema": 1, "models": [http]}
        self.assertIs(selected(config, ["remote"], self.parse("run", "--load-mode", "none"))[0], http)

    def test_missing_value_rejected(self):
        with self.assertRaises(ValueError):
            apply_llama_overrides({"backend": "llama.cpp", "args": ["-lm", "--fit", "off"]},
                                  SimpleNamespace(load_mode="none"))

    def test_server_receives_flags_and_filtered_environment(self):
        with TemporaryDirectory() as temp:
            spec = {"id": "model", "backend": "llama.cpp", "server": "llama-server",
                    "file": "model.gguf", "args": ["--fit", "on", "--no-warmup"]}
            spec = apply_llama_overrides(spec, self.parse("run", "--load-mode", "none",
                                         "--gpu-layers", "99", "--context", "4096"))
            with patch("axiomproof.models.gguf_ok", return_value=True), \
                 patch("axiomproof.models.subprocess.Popen") as popen, \
                 patch("axiomproof.models.request", return_value={"status": "ok"}), \
                 patch("axiomproof.models.os.killpg"), \
                 patch.dict(os.environ, {"LLAMA_ARG_LOAD_MODE": "mmap"}):
                process = popen.return_value
                process.poll.return_value = None
                with open_model(spec, Path(temp), 5):
                    argv = popen.call_args.args[0]
                    self.assertEqual(argv[argv.index("--load-mode") + 1], "none")
                    self.assertEqual(argv[argv.index("--gpu-layers") + 1], "99")
                    self.assertEqual(argv[argv.index("-c") + 1], "4096")
                    self.assertEqual(argv[argv.index("-np") + 1], "1")
                    self.assertNotIn("LLAMA_ARG_LOAD_MODE", popen.call_args.kwargs["env"])
