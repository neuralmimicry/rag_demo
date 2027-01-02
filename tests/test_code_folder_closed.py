"""The service's code is not writable by the service: what it writes outside its
job folder goes to ``REFINER_STATE_DIR``."""

import http.server
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from refiner.runtime import refiner_web
from refiner.runtime.env import filter_job_runner_env, state_path
from refiner.runtime.job_policy import stamp_job_trust

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "container" / "check-code-folder.sh"
ordinary_user = pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.geteuid() == 0, reason="Linux, ordinary user only"
)


# --- where a relative name goes ---


def test_state_path_moves_only_relative_names_and_only_when_set(tmp_path):
    env = {"REFINER_STATE_DIR": str(tmp_path / "state")}
    assert state_path(".cache", {}) == ".cache"
    assert state_path(".cache", {"REFINER_STATE_DIR": " "}) == ".cache"
    assert state_path(".cache", env) == str(tmp_path / "state" / ".cache")
    assert (tmp_path / "state").is_dir()
    assert state_path("/somewhere/else", env) == "/somewhere/else"
    assert state_path("", env) == ""


_NAMES = {
    "refiner.integrations.search.web_research": ["DEFAULT_CACHE_ROOT"],
    "refiner.workflows.atlassian.confluence_analysis": ["CACHE_ROOT"],
    "refiner.workflows.atlassian.discover_hierarchy": ["DEFAULT_CACHE_FILE"],
    "refiner.workflows.research.topic_researcher": ["RESEARCH_CACHE_ROOT"],
    "refiner.workflows.jira_stats.main": [
        "CSV_FILE_NAME",
        "LEADERBOARD_FILE",
        "TIMELINES_FILE",
        "GANTT_FILE",
        "GANTT_HTML_FILE",
        "KPI_HTML_FILE",
        "ISSUES_CACHE_FILE",
    ],
}


@pytest.mark.parametrize("state", ["", "state"])
def test_every_default_file_and_cache_follows_the_state_folder(tmp_path, state):
    code = (
        "import importlib, json, sys\n"
        "names = json.loads(sys.argv[1])\n"
        "print(json.dumps([getattr(importlib.import_module(m), n) for m, ns in names.items() for n in ns]))\n"
    )
    base = str(tmp_path / state) if state else ""
    env = {**os.environ, "PYTHONPATH": str(ROOT), "REFINER_STATE_DIR": base, "MPLCONFIGDIR": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, "-c", code, json.dumps(_NAMES)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    for name in json.loads(result.stdout.splitlines()[-1]):
        assert os.path.dirname(name) == base


def test_state_folder_reaches_the_job_runner():
    assert filter_job_runner_env({"REFINER_STATE_DIR": "/state"}) == {"REFINER_STATE_DIR": "/state"}


# --- the image ---


def _containerfile():
    return (ROOT / "Containerfile").read_text(encoding="utf-8").replace("\\\n", " ")


def test_image_gives_the_service_only_its_data_folders():
    text = _containerfile()
    chown = [line for line in text.splitlines() if line.startswith("RUN") and "chown -R" in line]
    assert len(chown) == 1
    targets = chown[0].split('chown -R "${APP_UID}:${APP_GID}" ', 1)[1].split(";", 1)[0].split()
    assert targets == ['"${REFINER_JOB_DIR}"', '"${CARGO_HOME}"', "/tmp/refiner"]
    assert 'chmod -R go-w "${APP_HOME}"' in chown[0]
    assert "REFINER_STATE_DIR=/tmp/refiner/state " in text
    assert "REFINER_SKILLS_INDEX_PATH=/tmp/refiner/state/skills " in text
    user = text.index("\nUSER ${APP_UID}:${APP_GID}\n")
    for checked in ('"${APP_HOME}" "${REFINER_JOB_DIR}"', '"${VIRTUAL_ENV}"\n'):
        assert text.index("check-code-folder.sh " + checked) > user


def test_image_starts_the_service_with_an_interpreter_it_cannot_read():
    text = _containerfile()
    assert "REFINER_PYTHON=/opt/venv/bin/python-service\n" in text
    assert 'install -m 0711 "$(readlink -f "${VIRTUAL_ENV}/bin/python")" "${REFINER_PYTHON}"' in text
    assert 'check-init-environment.sh "${REFINER_PYTHON}" -c ' in text[text.index("\nUSER ${APP_UID}"):]
    entrypoint = (ROOT / "container" / "entrypoint.sh").read_text(encoding="utf-8")
    assert 'exec "${REFINER_PYTHON:-python}" -m "$BACKEND_MODULE" "$@"' in entrypoint


@ordinary_user
@pytest.mark.parametrize("mode, refused", [(0o111, True), (0o755, False)])
def test_an_interpreter_copy_keeps_its_environment_to_itself_only_when_unreadable(tmp_path, mode, refused):
    home = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(home)], check=True, timeout=120)
    copy = home / "bin" / "python-service"
    shutil.copy(os.path.realpath(home / "bin" / "python"), copy)
    copy.chmod(mode)
    shown = subprocess.run([str(copy), "-c", "import sys; print(sys.prefix)"], capture_output=True, text=True, timeout=60)
    assert shown.stdout.strip() == str(home)
    result = subprocess.run(
        ["sh", str(ROOT / "container" / "check-init-environment.sh"), str(copy), "-c", "import subprocess, sys; subprocess.run(sys.argv[1:])"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (result.returncode == 0) is refused, result.stderr


@ordinary_user
def test_build_check_finds_every_changeable_file_outside_the_data_folders(tmp_path):
    app = tmp_path / "app"
    (app / "data folder").mkdir(parents=True)
    (app / "refiner").mkdir()
    (app / "refiner" / "code.py").write_text("x = 1\n", encoding="utf-8")
    (app / "job_data").mkdir()
    (app / "job_data" / "job.json").write_text("{}", encoding="utf-8")

    def check():
        return subprocess.run(
            ["sh", str(CHECK), str(app), str(app / "job_data")], capture_output=True, text=True, timeout=60
        )

    for folder in (app / "data folder", app / "refiner", app):
        folder.chmod(0o555)
    try:
        (app / "refiner" / "code.py").chmod(0o444)
        assert check().returncode == 0
        for path, closed, opened in (
            (app / "refiner" / "code.py", 0o444, 0o644),
            (app / "data folder", 0o555, 0o755),
            (app, 0o555, 0o755),
        ):
            path.chmod(opened)
            result = check()
            assert result.returncode == 1 and str(path) in result.stderr
            path.chmod(closed)
        assert check().returncode == 0
        whole = subprocess.run(["sh", str(CHECK), str(app)], capture_output=True, text=True, timeout=60)
        assert whole.returncode == 1 and "job_data" in whole.stderr
    finally:
        for folder in (app, app / "data folder", app / "refiner"):
            folder.chmod(0o755)


# --- one job of each kind, with the code folder closed ---

# Notes every attempt to write below the code folder, also a refused one. The
# job folder lies there too, as in the image, and is the one open folder.
_WATCHER = '''
import os, runpy, sys
root, note = os.path.realpath(sys.argv[1]) + os.sep, sys.argv[2]
busy = []
def watch(event, args):
    if busy: return
    if event == "open":
        path, mode, flags = args
        if not (flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC): return
        paths = [path]
    elif event in ("os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.link", "os.symlink", "os.chmod", "os.truncate", "shutil.rmtree"):
        paths = args[:2] if event in ("os.rename", "os.link", "os.symlink") else args[:1]
    elif event == "sqlite3.connect":
        paths = args[:1]
    else:
        return
    busy.append(1)
    try:
        for path in paths:
            if isinstance(path, (str, bytes, os.PathLike)):
                full = os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(os.fsdecode(path)))), os.path.basename(os.fsdecode(path)))
                if full.startswith(root) and not (full + os.sep).startswith(root + "job_data" + os.sep):
                    with open(note, "a") as handle: handle.write(event + " " + full[len(root):] + "\\n")
    finally:
        busy.pop()
sys.addaudithook(watch)
module = sys.argv[3]
sys.argv = ["refiner"] + sys.argv[4:]
sys.path.insert(0, os.getcwd())
runpy.run_module(module, run_name="__main__", alter_sys=True)
'''

_PLAN = json.dumps(
    {
        "summary": "Plan",
        "steps": [{"type": "write_file", "path": "notes.md", "content": "# Notes\\n", "step": "Write the notes"}],
        "requirements": [{"id": "REQ-001", "title": "Notes", "description": "Write notes.md"}],
        "title": "Notes",
        "score": 80,
    }
)


class _Answers(http.server.BaseHTTPRequestHandler):
    """A model, a Jira and a Confluence that answer something usable."""

    def log_message(self, *args):
        pass

    def _send(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        path = self.path.split("?", 1)[0]
        self.server.seen.append(path)
        if path.endswith("/api/generate"):
            return self._send({"response": _PLAN, "done": True, "prompt_eval_count": 1, "eval_count": 1})
        if path.endswith("/api/tags"):
            return self._send({"models": [{"name": "stub"}]})
        issue = {
            "id": "1",
            "key": "ABC-1",
            "self": "x",
            "fields": {
                "summary": "First",
                "description": "Something to do",
                "created": "2026-12-01T10:00:00.000+0000",
                "updated": "2026-12-20T10:00:00.000+0000",
                "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate", "name": "In Progress"}},
                "issuetype": {"name": "Story", "subtask": False},
                "project": {"key": "ABC", "name": "Alphabet"},
                "priority": {"name": "High"},
                "assignee": {"displayName": "A Person", "accountId": "1"},
                "labels": [],
                "subtasks": [],
                "issuelinks": [],
                "comment": {"comments": []},
                "worklog": {"worklogs": []},
            },
            "changelog": {"histories": []},
        }
        page = {
            "id": "10",
            "title": "A page",
            "type": "page",
            "status": "current",
            "body": {"storage": {"value": "<p>Some text</p>"}},
            "version": {"number": 1, "when": "2026-12-20T10:00:00.000Z"},
            "history": {"createdDate": "2026-12-01T10:00:00.000Z"},
            "space": {"key": "ABC"},
            "ancestors": [],
            "_links": {"webui": "/x"},
        }
        if path.endswith("/serverInfo"):
            return self._send({"versionNumbers": [9, 0, 0], "version": "9.0.0", "deploymentType": "Server"})
        if "search" in path or path.endswith("/picker"):
            return self._send({"issues": [issue], "total": 1, "isLast": True, "values": [{"key": "ABC"}], "results": []})
        if path.endswith("/field") or path.endswith("/project") or path.endswith("/status"):
            return self._send([])
        if "/issue/" in path:
            return self._send(issue)
        if "/content/10" in path:
            return self._send(page)
        if "/content" in path:
            return self._send({"results": [page], "size": 1, "limit": 25, "start": 0, "_links": {}})
        return self._send({})

    do_GET = do_POST = do_PUT = _answer


@pytest.fixture(scope="module")
def closed_code(tmp_path_factory):
    """A copy of the code that this user cannot write to, as in the image."""
    app = tmp_path_factory.mktemp("image") / "app"
    (app / "job_data").mkdir(parents=True)
    for name in ("refiner", "assistant_pipeline", "assistant_api", "central_store", "refiner_routes", "config", "data", "web"):
        shutil.copytree(ROOT / name, app / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("config.json", "delivery_pipeline.json"):
        shutil.copy(ROOT / name, app / name)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Answers)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_port}"
    config = json.loads((app / "config.json").read_text(encoding="utf-8"))
    config["instances"] = [{"name": "Jira", "jira_url": address}, {"name": "Confluence", "confluence_url": address}]
    config["llm_providers"] = [{"name": "Stub", "type": "ollama", "model": "stub", "base_url": address}]
    config["search_engines"] = []
    (app / "config.json").write_text(json.dumps(config), encoding="utf-8")
    everything = [path for path in (app, *app.rglob("*")) if path.name != "job_data"]
    for path in everything:
        path.chmod(0o555 if path.is_dir() else 0o444)
    yield SimpleNamespace(app=app, address=address, seen=server.seen)
    server.shutdown()
    for path in everything:
        path.chmod(0o755 if path.is_dir() else 0o644)


# The made-up model's plan leaves the solver with open items: its exit code 2.
EXIT_CODES = {"project_solver": 2}
# What each kind leaves behind when it has done its work.
RESULTS = {
    "project_solver": "project/project_solver_output/notes.md",
    "delivery_pipeline": "project/built.txt",
    "jira_stats": "state/kpis.html",
}
DELIVERY = {
    "output_dir": "delivery_pipeline_output",
    "stages": [{"name": "build", "kind": "test", "workspace_mode": "project", "commands": ["touch built.txt"]}],
}
KINDS = {
    "project_solver": {"project_max_steps": 3, "project_iterations": 1},
    "delivery_pipeline": {"delivery_run": True, "delivery_config": "delivery.json"},
    "topic_research": {"max_iterations": 1},
    "jira_analysis": {"projects": "ABC"},
    "confluence_analysis": {"space": "ABC"},
    "jira_stats": {},
}


def _run_job(kind, place, folder, monkeypatch, without=()):
    job_dir, project = folder / "job", folder / "project"
    for path in (job_dir, project, folder / "home", folder / "tmp"):
        path.mkdir(parents=True)
    (project / "requirements.md").write_text("# Requirements\n\n- REQ-001: Write notes.md\n", encoding="utf-8")
    (job_dir / "delivery.json").write_text(json.dumps(DELIVERY), encoding="utf-8")
    (job_dir / "topic.md").write_text("# A topic\n\nWhat is a note?\n", encoding="utf-8")
    payload = {
        "workflow": kind,
        "llm_provider": "ollama",
        "llm_model": "stub",
        "ollama_base_url": place.address,
        **KINDS[kind],
    }
    trust = "admin" if kind == "delivery_pipeline" else "user"
    stamp_job_trust(payload, job_id="job-1", owner="alice", trust=trust, secret=refiner_web.app.secret_key)
    job = SimpleNamespace(
        job_id="job-1",
        owner="alice",
        payload=payload,
        output_paths={} if kind == "jira_stats" else {"primary": str(job_dir / "output.html")},
        events_path=str(job_dir / "events.jsonl"),
        append_log=lambda message: None,
    )
    manager = refiner_web.JobManager.__new__(refiner_web.JobManager)
    monkeypatch.setattr(manager, "_resolve_project_root", lambda _job: str(project), raising=False)
    monkeypatch.setattr(manager, "_resolve_requirements", lambda _job: str(project / "requirements.md"), raising=False)
    monkeypatch.setattr(manager, "_resolve_topic_source", lambda _job: str(job_dir / "topic.md"), raising=False)
    monkeypatch.setattr(manager, "_require_job_path", lambda _job, name, _field: str(job_dir / name), raising=False)
    command = manager._build_command(job)
    assert command[1:3] == ["-m", "refiner.run_refiner"]
    for option in without:
        at = command.index(option)
        del command[at : at + 2]
    result = subprocess.run(
        _watched(place, folder, command[2], *command[3:]),
        cwd=place.app,
        env=_service_env(place, folder),
        capture_output=True,
        text=True,
        timeout=180,
    )
    return result, _written(folder)


def _service_env(place, folder):
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(folder / "home"),
        "TMPDIR": str(folder / "tmp"),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "REFINER_STATE_DIR": str(folder / "state"),
        "REFINER_SKILLS_AUTO_SYNC": "0",
        "REFINER_AI_INCLUDE_CONFIGURED_CANDIDATES": "0",
        "OLLAMA_BASE_URL": place.address,
        "JIRA_USERNAME": "someone",
        "JIRA_PASSWORD": "stub",
        "CONFLUENCE_USERNAME": "someone",
        "CONFLUENCE_PASSWORD": "stub",
    }


def _watched(place, folder, module, *args):
    (folder / "watcher.py").write_text(_WATCHER, encoding="utf-8")
    (folder / "written").touch()
    place.seen.clear()
    return [sys.executable, str(folder / "watcher.py"), str(place.app), str(folder / "written"), module, *args]


def _written(folder):
    return (folder / "written").read_text(encoding="utf-8").splitlines()


@ordinary_user
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_no_job_writes_beside_the_code(kind, closed_code, tmp_path, monkeypatch):
    result, written = _run_job(kind, closed_code, tmp_path, monkeypatch)
    print(kind, closed_code.seen, [str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()])
    print(result.stdout[-1500:], result.stderr[-1500:])
    assert written == []
    assert "Permission denied" not in result.stdout + result.stderr
    assert result.returncode == EXIT_CODES.get(kind, 0)
    assert (tmp_path / RESULTS.get(kind, "job/output.html")).is_file()


@ordinary_user
@pytest.mark.parametrize(
    "kind, report",
    [
        ("confluence_analysis", "confluence_report.html"),
        ("jira_analysis", "jira_report.html"),
        ("topic_research", "researched_document.md"),
    ],
)
def test_a_command_without_paths_writes_to_the_state_folder(kind, report, closed_code, tmp_path, monkeypatch):
    result, written = _run_job(kind, closed_code, tmp_path, monkeypatch, without=("--output", "--log-file"))
    print(result.stdout[-1500:], result.stderr[-1500:])
    assert written == []
    assert result.returncode == 0
    assert (tmp_path / "state" / report).is_file()
    assert (tmp_path / "state" / "refiner.log").is_file()


@ordinary_user
def test_the_server_does_not_write_beside_the_code(closed_code, tmp_path):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env = {
        **_service_env(closed_code, tmp_path),
        "REFINER_HOST": "127.0.0.1",
        "REFINER_PORT": str(port),
        "REFINER_JOB_DIR": str(tmp_path / "jobs"),
        "REFINER_WORKSPACE_DIR": str(tmp_path / "workspaces"),
        "REFINER_SECRET_KEY": "made-up-for-this-test",
    }
    with open(tmp_path / "log", "w", encoding="utf-8") as log:
        server = subprocess.Popen(
            _watched(closed_code, tmp_path, "refiner.refiner_web"),
            cwd=closed_code.app,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        answers = {}
        for path in ("/api/health", "/api/capabilities", "/"):
            for _ in range(120):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=20) as response:
                        answers[path] = response.status
                    break
                except urllib.error.HTTPError as exc:
                    answers[path] = exc.code
                    break
                except OSError:
                    assert server.poll() is None
                    time.sleep(0.5)
    finally:
        server.send_signal(signal.SIGTERM)
        server.wait(timeout=60)
    text = (tmp_path / "log").read_text(encoding="utf-8")
    print(answers, text[-3000:])
    assert _written(tmp_path) == []
    assert "Permission denied" not in text
    assert answers["/api/health"] == 200 and len(answers) == 3


@ordinary_user
def test_smoke_mode_works_on_a_closed_code_folder(closed_code, tmp_path):
    env = {
        "PATH": os.pathsep.join([os.path.dirname(sys.executable), os.environ["PATH"]]),
        "TMPDIR": str(tmp_path),
        "REFINER_JOB_DIR": str(tmp_path / "jobs"),
    }
    result = subprocess.run(
        ["sh", str(ROOT / "container" / "entrypoint.sh"), "smoke"],
        cwd=closed_code.app,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.rglob("*.pyc"))


def test_every_kind_of_job_is_covered():
    import inspect
    import re

    source = inspect.getsource(refiner_web.JobManager._build_command)
    kinds = set(re.findall(r'workflow == "([a-z_]+)"', source)) - {"project"}
    assert kinds == set(KINDS)
