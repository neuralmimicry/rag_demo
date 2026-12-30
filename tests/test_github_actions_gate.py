"""The repository build gate: which workflows a push runs, and how long to wait.

Two defects made the gate fail changes that were not broken:

* The trigger reader took every ``- item`` under ``push:`` as a branch
  pattern, including ``paths-ignore`` and ``tags-ignore`` entries. A
  ``tags-ignore: ['**']`` entry then matched every branch, so the gate waited
  for a run GitHub never creates and failed the job when the wait ended.
* The wait was a fixed 900 s. Builds on self-hosted runners that queue and
  run for longer were failed while they were still running, although most
  of them later passed.
"""

import json
import urllib.parse

import refiner.workflows.delivery.github_actions as github_actions


class _FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


# The trigger block of a real build workflow (aarnn_rust build-and-release.yml).
AARNN_RUST_TRIGGERS = """\
name: Build and Release
on:
  pull_request:
    branches:
      - main
      - master
  push:
    branches:
      - main
      - master
    # Version Bump and Tag commits only Cargo metadata.
    paths-ignore:
      - Cargo.toml
      - Cargo.lock
      - .github/workflows/build-and-release.yml
      - .github/workflows/webots-container.yml
      - .github/workflows/stable-release.yml
      - webots_service/**
      - webots_world/**
    # Version tags are publication metadata for the branch build.
    tags-ignore:
      - '**'
  workflow_dispatch:
jobs:
  build:
    runs-on: [self-hosted]
    steps:
      - run: cargo build
"""


def _workflow(tmp_path, text, name="build-and-release.yml"):
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True, exist_ok=True)
    path = workflow_dir / name
    path.write_text(text, encoding="utf-8")
    return path


def _applies(tmp_path, text, branch):
    return github_actions._workflow_push_applies_to_branch(_workflow(tmp_path, text), branch)


# -- which pushes run a workflow -------------------------------------------------


def test_tags_ignore_entries_are_not_branch_patterns(tmp_path):
    path = _workflow(tmp_path, AARNN_RUST_TRIGGERS)
    assert github_actions._workflow_push_applies_to_branch(path, "main") is True
    assert github_actions._workflow_push_applies_to_branch(path, "master") is True
    for branch in ("conductor/reset-resolution-continuum-2c7f", "refiner/feedface", "webots_service/x"):
        assert github_actions._workflow_push_applies_to_branch(path, branch) is False


def test_gate_does_not_wait_for_a_run_the_real_trigger_block_never_creates(tmp_path, monkeypatch):
    _workflow(tmp_path, AARNN_RUST_TRIGGERS)

    def unexpected_request(*_args, **_kwargs):
        raise AssertionError("a workflow that does not run for this branch must not be polled")

    monkeypatch.setattr(github_actions.urllib.request, "urlopen", unexpected_request)
    report = github_actions.verify_repository_builds(
        workspace=str(tmp_path),
        owner="neuralmimicry",
        repo="aarnn_rust",
        branch="conductor/stabilise-ames",
        commit_sha="d" * 40,
        token="test-token",
    )
    assert report["succeeded"] is True
    assert report["pending"] is False
    assert "does not trigger" in report["workflows"][0]["reason"]


def test_github_filter_globs():
    _match = github_actions._branch_selected
    assert _match(["releases/*"], "releases/v1") is True
    # A single star stops at a slash; a double star does not.
    assert _match(["releases/*"], "releases/v1/hotfix") is False
    assert _match(["releases/**"], "releases/v1/hotfix") is True
    assert _match(["**"], "conductor/x") is True
    # Patterns apply in order and a negation removes earlier matches.
    assert _match(["releases/**", "!releases/**-alpha"], "releases/v2-alpha") is False
    assert _match(["releases/**", "!releases/**-alpha", "releases/v2-alpha"], "releases/v2-alpha") is True
    assert _match(["main"], "main-old") is False
    assert _match(["feature/[ab]*"], "feature/api") is True
    assert _match(["feature/[ab]*"], "feature/cli") is False


def test_trigger_forms(tmp_path):
    assert _applies(tmp_path, "on: push\n", "conductor/x") is True
    assert _applies(tmp_path, "on: [push, pull_request]\n", "conductor/x") is True
    assert _applies(tmp_path, "on: [pull_request]\n", "conductor/x") is False
    assert _applies(tmp_path, "on:\n  push:\n", "conductor/x") is True
    assert _applies(tmp_path, "on:\n  workflow_dispatch:\n", "conductor/x") is False
    # Only path filters: every branch push can run it.
    assert _applies(tmp_path, "on:\n  push:\n    paths-ignore:\n      - docs/**\n", "conductor/x") is True
    # Only tag filters: GitHub runs it for tag pushes only.
    assert _applies(tmp_path, "on:\n  push:\n    tags:\n      - 'v*'\n", "conductor/x") is False
    assert _applies(tmp_path, "on:\n  push:\n    tags-ignore:\n      - '**'\n", "main") is False
    # branches-ignore, block and inline forms.
    ignore_conductor = "on:\n  push:\n    branches-ignore:\n      - 'conductor/**'\n"
    assert _applies(tmp_path, ignore_conductor, "conductor/x") is False
    assert _applies(tmp_path, ignore_conductor, "refiner/x") is True
    assert _applies(tmp_path, "on:\n  push:\n    branches: [main, 'refiner/**']\n", "refiner/a/b") is True
    # A quoted "on" key reads the same as the YAML 1.1 bare key.
    assert _applies(tmp_path, '"on":\n  push:\n    branches: [main]\n', "conductor/x") is False


def test_unreadable_workflow_still_counts_as_applying(tmp_path):
    assert _applies(tmp_path, "on: [push\n  : bad", "conductor/x") is True
    assert _applies(tmp_path, "name: no triggers here\n", "conductor/x") is True


# -- how long to wait -------------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _history(*spans_and_conclusions):
    runs = []
    for index, (span_seconds, conclusion) in enumerate(spans_and_conclusions):
        start = 1_767_000_000 + index * 86_400
        runs.append(
            {
                "status": "completed",
                "conclusion": conclusion,
                "head_sha": f"{index:040d}",
                "created_at": _iso(start),
                "updated_at": _iso(start + span_seconds),
            }
        )
    return {"workflow_runs": runs}


def _iso(epoch):
    import datetime

    return datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fake_github(history, commit_runs):
    calls = []

    def urlopen(request, timeout=None):
        url = request.full_url
        calls.append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        if query.get("status") == ["completed"]:
            return _FakeResponse(history)
        return _FakeResponse({"workflow_runs": commit_runs})

    return urlopen, calls


def test_observed_span_is_the_longest_recent_run_with_a_verdict(monkeypatch):
    history = _history((1_620, "success"), (9_540, "success"), (23_000, "failure"), (90_000, "cancelled"), (60_000, "skipped"))
    urlopen, _calls = _fake_github(history, [])
    monkeypatch.setattr(github_actions.urllib.request, "urlopen", urlopen)
    span = github_actions.observed_run_span_seconds(owner="neuralmimicry", repo="nmc", workflow_file="build-and-release.yml", token="t")
    # Cancelled and skipped runs never reached a verdict.
    assert span == 23_000


def test_a_slow_build_is_waited_for_as_long_as_its_history_says(tmp_path, monkeypatch):
    _workflow(tmp_path, "on:\n  push:\n")
    sha = "e" * 40
    clock = _Clock()
    monkeypatch.setattr(github_actions.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(github_actions.time, "sleep", clock.sleep)
    # The run starts, then succeeds 1 h 48 min after the push: the old fixed
    # 900 s wait failed this build while it was still running.
    finishes_at = clock.now + 6_480

    history = _history((2_000, "success"), (9_540, "success"))

    def urlopen(request, timeout=None):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        if query.get("status") == ["completed"]:
            return _FakeResponse(history)
        done = clock.now >= finishes_at
        return _FakeResponse(
            {
                "workflow_runs": [
                    {
                        "status": "completed" if done else "in_progress",
                        "conclusion": "success" if done else None,
                        "head_sha": sha,
                    }
                ]
            }
        )

    monkeypatch.setattr(github_actions.urllib.request, "urlopen", urlopen)
    report = github_actions.verify_repository_builds(
        workspace=str(tmp_path), owner="neuralmimicry", repo="nmc", branch="conductor/x",
        commit_sha=sha, token="t", poll_interval_sec=60,
    )
    assert report["succeeded"] is True
    workflow = report["workflows"][0]
    assert workflow["wait_seconds"] == 9_540
    assert workflow["wait_basis"] == "longest recent run of this workflow"


def test_a_run_without_a_verdict_is_pending_not_failed(tmp_path, monkeypatch):
    _workflow(tmp_path, "on:\n  push:\n")
    sha = "f" * 40
    clock = _Clock()
    monkeypatch.setattr(github_actions.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(github_actions.time, "sleep", clock.sleep)
    urlopen, _calls = _fake_github(
        _history((3_600, "success")),
        [{"status": "queued", "conclusion": None, "head_sha": sha}],
    )
    monkeypatch.setattr(github_actions.urllib.request, "urlopen", urlopen)
    report = github_actions.verify_repository_builds(
        workspace=str(tmp_path), owner="neuralmimicry", repo="tracey", branch="conductor/x",
        commit_sha=sha, token="t", poll_interval_sec=300,
    )
    assert report["succeeded"] is False
    assert report["pending"] is True
    assert "no verdict yet" in report["reason"]
    assert "still queued after 3600s" in report["workflows"][0]["reason"]


def test_a_failed_run_is_failed_even_when_another_is_pending(tmp_path, monkeypatch):
    _workflow(tmp_path, "on:\n  push:\n", name="build.yml")
    _workflow(tmp_path, "on:\n  push:\n", name="test.yml")
    sha = "1" * 40

    def urlopen(request, timeout=None):
        url = request.full_url
        if "status=completed" in url:
            return _FakeResponse({"workflow_runs": []})
        if "/build.yml/" in url:
            return _FakeResponse({"workflow_runs": [{"status": "completed", "conclusion": "failure", "head_sha": sha}]})
        return _FakeResponse({"workflow_runs": []})

    monkeypatch.setattr(github_actions.urllib.request, "urlopen", urlopen)
    report = github_actions.verify_repository_builds(
        workspace=str(tmp_path), owner="neuralmimicry", repo="demo", branch="conductor/x",
        commit_sha=sha, token="t", timeout_sec=0,
    )
    assert report["succeeded"] is False
    assert report["pending"] is False
    assert report["reason"] == "one or more build workflows failed"
    reasons = {item["workflow_file"]: item["reason"] for item in report["workflows"]}
    assert "concluded with failure" in reasons["build.yml"]
    assert "no run of workflow test.yml appeared" in reasons["test.yml"]


def test_without_history_the_prior_wait_applies(tmp_path, monkeypatch):
    _workflow(tmp_path, "on:\n  push:\n")
    sha = "2" * 40
    clock = _Clock()
    monkeypatch.setattr(github_actions.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(github_actions.time, "sleep", clock.sleep)
    urlopen, _calls = _fake_github({"workflow_runs": []}, [])
    monkeypatch.setattr(github_actions.urllib.request, "urlopen", urlopen)
    report = github_actions.verify_repository_builds(
        workspace=str(tmp_path), owner="neuralmimicry", repo="new-repo", branch="conductor/x",
        commit_sha=sha, token="t", poll_interval_sec=60,
    )
    workflow = report["workflows"][0]
    assert workflow["wait_seconds"] == github_actions.PRIOR_WAIT_SECONDS
    assert workflow["wait_basis"].startswith("prior")
    assert report["pending"] is True


def test_an_explicit_wait_from_the_caller_wins(tmp_path, monkeypatch):
    _workflow(tmp_path, "on:\n  push:\n")
    sha = "3" * 40
    urlopen, calls = _fake_github(_history((9_999, "success")), [{"status": "completed", "conclusion": "success", "head_sha": sha}])
    monkeypatch.setattr(github_actions.urllib.request, "urlopen", urlopen)
    report = github_actions.verify_repository_builds(
        workspace=str(tmp_path), owner="neuralmimicry", repo="demo", branch="conductor/x",
        commit_sha=sha, token="t", timeout_sec=5,
    )
    assert report["succeeded"] is True
    assert report["workflows"][0]["wait_basis"] == "caller"
    # The history is not read when the caller fixed the wait.
    assert not any("status=completed" in url for url in calls)
