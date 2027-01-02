"""Programs the service starts get only the variables they need, and its own
processes keep their environment to themselves."""

import ast
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from refiner.ai import model_inventory
from refiner.runtime import refiner_web
from refiner.runtime.env import SPEECH_ENV_PREFIXES, helper_process_env

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "container" / "check-init-environment.sh"
PLANTED = "planted-" + "value"
linux_user = pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.geteuid() == 0, reason="Linux /proc, ordinary user only"
)


# --- process 1 of the image ---


def _containerfile_steps():
    text = (ROOT / "Containerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def test_image_closes_process_one_and_checks_it_as_the_service_user():
    steps = _containerfile_steps()
    closing = [
        i
        for i, step in enumerate(steps)
        if 'chmod 0711 "$f"' in step and "/usr/bin/tini" in step.split("for f in ", 1)[1].split(";", 1)[0].split()
    ]
    user = [i for i, step in enumerate(steps) if step == "USER ${APP_UID}:${APP_GID}"]
    check = [
        i
        for i, step in enumerate(steps)
        if step.startswith("RUN set -eu; ") and " sh /app/container/check-init-environment.sh /usr/bin/tini --;" in step
    ]
    assert len(closing) == len(user) == len(check) == 1
    assert closing[0] < user[0] < check[0]
    assert steps[-1].startswith(("LABEL", "ARG", "CMD", "ENTRYPOINT"))
    assert any(step.startswith("ENTRYPOINT") and '"/usr/bin/tini"' in step for step in steps)


def _waiting_parent(folder, mode):
    """A program that, like tini, stays while the one it started runs."""
    source = shutil.which("timeout")
    assert source
    folder.mkdir()
    copy = folder / "timeout"
    shutil.copy(source, copy)
    copy.chmod(mode)
    return subprocess.run(["sh", str(CHECK), str(copy), "30"], capture_output=True, text=True, timeout=60)


@linux_user
def test_build_check_passes_only_a_program_the_user_cannot_read(tmp_path):
    closed = _waiting_parent(tmp_path / "closed", stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    assert closed.returncode == 0, closed.stderr
    readable = _waiting_parent(tmp_path / "open", 0o755)
    assert readable.returncode == 1
    assert "can read the environment" in readable.stderr


@linux_user
def test_build_check_fails_when_the_program_does_not_start(tmp_path):
    result = subprocess.run(
        ["sh", str(CHECK), str(tmp_path / "missing")], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 1
    assert "did not start" in result.stderr


# --- the server and the job runners ---

_WATCH_IMPORTS = """
import ctypes, sys
libc = ctypes.CDLL(None)
class Watch:
    def find_spec(self, name, path=None, target=None):
        if name.startswith("refiner."):
            print(name, libc.prctl(3, 0, 0, 0, 0))
        return None
sys.meta_path.insert(0, Watch())
import refiner
print("end", libc.prctl(3, 0, 0, 0, 0))
"""


def _dumpable_during_import(value):
    env = {k: v for k, v in os.environ.items() if k != "REFINER_PROCESS_NON_DUMPABLE"}
    env["PYTHONPATH"] = str(ROOT)
    if value is not None:
        env["REFINER_PROCESS_NON_DUMPABLE"] = value
    result = subprocess.run([sys.executable, "-c", _WATCH_IMPORTS], env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return dict(line.split() for line in result.stdout.splitlines())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_package_hides_the_process_before_it_imports_anything_else():
    seen = _dumpable_during_import("1")
    first = {"refiner.runtime", "refiner.runtime.env"}
    assert first < set(seen) and len(seen) > 4
    assert {name for name, flag in seen.items() if flag == "1"} == first
    for value in (None, "0"):
        assert set(_dumpable_during_import(value).values()) == {"1"}


@pytest.mark.parametrize("value, expected", [(None, "1"), ("0", "0"), ("1", "1")])
def test_start_script_hides_the_server_unless_the_operator_says_no(tmp_path, value, expected):
    fake = tmp_path / "python"
    fake.write_text('#!/bin/sh\necho "flag=${REFINER_PROCESS_NON_DUMPABLE:-unset} $*"\n', encoding="utf-8")
    fake.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "REFINER_JOB_DIR": str(tmp_path / "jobs")}
    if value is not None:
        env["REFINER_PROCESS_NON_DUMPABLE"] = value
    result = subprocess.run(
        [str(ROOT / "container" / "entrypoint.sh"), "backend"], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60
    )
    assert f"flag={expected} -m refiner.refiner_web" in result.stdout


# --- helper programs of the server ---


def _program_that_notes_its_environment(folder, name):
    note = folder / f"{name}.env"
    program = folder / name
    program.write_text(f'#!/bin/sh\nenv > "{note}"\necho "100, 50"\n', encoding="utf-8")
    program.chmod(0o755)
    return program, note


def _plant(monkeypatch, folder):
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")
    for name in ("REFINER_AUTH_DB_PASSWORD", "GITHUB_TOKEN", "REFINER_SECRET_KEY", "STT_API_TOKEN", "SOMETHING_ELSE"):
        monkeypatch.setenv(name, PLANTED)
    monkeypatch.setenv("TZ", "Europe/London")
    monkeypatch.setenv("WHISPER_MODEL", "base.en")


def test_gpu_query_gets_only_what_it_needs(monkeypatch, tmp_path):
    _, note = _program_that_notes_its_environment(tmp_path, "nvidia-smi")
    _plant(monkeypatch, tmp_path)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    snapshot = model_inventory.host_resource_snapshot(str(tmp_path))
    assert snapshot["gpu"]["device_count"] == 1
    text = note.read_text(encoding="utf-8")
    assert PLANTED not in text
    assert "CUDA_VISIBLE_DEVICES=0" in text and "TZ=Europe/London" in text
    assert "WHISPER_MODEL" not in text


def test_speech_commands_get_their_settings_but_no_credentials(monkeypatch, tmp_path):
    convert, convert_note = _program_that_notes_its_environment(tmp_path, "convert")
    speech, speech_note = _program_that_notes_its_environment(tmp_path, "speech")
    _plant(monkeypatch, tmp_path)
    monkeypatch.setattr(refiner_web, "STT_BACKEND", "command")
    monkeypatch.setattr(refiner_web, "STT_PREPROCESS_COMMAND", str(convert))
    monkeypatch.setattr(refiner_web, "STT_COMMAND", str(speech))
    refiner_web._run_preprocess(str(tmp_path / "a.webm"))
    refiner_web._run_stt_command(str(tmp_path / "a.wav"), "en")
    for note in (convert_note, speech_note):
        text = note.read_text(encoding="utf-8")
        assert PLANTED not in text
        assert "WHISPER_MODEL=base.en" in text


def test_helper_environment_is_an_allow_list():
    source = {"PATH": "/bin", "WHISPER_KEY": "x", "WHISPER_MODEL": "m", "GAIL": "y"}
    assert helper_process_env(source) == {"PATH": "/bin"}
    assert helper_process_env(source, prefixes=SPEECH_ENV_PREFIXES) == {"PATH": "/bin", "WHISPER_MODEL": "m"}
    assert helper_process_env({}) == {"PATH": os.defpath}


def test_every_program_the_server_starts_has_its_environment_named():
    """A new ``subprocess`` call in the server's modules must pass ``env``."""
    missing = []
    checked = 0
    for folder in ("runtime", "ai", "integrations"):
        for path in sorted((ROOT / "refiner" / folder).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                    continue
                if getattr(node.func.value, "id", "") != "subprocess" or node.func.attr not in {"run", "Popen", "call", "check_call", "check_output"}:
                    continue
                checked += 1
                if not any(keyword.arg == "env" for keyword in node.keywords):
                    missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert checked >= 7
    assert missing == []
