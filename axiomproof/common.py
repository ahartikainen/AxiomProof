"""Shared filesystem and process helpers."""
import hashlib
import json
import os
import signal
import subprocess
import tempfile
from pathlib import Path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def git(project, *args):
    return subprocess.check_output(["git", "-C", str(project), *args], stderr=subprocess.PIPE)


def rooted(project, relative):
    project = Path(project).resolve()
    relative = Path(relative)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"Expected a relative repository path: {relative}")
    path = project / relative
    if path.resolve() != path or not path.is_relative_to(project):
        raise ValueError(f"Symlink or out-of-project path: {relative}")
    return path


def execute(argv, timeout, cwd=None, env=None, input_bytes=None):
    """Run a bounded process group without a shell; capture at most 4 MiB."""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as inp:
        if input_bytes:
            inp.write(input_bytes)
            inp.seek(0)
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=inp, stdout=output,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=max(0.01, timeout))
        except subprocess.TimeoutExpired:
            code = 124
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        output.seek(0)
        return code, output.read(4 * 1024**2).decode("utf-8", errors="replace")
