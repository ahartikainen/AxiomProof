"""Model adapters. The user selects every model and its decoding protocol."""
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol
import json
import os
import re
import secrets
import signal
import socket
import struct
import subprocess
import time
import urllib.parse
import urllib.request

from .common import execute


class Model(Protocol):
    def generate(self, prompt: str, *, max_tokens: int, temperature: float,
                 seed: int, timeout: float) -> dict: ...


def gguf_ok(path):
    try:
        with path.open("rb") as f:
            header = f.read(24)
        magic, version, tensors, _ = struct.unpack("<4sIQQ", header)
        return magic == b"GGUF" and version in (2, 3) and tensors > 0 and path.stat().st_size > 24
    except (OSError, struct.error):
        return False


def discover(root, server, context=8192, quant=None):
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Models root is missing: {root}")
    models, skipped = [], []
    for path in sorted(root.rglob("*.gguf")):
        if quant and not re.search(quant, path.name, re.I):
            continue
        shard = re.search(r"-(\d{5})-of-(\d{5})\.gguf$", path.name)
        if shard:
            if shard[1] != "00001":
                # Report orphan trailing shards as incomplete rather than silent success.
                first = path.with_name(path.name.replace(f"-{shard[1]}-of-", "-00001-of-"))
                if not first.exists():
                    skipped.append({"file": str(path), "reason": "missing first shard"})
                continue
            if not 1 <= int(shard[2]) <= 1000:
                skipped.append({"file": str(path), "reason": "invalid shard count"})
                continue
            parts = [path.with_name(path.name.replace("-00001-of-", f"-{i:05d}-of-"))
                     for i in range(1, int(shard[2]) + 1)]
        else:
            parts = [path]
        if not all(gguf_ok(p) for p in parts):
            skipped.append({"file": str(path), "reason": "missing or invalid GGUF header"})
            continue
        # Relative filename is an unambiguous exact id, including parent directory.
        models.append({"id": str(path.relative_to(root)), "backend": "llama.cpp",
                       "file": str(path), "server": server, "context": context,
                       "args": ["--fit", "on", "--no-warmup"], "protocol": "chat",
                       "size_bytes": sum(p.stat().st_size for p in parts),
                       "shards": len(parts)})
    return {"schema": 1, "models": models, "skipped": skipped}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("HTTP redirects are disabled for model requests")


def request(url, data, timeout, key=None, allow_remote=False):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Provide an explicit HTTP(S) endpoint, without credentials or query")
    if not allow_remote and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("Non-loopback endpoint requires --allow-remote; source code will be sent")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(), headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=timeout) as response:
        payload = response.read(16 * 1024**2 + 1)
    if len(payload) > 16 * 1024**2:
        raise ValueError("Model response too large")
    return json.loads(payload)


class HTTPModel:
    def __init__(self, spec, allow_remote=False, key=None):
        self.spec = spec
        self.allow_remote = allow_remote
        self.key = key if key is not None else os.environ.get(spec.get("api_key_env", ""))
        if spec.get("api_key_env") and not self.key:
            raise ValueError(f"Missing API key environment variable: {spec['api_key_env']}")

    def generate(self, prompt, *, max_tokens, temperature, seed, timeout):
        protocol = self.spec.get("protocol", "chat")
        kwargs = {"temperature": temperature, "stream": False}
        # Some OpenAI-compatible servers do not implement seed.
        if self.spec.get("send_seed", True):
            kwargs["seed"] = seed
        if protocol == "chat":
            data = {**kwargs, "model": self.spec["model"], "max_tokens": max_tokens,
                    "messages": [{"role": "user", "content": prompt}]}
        elif protocol == "completion":
            data = {**kwargs, "prompt": prompt, "n_predict": max_tokens}
        else:
            raise ValueError(f"Unknown protocol: {protocol}")
        response = request(self.spec["url"], data, timeout, self.key, self.allow_remote)
        if protocol == "chat":
            choice = response["choices"][0]
            text, finish = choice["message"].get("content"), choice.get("finish_reason")
            usage = response.get("usage") or {}
        else:
            text, finish = response.get("content"), response.get("stop_type")
            usage = {"completion_tokens": response.get("tokens_predicted"),
                     "prompt_tokens": response.get("tokens_evaluated")}
        return {"text": text or "", "finish": finish, "usage": usage}


class CommandModel:
    """Trusted user adapter; receives JSON on stdin and returns JSON on stdout."""
    def __init__(self, spec):
        self.spec = spec
        if not isinstance(spec.get("argv"), list) or not spec["argv"] or not all(isinstance(x, str) for x in spec["argv"]):
            raise ValueError("command backend requires a nonempty argv array")

    def generate(self, prompt, *, max_tokens, temperature, seed, timeout):
        data = {"prompt": prompt, "model": self.spec["model"], "max_tokens": max_tokens,
                "temperature": temperature, "seed": seed, "timeout": timeout}
        code, result = execute(self.spec["argv"], timeout, input_bytes=json.dumps(data).encode())
        if code:
            raise RuntimeError(f"User adapter exited {code}")
        response = json.loads(result)
        if not isinstance(response.get("text"), str):
            raise ValueError("Adapter must return a text field")
        return response


@contextmanager
def open_model(spec, out, startup_timeout, allow_remote=False):
    kind = spec["backend"]
    if kind == "http":
        yield HTTPModel(spec, allow_remote)
        return
    if kind == "command":
        yield CommandModel(spec)
        return
    if kind != "llama.cpp":
        raise ValueError(f"Unsupported backend: {kind}")
    path = Path(spec["file"])
    shard = re.search(r"-(\d{5})-of-(\d{5})\.gguf$", path.name)
    if shard and (shard[1] != "00001" or not 1 <= int(shard[2]) <= 1000):
        raise ValueError("Select the first shard of a complete GGUF model")
    parts = [path.with_name(path.name.replace("-00001-of-", f"-{i:05d}-of-"))
             for i in range(1, int(shard[2]) + 1)] if shard else [path]
    if not all(gguf_ok(part) for part in parts):
        raise ValueError("Missing or invalid GGUF shard header")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key = secrets.token_hex(24)
    args = spec.get("args", [])
    # Do not let optional flags replace the fixed endpoint/model/security settings.
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("llama.cpp args must be an array of strings")
    argv = [spec["server"], *args, "-m", spec["file"], "-c", str(spec.get("context", 8192)),
            "-np", "1", "--host", "127.0.0.1", "--port", str(port),
            "--alias", spec["id"], "--api-key", key]
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("LLAMA_ARG_", "HF_", "HUGGINGFACE_", "HUGGING_FACE_", "GH_", "GITHUB_", "OPENAI_", "ANTHROPIC_"))}
    base = f"http://127.0.0.1:{port}"
    with (out / "server.log").open("w") as log:
        proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        started = time.monotonic()
        next_report = started
        try:
            while time.monotonic() - started < startup_timeout:
                now = time.monotonic()
                if now >= next_report:
                    print(f"  loading model: {now - started:.0f}s", flush=True)
                    next_report = now + 15
                if proc.poll() is not None:
                    raise RuntimeError("llama-server exited; see server.log")
                try:
                    if request(base + "/health", None, 2, key).get("status") == "ok":
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(1)
            else:
                raise TimeoutError("llama-server startup timeout")
            protocol = spec.get("protocol", "chat")
            url = base + ("/completion" if protocol == "completion" else "/v1/chat/completions")
            yield HTTPModel({"url": url, "model": spec["id"], "protocol": protocol}, key=key)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            except ProcessLookupError:
                pass


# Restrict CLI overrides to model performance options. In particular, do not
# pass through arbitrary environment variables or endpoint/security flags.
LLAMA_VALUE_FLAGS = {
    "load_mode": ("--load-mode", "-lm"),
    "lazy_mode": ("--lazy-mode", "-lzm"),
    "gpu_layers": ("--gpu-layers", "--n-gpu-layers", "-ngl"),
    "threads": ("--threads", "-t"),
    "context": ("--ctx-size", "-c"),
    "fit": ("--fit",),
}
LLAMA_TOGGLE_FLAGS = {
    "warmup": ("--warmup", "--no-warmup"),
    "repack": ("--repack", "--no-repack", "-nr"),
}


def llama_overrides(options):
    """Only explicit options, suitable for recording in run/campaign receipts."""
    return {name: getattr(options, name) for name in
            (*LLAMA_VALUE_FLAGS, *LLAMA_TOGGLE_FLAGS)
            if getattr(options, name, None) is not None}


def apply_llama_overrides(spec, options):
    """Return a model spec with CLI settings taking precedence over config."""
    overrides = llama_overrides(options)
    if not overrides or spec["backend"] != "llama.cpp":
        return spec
    original = spec.get("args", [])
    if not isinstance(original, list) or not all(isinstance(a, str) for a in original):
        raise ValueError("llama.cpp args must be an array of strings")
    args = list(original)
    result = dict(spec)
    for name, flags in LLAMA_VALUE_FLAGS.items():
        if name not in overrides:
            continue
        cleaned = []
        i = 0
        while i < len(args):
            arg = args[i]
            if arg in flags:
                if i + 1 >= len(args) or (args[i + 1].startswith("-")
                                          and not re.fullmatch(r"-[0-9]+", args[i + 1])):
                    raise ValueError(f"Missing value for {arg}")
                i += 2
                continue
            if not any(arg.startswith(flag + "=") for flag in flags):
                cleaned.append(arg)
            i += 1
        args = cleaned
        if name == "context":
            # open_model supplies context separately as a fixed -c argument.
            result["context"] = overrides[name]
        else:
            args.extend([flags[0], str(overrides[name])])
    for name, flags in LLAMA_TOGGLE_FLAGS.items():
        if name in overrides:
            args = [arg for arg in args if arg not in flags]
            args.append(flags[0] if overrides[name] else flags[1])
    result["args"] = args
    return result


def selected(config, ids, options=None):
    if config.get("schema") != 1 or not isinstance(config.get("models"), list):
        raise ValueError("Invalid models configuration")
    entries = config["models"]
    lookup = {m["id"]: m for m in entries}
    if len(lookup) != len(entries) or len(set(ids)) != len(ids):
        raise ValueError("Duplicate model id")
    if not ids:
        raise ValueError("Select one or more exact model ids")
    if any(i not in lookup for i in ids):
        raise ValueError("Unknown model id; run 'axiomproof models'")
    return [apply_llama_overrides(lookup[i], options) for i in ids]
