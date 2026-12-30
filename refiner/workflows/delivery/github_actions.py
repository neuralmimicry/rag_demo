"""GitHub Actions verification for repository-backed Refiner jobs.

The delivery pipeline gates production stages, but ordinary repository-backed
solver jobs also need to prove that the uploaded tree builds in the target
repository.  This module provides that small, auditable gate.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request


BUILD_WORKFLOW_HINTS = (
    "build", "ci", "check", "compile", "package", "test", "verify",
)


# The only input that is not taken from GitHub: how long to wait for a
# workflow that has no completed run with a verdict to learn from (a new
# repository, or one whose history the API would not return).
PRIOR_WAIT_SECONDS = 900.0


def _github_filter_regex(pattern: str) -> "re.Pattern[str]":
    """Compile one GitHub Actions branch filter pattern.

    GitHub's filter syntax: ``*`` matches any characters except ``/``, ``**``
    matches any characters, ``?`` and ``+`` repeat the preceding character
    (zero or one, one or more) and ``[...]`` is a character class.
    """

    parts: List[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern[index + 1 : index + 2] == "*":
                parts.append(".*")
                index += 2
                continue
            parts.append("[^/]*")
        elif char in "?+":
            parts.append(char)
        elif char == "[" and "]" in pattern[index + 1 :]:
            end = pattern.index("]", index + 1)
            parts.append(pattern[index : end + 1])
            index = end + 1
            continue
        else:
            parts.append(re.escape(char))
        index += 1
    return re.compile("".join(parts) + r"\Z")


def _filter_patterns(value: Any) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _branch_selected(patterns: List[str], branch: str) -> bool:
    """Apply a ``branches`` list in order; ``!pattern`` removes earlier matches."""

    selected = False
    for pattern in patterns:
        if pattern.startswith("!"):
            if _github_filter_regex(pattern[1:]).match(branch):
                selected = False
        elif _github_filter_regex(pattern).match(branch):
            selected = True
    return selected


def _workflow_triggers(text: str) -> Any:
    """The workflow's ``on`` value, or ``...`` when it cannot be read."""

    try:
        import yaml  # type: ignore
    except Exception:  # pragma: no cover - PyYAML ships with Refiner
        return ...
    try:
        document = yaml.safe_load(text)
    except Exception:
        return ...
    if not isinstance(document, dict):
        return ...
    if "on" in document:
        return document["on"]
    # YAML 1.1 reads an unquoted ``on`` key as the boolean true.
    if True in document:
        return document[True]
    return ...


def _workflow_push_applies_to_branch(workflow_path: Path, branch: str) -> bool:
    """Return whether a workflow can run for a push to ``branch``.

    Repository delivery branches commonly contain build workflows that are
    intentionally restricted to ``main`` or release branches.  Waiting for a
    run that GitHub will never create fails the job after the whole wait, so
    the push trigger is read with GitHub's own rules:

    * only ``branches`` and ``branches-ignore`` filter branches; ``paths``,
      ``paths-ignore``, ``tags`` and ``tags-ignore`` entries are not branch
      patterns;
    * a push trigger that defines only tag filters runs for tag pushes only;
    * ``branches`` patterns apply in order and ``!`` excludes.

    A workflow that cannot be classified safely counts as applying, so the
    gate waits for it rather than skipping a build it should have checked.
    """

    branch = str(branch or "").strip()
    if not branch:
        return True
    try:
        text = workflow_path.read_text(encoding="utf-8")
    except OSError:
        return True
    triggers = _workflow_triggers(text)
    if triggers is ...:
        return True
    if isinstance(triggers, str):
        return triggers.strip() == "push"
    if isinstance(triggers, list):
        return "push" in [str(item).strip() for item in triggers]
    if not isinstance(triggers, dict):
        return True
    # A push-created commit cannot satisfy pull_request or workflow_dispatch
    # on its own, so there is no run to wait for in this case.
    if "push" not in triggers:
        return False
    push = triggers.get("push")
    if push is None:
        return True
    if not isinstance(push, dict):
        return True
    branches = push.get("branches")
    ignored = push.get("branches-ignore")
    try:
        if branches is not None:
            return _branch_selected(_filter_patterns(branches), branch)
        if ignored is not None:
            return not any(_github_filter_regex(pattern).match(branch) for pattern in _filter_patterns(ignored))
    except re.error:
        return True
    if "tags" in push or "tags-ignore" in push:
        return False
    return True


def discover_build_workflows(workspace: str) -> List[str]:
    """Find workflows that should validate a requested repository build."""

    root = Path(workspace) / ".github" / "workflows"
    if not root.is_dir():
        return []
    files = sorted(
        path.name
        for path in root.iterdir()
        if path.is_file() and path.suffix.lower() in {".yml", ".yaml"}
    )
    hinted = [
        name for name in files
        if any(hint in Path(name).stem.lower() for hint in BUILD_WORKFLOW_HINTS)
    ]
    # Unconventional names must not silently bypass verification.
    return hinted or files


def _run_summary(run: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": run.get("id"),
        "name": run.get("name"),
        "status": run.get("status"),
        "conclusion": run.get("conclusion"),
        "html_url": run.get("html_url"),
        "run_number": run.get("run_number"),
        "head_sha": run.get("head_sha"),
        "event": run.get("event"),
        "updated_at": run.get("updated_at"),
    }


def wait_for_workflow_commit(
    *,
    owner: str,
    repo: str,
    branch: str,
    workflow_file: str,
    commit_sha: str,
    token: Optional[str],
    timeout_sec: float = 900.0,
    poll_interval_sec: float = 10.0,
    api_base_url: str = "https://api.github.com",
) -> Dict[str, Any]:
    """Wait for a completed successful run for exactly ``commit_sha``."""

    owner, repo, branch = str(owner or "").strip(), str(repo or "").strip(), str(branch or "").strip()
    workflow_file, commit_sha = str(workflow_file or "").strip(), str(commit_sha or "").strip()
    report: Dict[str, Any] = {
        "workflow_file": workflow_file,
        "owner": owner or None,
        "repo": repo or None,
        "branch": branch or None,
        "expected_sha": commit_sha or None,
        "checked": False,
        "succeeded": False,
        "pending": False,
        "run": None,
        "reason": "GitHub Actions verification was not started",
    }
    if not all((owner, repo, branch, workflow_file, commit_sha)):
        report["reason"] = "missing repository, branch, workflow, or commit context"
        return report
    query = urllib.parse.urlencode({"branch": branch, "per_page": 50})
    url = (
        f"{str(api_base_url or 'https://api.github.com').rstrip('/')}/repos/"
        f"{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/actions/workflows/"
        f"{urllib.parse.quote(workflow_file)}/runs?{query}"
    )
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "refiner-repository-build-gate"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    while True:
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            report["checked"] = True
            report["reason"] = f"GitHub Actions API returned HTTP {exc.code}"
            return report
        except Exception as exc:  # pragma: no cover - network-specific detail
            report["checked"] = True
            report["reason"] = f"unable to query GitHub Actions: {exc}"
            return report
        report["checked"] = True
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else []
        matching = [
            run for run in (runs if isinstance(runs, list) else [])
            if isinstance(run, dict)
            and str(run.get("head_sha") or "").strip().lower() == commit_sha.lower()
        ]
        if matching:
            run = matching[0]
            report["run"] = _run_summary(run)
            if str(run.get("status") or "").strip().lower() == "completed":
                conclusion = str(run.get("conclusion") or "").strip().lower()
                report["succeeded"] = conclusion == "success"
                report["reason"] = f"workflow {workflow_file} concluded with {conclusion or 'unknown'}"
                return report
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # No verdict yet is not a failed build: the run may still pass.
            report["pending"] = True
            waited = f"{max(0.0, float(timeout_sec)):.0f}s"
            if report["run"]:
                report["reason"] = (
                    f"workflow {workflow_file} run for commit {commit_sha} was still "
                    f"{report['run'].get('status') or 'running'} after {waited}"
                )
            else:
                report["reason"] = f"no run of workflow {workflow_file} appeared for commit {commit_sha} within {waited}"
            return report
        time.sleep(min(max(0.1, float(poll_interval_sec)), remaining))


def _parse_github_time(value: Any) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def observed_run_span_seconds(
    *,
    owner: str,
    repo: str,
    workflow_file: str,
    token: Optional[str],
    api_base_url: str = "https://api.github.com",
) -> Optional[float]:
    """The longest time a recent run of this workflow took to reach a verdict.

    Measured from the run's creation (so queueing for a runner counts) to its
    last update, over the newest completed runs GitHub returns that ended in
    success or failure. Cancelled and skipped runs give no verdict and are
    left out. ``None`` when there is no such run or the API cannot be read.
    """

    if not all(str(item or "").strip() for item in (owner, repo, workflow_file)):
        return None
    # One page at the API's maximum page size: the newest runs only.
    query = urllib.parse.urlencode({"status": "completed", "per_page": 100})
    url = (
        f"{str(api_base_url or 'https://api.github.com').rstrip('/')}/repos/"
        f"{urllib.parse.quote(str(owner).strip())}/{urllib.parse.quote(str(repo).strip())}/actions/workflows/"
        f"{urllib.parse.quote(str(workflow_file).strip())}/runs?{query}"
    )
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "refiner-repository-build-gate"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers, method="GET"), timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
    spans: List[float] = []
    for run in runs if isinstance(runs, list) else []:
        if not isinstance(run, dict):
            continue
        if str(run.get("conclusion") or "").strip().lower() not in {"success", "failure"}:
            continue
        created = _parse_github_time(run.get("created_at"))
        finished = _parse_github_time(run.get("updated_at"))
        if created is not None and finished is not None and finished >= created:
            spans.append(finished - created)
    return max(spans) if spans else None


def verify_repository_builds(
    *,
    workspace: str,
    owner: str,
    repo: str,
    branch: str,
    commit_sha: str,
    token: Optional[str],
    timeout_sec: Optional[float] = None,
    poll_interval_sec: float = 10.0,
) -> Dict[str, Any]:
    """Verify all discovered build/CI workflows and return an audit report.

    Without an explicit ``timeout_sec`` each workflow is waited for as long as
    its own longest recent run took to reach a verdict on this repository
    (``observed_run_span_seconds``), so a slow but normal build is not failed
    for being slow. ``PRIOR_WAIT_SECONDS`` applies only when there is no such
    history. A run without a verdict when the wait ends is reported as
    pending, not failed.
    """

    workflows = discover_build_workflows(workspace)
    if not workflows:
        return {
            "enabled": False,
            "checked": False,
            "succeeded": None,
            "workflows": [],
            "reason": "repository has no GitHub Actions workflow files",
        }
    reports = []
    for workflow in workflows:
        workflow_path = Path(workspace) / ".github" / "workflows" / workflow
        if not _workflow_push_applies_to_branch(workflow_path, branch):
            reports.append(
                {
                    "workflow_file": workflow,
                    "owner": owner or None,
                    "repo": repo or None,
                    "branch": branch or None,
                    "expected_sha": commit_sha or None,
                    "checked": False,
                    "succeeded": True,
                    "run": None,
                    "reason": f"workflow does not trigger on push to branch {branch}",
                }
            )
            continue
        if timeout_sec is not None:
            wait_seconds, wait_basis = max(0.0, float(timeout_sec)), "caller"
        else:
            observed = observed_run_span_seconds(owner=owner, repo=repo, workflow_file=workflow, token=token)
            if observed is not None:
                wait_seconds, wait_basis = observed, "longest recent run of this workflow"
            else:
                wait_seconds, wait_basis = PRIOR_WAIT_SECONDS, "prior (no completed run history)"
        report = wait_for_workflow_commit(
            owner=owner,
            repo=repo,
            branch=branch,
            workflow_file=workflow,
            commit_sha=commit_sha,
            token=token,
            timeout_sec=wait_seconds,
            poll_interval_sec=poll_interval_sec,
        )
        report["wait_seconds"] = round(wait_seconds, 3)
        report["wait_basis"] = wait_basis
        reports.append(report)
    succeeded = all(report.get("succeeded") is True for report in reports)
    failed = [report for report in reports if report.get("succeeded") is not True and not report.get("pending")]
    pending = [report for report in reports if report.get("pending")]
    if succeeded:
        reason = "all discovered build workflows succeeded"
    elif failed:
        reason = "one or more build workflows failed"
    else:
        reason = "one or more build workflows have no verdict yet: " + "; ".join(
            str(report.get("reason")) for report in pending
        )
    return {
        "enabled": True,
        "checked": True,
        "succeeded": succeeded,
        "pending": bool(pending) and not failed,
        "workflows": reports,
        "reason": reason,
    }
