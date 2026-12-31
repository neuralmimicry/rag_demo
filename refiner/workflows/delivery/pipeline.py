"""
Delivery pipeline workflow for project solver outputs.

Implements a staged pipeline that can run isolated sandbox tests, dev and
integration checks, staging, UAT, and deployment steps. Stages are driven by a
JSON configuration file and can be gated by approval files. Optional VCS
actions (pull/branch/commit/merge/push/tag/release) run ahead of stages and are
configured via the pipeline config.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from refiner.agentic_workflow import AgenticWorkflow, PhaseResult
from refiner.logging_utils import UK_TZ, UK_DATETIME_FORMAT
from refiner.mcp_client import MCPClient, MCPServerConfig
from refiner.rag_engine import RagDocument, RagIndex
from refiner.vcs_workflow import run_vcs_workflow
from refiner.platform_selector import select_platform
from refiner.project_solver import _find_workspace_venv, run_project_solver
from refiner.language_detector import detect_languages
from refiner.repo_context import RepoIndex
from refiner.repo_context import DEFAULT_IGNORED_DIRS
from refiner.runtime.git_safety import run_git
from refiner.workflows.project_files import (
    ConfigPaths,
    is_single_name,
    is_within,
    path_without_links,
    resolve_project_dir,
    resolve_project_file,
)
from refiner.workflows.solver.sandbox import build_command_env, run_bounded
from refiner.runtime.env import in_refiner_job, job_user_secret, normalize_endpoint

logger = logging.getLogger(__name__)


DEFAULT_OUTPUT_DIR = "delivery_pipeline_output"


@dataclass
class PipelineStage:
    name: str
    description: str = ""
    kind: str = ""
    workspace_mode: str = "copy"  # copy or project
    commands: List[Any] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    requires_approval: bool = False
    approval_file: Optional[str] = None
    requires_solver_completion: bool = False
    artifacts: List[str] = field(default_factory=list)
    timeout_sec: int = 900
    allow_failure: bool = False
    enabled: bool = True
    retry_attempts: int = 0
    retry_delay_sec: int = 0
    auto_recover: Optional[bool] = None
    rag: Dict[str, Any] = field(default_factory=dict)
    mcp_calls: List[Dict[str, Any]] = field(default_factory=list)
    remediation: List[Any] = field(default_factory=list)


@dataclass
class PipelineConfig:
    output_dir: str = DEFAULT_OUTPUT_DIR
    workspace_root: Optional[str] = None
    artifacts_root: Optional[str] = None
    approvals: Dict[str, str] = field(default_factory=dict)
    versioning: Dict[str, Any] = field(default_factory=dict)
    vcs: Dict[str, Any] = field(default_factory=dict)
    github_actions: Dict[str, Any] = field(default_factory=dict)
    platform: Dict[str, Any] = field(default_factory=dict)
    solver_fallback: Dict[str, Any] = field(default_factory=dict)
    solver_gate: str = "block_deploy"
    allow_unfinished_deploy: bool = False
    auto_recover: bool = True
    retry_attempts: int = 1
    retry_delay_sec: int = 2
    overlay_solver_workspace: bool = True
    require_solver_completion: bool = False
    clean_workspaces: bool = False
    stages: List[PipelineStage] = field(default_factory=list)
    extra_ignored: List[str] = field(default_factory=list)
    rag: Dict[str, Any] = field(default_factory=dict)
    mcp: Dict[str, Any] = field(default_factory=dict)


def _safe_mkdir(path: str) -> None:
    if path:
        os.makedirs(path, exist_ok=True)


def _read_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    return data if isinstance(data, dict) else {}


def _normalise_stage(entry: Dict[str, Any]) -> PipelineStage:
    name = str(entry.get("name") or "").strip()
    if not name:
        raise ValueError("Pipeline stage missing name")
    if not is_single_name(name):
        raise ValueError(f"Pipeline stage name must be a single folder name: {name!r}")
    return PipelineStage(
        name=name,
        description=str(entry.get("description") or "").strip(),
        kind=str(entry.get("kind") or entry.get("category") or "").strip().lower(),
        workspace_mode=str(entry.get("workspace_mode") or entry.get("workspace") or "copy").strip().lower(),
        commands=list(entry.get("commands") or []),
        env={str(k): str(v) for k, v in (entry.get("env") or {}).items()},
        requires_approval=bool(entry.get("requires_approval") or False),
        approval_file=entry.get("approval_file"),
        requires_solver_completion=bool(entry.get("requires_solver_completion") or False),
        artifacts=list(entry.get("artifacts") or []),
        timeout_sec=int(entry.get("timeout_sec") or 900),
        allow_failure=bool(entry.get("allow_failure") or False),
        enabled=bool(entry.get("enabled", True)),
        retry_attempts=int(entry.get("retry_attempts") or 0),
        retry_delay_sec=int(entry.get("retry_delay_sec") or 0),
        auto_recover=entry.get("auto_recover"),
        rag=entry.get("rag") if isinstance(entry.get("rag"), dict) else {},
        mcp_calls=[
            item for item in (entry.get("mcp_calls") or entry.get("mcp") or []) if isinstance(item, dict)
        ],
        remediation=list(entry.get("remediation") or []),
    )


def load_pipeline_config(path: str) -> PipelineConfig:
    raw = _read_json(path)
    stages = []
    for entry in raw.get("stages") or []:
        if not isinstance(entry, dict):
            continue
        stages.append(_normalise_stage(entry))
    if not stages:
        raise ValueError("Pipeline config requires at least one stage")

    return PipelineConfig(
        output_dir=str(raw.get("output_dir") or DEFAULT_OUTPUT_DIR),
        workspace_root=raw.get("workspace_root"),
        artifacts_root=raw.get("artifacts_root"),
        approvals=raw.get("approvals") or {},
        versioning=raw.get("versioning") or {},
        vcs=raw.get("vcs") or {},
        github_actions=raw.get("github_actions") or {},
        platform=raw.get("platform") or {},
        solver_fallback=raw.get("solver_fallback") or {},
        solver_gate=str(raw.get("solver_gate") or "block_deploy").strip().lower(),
        allow_unfinished_deploy=bool(raw.get("allow_unfinished_deploy", False)),
        auto_recover=bool(raw.get("auto_recover", True)),
        retry_attempts=int(raw.get("retry_attempts") or 1),
        retry_delay_sec=int(raw.get("retry_delay_sec") or 2),
        overlay_solver_workspace=bool(raw.get("overlay_solver_workspace", True)),
        require_solver_completion=bool(raw.get("require_solver_completion", False)),
        clean_workspaces=bool(raw.get("clean_workspaces", False)),
        stages=stages,
        extra_ignored=list(raw.get("extra_ignored") or []),
        rag=raw.get("rag") or {},
        mcp=raw.get("mcp") or {},
    )


def _resolve_path(root: str, value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    if os.path.isabs(value):
        return value
    return os.path.normpath(os.path.join(root, value))


def _safe_version(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return cleaned if is_single_name(cleaned) else "unknown"


def _git_version(project_root: str) -> Optional[str]:
    commands = [
        ["git", "-C", project_root, "describe", "--tags", "--always", "--dirty"],
        ["git", "-C", project_root, "rev-parse", "--short", "HEAD"],
    ]
    for cmd in commands:
        try:
            result = run_git(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except Exception:
            continue
        if result.returncode == 0:
            text = (result.stdout or "").strip()
            if text:
                return text
    return None


def _compute_version(project_root: str, versioning: Dict[str, Any]) -> str:
    strategy = str(versioning.get("strategy") or "git_or_timestamp").strip().lower()
    version = None
    if strategy in {"git", "git_or_timestamp", "git-or-timestamp"}:
        version = _git_version(project_root)
    if not version:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        version = stamp
    prefix = str(versioning.get("prefix") or "").strip()
    if prefix:
        version = f"{prefix}{version}"
    return _safe_version(version)


def _write_version_file(
    version: str,
    *,
    versioning: Dict[str, Any],
    paths: ConfigPaths,
    output_dir: str,
) -> Optional[str]:
    if not versioning.get("write_file"):
        return None
    file_path = versioning.get("file")
    if not file_path:
        return None
    location = str(versioning.get("location") or "output").strip().lower()
    base = paths.project_root if location == "project" else output_dir
    target = paths.resolve(file_path, base=base)
    if not target:
        return None
    _safe_mkdir(os.path.dirname(target))
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(version + "\n")
    return target


def _build_ignore(project_root: str, output_dir: str, extra_ignored: List[str]):
    ignored = set(DEFAULT_IGNORED_DIRS)
    ignored.update({DEFAULT_OUTPUT_DIR})
    for item in extra_ignored:
        if item:
            ignored.add(item)

    # Ignore the top-level output directory if it lives under the project root
    if output_dir:
        try:
            rel = os.path.relpath(output_dir, project_root)
        except Exception:
            rel = None
        if rel and not rel.startswith(".."):
            top = rel.split(os.sep)[0]
            ignored.add(top)

    def _ignore(dirpath: str, entries: List[str]) -> List[str]:
        return [entry for entry in entries if entry in ignored]

    return _ignore


def _drop_link_that_leads_out(path: str, roots: Tuple[str, ...]) -> None:
    """Remove a link at the place of a file that is about to be written."""

    if os.path.islink(path) and resolve_project_file(roots[0], path, extra_roots=roots[1:], log=False) is None:
        os.unlink(path)


def _leads_back(path: str, src: str, real_dest: str, own: List[str]) -> bool:
    """Whether copying the folder ``path`` would copy a copy, or never end.

    That is an own folder of the pipeline, the part of it that leads to the
    destination, or a link to a folder that the copy is already in.
    """

    if not os.path.isdir(path):
        return False
    real = os.path.realpath(path)
    if real in own:
        return True
    if (is_within(real, real_dest) or is_within(real_dest, real)) and any(is_within(folder, real) for folder in own):
        return True
    parent = path
    while os.path.islink(path) and parent != src:
        parent = os.path.dirname(parent)
        if os.path.realpath(parent) == real:
            return True
    return False


def _copy_tree(src: str, dest: str, ignore=None, *, project_root: str, own: Tuple[str, ...]) -> None:
    """Copy a folder over ``dest`` without writing through links that lead out.

    ``own`` are the folders that the pipeline fills. They are not copied, also
    not through a link, so a copy never contains itself.
    """

    src = os.path.normpath(src)
    real_dest = os.path.realpath(dest)
    own_folders = [os.path.realpath(folder) for folder in own]

    def _ignore(dirpath: str, entries: List[str]) -> List[str]:
        left_out = set(ignore(dirpath, entries)) if ignore else set()
        target = os.path.normpath(os.path.join(dest, os.path.relpath(dirpath, src)))
        for entry in entries:
            if entry in left_out:
                continue
            if _leads_back(os.path.join(dirpath, entry), src, real_dest, own_folders):
                left_out.add(entry)
            else:
                _drop_link_that_leads_out(os.path.join(target, entry), (dest, project_root))
        return list(left_out)

    shutil.copytree(src, dest, ignore=_ignore, dirs_exist_ok=True)


def _trim_output(text: str, limit: int = 4000) -> str:
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _read_text_file(path: str, max_bytes: int) -> str:
    try:
        with open(path, "rb") as handle:
            data = handle.read(max_bytes)
        return data.decode("utf-8", errors="ignore")
    except Exception:
        return ""


def _resolve_rag_documents(
    project_root: str,
    rag_cfg: Dict[str, Any],
    ignored_dirs: List[str],
) -> List[RagDocument]:
    max_docs = int(rag_cfg.get("max_docs") or 40)
    max_bytes = int(rag_cfg.get("max_doc_bytes") or 400000)
    docs: List[RagDocument] = []
    sources = rag_cfg.get("sources") or []
    if isinstance(sources, dict):
        sources = [sources]
    if isinstance(sources, str):
        sources = [sources]

    def _add_doc(source: str, text: str) -> None:
        if not text:
            return
        doc_id = f"doc-{len(docs) + 1:03d}"
        docs.append(RagDocument(doc_id=doc_id, source=source, text=text, metadata={}))

    for entry in sources:
        if len(docs) >= max_docs:
            break
        if isinstance(entry, str):
            path = entry
            abs_path = path if os.path.isabs(path) else os.path.join(project_root, path)
            if not os.path.isfile(abs_path):
                continue
            text = _read_text_file(abs_path, max_bytes)
            rel = os.path.relpath(abs_path, project_root)
            _add_doc(rel, text)
            continue
        if isinstance(entry, dict):
            text = str(entry.get("text") or "").strip()
            name = str(entry.get("name") or entry.get("source") or "").strip()
            if text:
                source = name or f"inline-{len(docs) + 1:02d}"
                _add_doc(source, text)
                continue
            path = entry.get("path")
            if path:
                abs_path = path if os.path.isabs(path) else os.path.join(project_root, str(path))
                if not os.path.isfile(abs_path):
                    continue
                text = _read_text_file(abs_path, max_bytes)
                rel = os.path.relpath(abs_path, project_root)
                _add_doc(rel, text)

    auto_sources = bool(rag_cfg.get("auto_sources", True))
    if auto_sources and len(docs) < max_docs:
        patterns = [
            "readme",
            "changelog",
            "release",
            "runbook",
            "deploy",
            "notes",
            "requirements",
            "spec",
            "docs",
        ]
        allowed_exts = {
            ".md",
            ".txt",
            ".rst",
            ".adoc",
            ".yml",
            ".yaml",
            ".json",
        }
        ignored = set(ignored_dirs or [])
        for dirpath, dirnames, filenames in os.walk(project_root):
            dirnames[:] = [d for d in dirnames if d not in ignored and not d.startswith(".")]
            for filename in filenames:
                if len(docs) >= max_docs:
                    break
                lower = filename.lower()
                if not any(token in lower for token in patterns):
                    continue
                ext = os.path.splitext(lower)[1]
                if ext and ext not in allowed_exts:
                    continue
                abs_path = os.path.join(dirpath, filename)
                try:
                    if os.path.getsize(abs_path) > max_bytes:
                        continue
                except Exception:
                    continue
                text = _read_text_file(abs_path, max_bytes)
                rel = os.path.relpath(abs_path, project_root)
                _add_doc(rel, text)
            if len(docs) >= max_docs:
                break
    return docs


def _build_rag_index(
    project_root: str,
    rag_cfg: Dict[str, Any],
    ignored_dirs: List[str],
) -> Tuple[Optional[RagIndex], Dict[str, Any]]:
    if not rag_cfg or not rag_cfg.get("enabled", False):
        return None, {}
    docs = _resolve_rag_documents(project_root, rag_cfg, ignored_dirs)
    if not docs:
        return None, {"documents": 0, "chunks": 0, "sources": []}
    chunk_size = int(rag_cfg.get("chunk_size") or 1200)
    chunk_overlap = int(rag_cfg.get("chunk_overlap") or 200)
    max_chunks = rag_cfg.get("max_chunks")
    max_chunks = int(max_chunks) if max_chunks is not None else None
    index = RagIndex.build(
        name=str(rag_cfg.get("name") or "delivery"),
        documents=docs,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        max_chunks=max_chunks,
    )
    meta = {
        "documents": len(docs),
        "chunks": len(index.chunks),
        "sources": [doc.source for doc in docs],
    }
    return index, meta


def _write_rag_context(
    *,
    paths: ConfigPaths,
    output_dir: str,
    stage_name: str,
    query: str,
    matches: List[Dict[str, Any]],
    context: str,
    context_file: Optional[str],
) -> Dict[str, Any]:
    rag_root = paths.own(output_dir, "rag")
    _safe_mkdir(rag_root)
    context_path = paths.resolve(context_file, base=output_dir) or paths.own(rag_root, f"{stage_name}_context.md")
    meta_path = paths.own(rag_root, f"{stage_name}_matches.json")
    with open(context_path, "w", encoding="utf-8") as handle:
        handle.write(context.strip() + "\n")
    with open(meta_path, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "query": query,
                "matches": matches,
            },
            handle,
            indent=2,
        )
    return {"context_path": context_path, "meta_path": meta_path}


def _stage_rag_context(
    *,
    stage: PipelineStage,
    rag_index: Optional[RagIndex],
    rag_cfg: Dict[str, Any],
    paths: ConfigPaths,
    output_dir: str,
) -> Dict[str, Any]:
    stage_cfg = stage.rag if isinstance(stage.rag, dict) else {}
    if not rag_index or not stage_cfg:
        return {"status": "skipped"}
    query = stage_cfg.get("query") or rag_cfg.get("default_query") or ""
    if isinstance(query, list):
        query = " ".join([str(item) for item in query if item])
    query = str(query).strip()
    if not query:
        return {"status": "skipped"}
    top_k = int(stage_cfg.get("top_k") or rag_cfg.get("top_k") or 4)
    min_score = float(stage_cfg.get("min_score") or rag_cfg.get("min_score") or 0.0)
    matches = rag_index.search(query, limit=top_k, min_score=min_score)
    match_payload = [
        {
            "chunk_id": m.chunk_id,
            "source": m.source,
            "score": round(m.score, 4),
            "metadata": m.metadata,
            "text": m.text,
        }
        for m in matches
    ]
    context = "\n\n".join([f"[{m.source}]\n{m.text}" for m in matches])
    files = _write_rag_context(
        paths=paths,
        output_dir=output_dir,
        stage_name=stage.name,
        query=query,
        matches=match_payload,
        context=context,
        context_file=stage_cfg.get("context_file"),
    )
    return {
        "status": "ok",
        "query": query,
        "matches": match_payload,
        "context_path": files.get("context_path"),
        "meta_path": files.get("meta_path"),
    }


def _render_template(value: Any, context: Dict[str, Any]) -> Any:
    if isinstance(value, str):
        try:
            return value.format(**context)
        except Exception:
            return value
    if isinstance(value, list):
        return [_render_template(item, context) for item in value]
    if isinstance(value, dict):
        return {key: _render_template(val, context) for key, val in value.items()}
    return value


def _config_secret(name: str, *, purpose: str) -> Optional[str]:
    """Resolve a token that the delivery config names by variable.

    The delivery config comes from the user's repository.  Inside a Refiner
    job it may only name the user's own secrets (Credentials Vault or per-job
    secrets), which the job runner exports as ``REFINER_USER_SECRET__<NAME>``.
    Otherwise a config could send a platform credential such as the Gail
    token to a server of its choosing (REFINER-G02): an MCP server's
    ``base_url`` or the GitHub Actions gate's ``api_base_url`` are both set
    by the same config.  Outside a job (local CLI use) any name is allowed.
    """
    value = job_user_secret(name)
    if value is None and in_refiner_job():
        logger.warning("%s %s is not one of the job's own secrets; ignored", purpose, name)
    return value


def _resolve_mcp_servers(mcp_cfg: Dict[str, Any]) -> Dict[str, MCPServerConfig]:
    if not mcp_cfg:
        return {}
    if mcp_cfg.get("enabled") is False:
        return {}
    servers_cfg = mcp_cfg.get("servers") or []
    servers: Dict[str, MCPServerConfig] = {}
    for entry in servers_cfg:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        base_url = str(entry.get("base_url") or "").strip()
        if not name or not base_url:
            continue
        auth_type = str(entry.get("auth_type") or "bearer").strip().lower()
        auth_token = entry.get("auth_token")
        auth_env = entry.get("auth_token_env")
        if not auth_token and auth_env:
            auth_token = _config_secret(str(auth_env), purpose="MCP auth_token_env")
        headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else None
        timeout = int(entry.get("timeout") or mcp_cfg.get("timeout") or 20)
        servers[name] = MCPServerConfig(
            name=name,
            base_url=base_url,
            auth_type=auth_type,
            auth_token=auth_token,
            headers=headers,
            timeout=timeout,
        )
    return servers


def _run_mcp_calls(
    *,
    calls: List[Dict[str, Any]],
    when: str,
    allow_run: bool,
    servers: Dict[str, MCPServerConfig],
    context: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], bool]:
    results: List[Dict[str, Any]] = []
    failed = False
    for entry in calls or []:
        if not isinstance(entry, dict):
            continue
        call_when = str(entry.get("when") or "pre").strip().lower()
        if call_when not in {when, "both"}:
            continue
        name = str(entry.get("name") or entry.get("tool") or "").strip()
        server_name = str(entry.get("server") or "").strip()
        tool = str(entry.get("tool") or "").strip()
        required = bool(entry.get("required", False))
        allow_failure = bool(entry.get("allow_failure", False))
        result = {
            "name": name or tool,
            "server": server_name,
            "tool": tool,
            "when": call_when,
            "status": "planned",
            "duration_sec": 0.0,
        }
        if not server_name or not tool:
            result["status"] = "invalid"
            result["error"] = "server and tool are required"
            results.append(result)
            if required and not allow_failure:
                failed = True
            continue
        server = servers.get(server_name)
        if not server:
            result["status"] = "skipped_missing_server"
            result["error"] = "server not configured"
            results.append(result)
            if required and not allow_failure:
                failed = True
            continue
        arguments = entry.get("arguments") if isinstance(entry.get("arguments"), dict) else {}
        arguments = _render_template(arguments, context)
        if not allow_run:
            results.append(result)
            continue
        started = time.time()
        try:
            client = MCPClient(server)
            client.initialize({"name": "delivery_pipeline"})
            response = client.call_tool(tool, arguments or {})
            payload_text = json.dumps(response, ensure_ascii=True)
            result["status"] = "ok"
            if len(payload_text) > 4000:
                result["response_excerpt"] = payload_text[:4000] + "..."
                result["response_truncated"] = True
            else:
                result["response"] = response
        except Exception as exc:
            result["status"] = "failed"
            result["error"] = str(exc)
            if not allow_failure:
                failed = True
        result["duration_sec"] = round(time.time() - started, 2)
        results.append(result)
    return results, failed


def _tail_output(text: str, max_lines: int = 20, max_chars: int = 800) -> str:
    if not text:
        return ""
    lines = text.strip().splitlines()
    tail = "\n".join(lines[-max_lines:])
    if len(tail) <= max_chars:
        return tail
    return tail[-max_chars:]


def _run_command(
    command: str,
    *,
    workdir: str,
    env: Dict[str, str],
    timeout_sec: int,
    stage_name: Optional[str] = None,
    attempt: Optional[int] = None,
) -> Dict[str, Any]:
    started = time.time()
    result = {
        "command": command,
        "exit_code": None,
        "status": "error",
        "stdout": "",
        "stderr": "",
        "stdout_tail": "",
        "stderr_tail": "",
        "duration_sec": 0.0,
    }
    attempt_note = f" attempt={attempt}" if isinstance(attempt, int) else ""
    stage_note = f" stage={stage_name}" if stage_name else ""
    logger.info("Delivery command%s%s: %s", stage_note, attempt_note, command)
    try:
        # Stage commands come from the repository's pipeline config: run them
        # with the caller's allowlisted env, a process-group timeout and
        # resource limits (REFINER-G02).
        completed = run_bounded(
            command,
            shell=True,
            cwd=workdir,
            env=env,
            timeout=timeout_sec,
        )
        result["exit_code"] = completed.returncode
        result["stdout"] = _trim_output(completed.stdout)
        result["stderr"] = _trim_output(completed.stderr)
        result["stdout_tail"] = _tail_output(completed.stdout)
        result["stderr_tail"] = _tail_output(completed.stderr)
        result["status"] = "ok" if completed.returncode == 0 else "failed"
    except Exception as exc:
        result["stderr"] = _trim_output(str(exc))
        result["stderr_tail"] = _tail_output(str(exc))
        result["status"] = "error"
    result["duration_sec"] = round(time.time() - started, 2)
    if result["status"] != "ok":
        tail = result.get("stderr_tail") or result.get("stdout_tail") or ""
        logger.warning(
            "Delivery command failed%s%s: exit=%s stderr=%s",
            stage_note,
            attempt_note,
            result.get("exit_code"),
            tail,
        )
    return result


def _stage_workspace_problem(
    stage: PipelineStage,
    *,
    project_root: str,
    workspace_root: str,
    version: str,
    clean_workspaces: bool,
) -> Optional[str]:
    """Return why the workspace of a stage must not be used, or None."""

    if stage.workspace_mode == "project":
        return None
    if clean_workspaces:
        if path_without_links(workspace_root, version, stage.name) is None:
            return "stage stopped: there is a link in the path of its workspace, so the workspace is not deleted"
    elif not resolve_project_file(
        workspace_root, os.path.join(version, stage.name), extra_roots=(project_root,), log=False
    ):
        return "stage stopped: a link in the path of its workspace leads out of the workspace folder"
    return None


def _resolve_stage_workspace(
    stage: PipelineStage,
    *,
    project_root: str,
    output_dir: str,
    workspace_root: str,
    version: str,
    clean_workspaces: bool,
    ignore,
    overlay_root: Optional[str],
    overlay_enabled: bool,
) -> Tuple[str, List[str]]:
    notes: List[str] = []
    if stage.workspace_mode == "project":
        if overlay_enabled and overlay_root:
            notes.append("overlay solver workspace onto project root is disabled by default")
        return project_root, notes

    stage_dir = os.path.join(workspace_root, version, stage.name)
    if clean_workspaces and os.path.exists(stage_dir):
        # Checked again right before the folder is deleted.
        existing = path_without_links(workspace_root, version, stage.name)
        if existing is None:
            raise RuntimeError("There is a link in the path of the stage workspace; it is not deleted.")
        shutil.rmtree(existing)
        notes.append("cleaned existing workspace")

    _safe_mkdir(stage_dir)
    own = (output_dir, workspace_root)
    _copy_tree(project_root, stage_dir, ignore, project_root=project_root, own=own)
    notes.append("copied project into workspace")

    if overlay_enabled and overlay_root and os.path.isdir(overlay_root):
        _copy_tree(overlay_root, stage_dir, ignore, project_root=project_root, own=own)
        notes.append("overlayed solver workspace")

    return stage_dir, notes


def _collect_artifacts(
    stage: PipelineStage,
    *,
    project_root: str,
    workspace: str,
    artifacts_root: str,
    version: str,
) -> List[Dict[str, str]]:
    collected: List[Dict[str, str]] = []
    if not stage.artifacts:
        return collected
    roots = (project_root,)
    stage_root = resolve_project_dir(artifacts_root, os.path.join(version, stage.name), extra_roots=roots)
    for item in stage.artifacts:
        rel_path = str(item).strip()
        if not rel_path:
            continue
        source = os.path.join(workspace, rel_path)
        if not os.path.exists(source):
            collected.append({"path": rel_path, "status": "missing"})
            continue
        source = resolve_project_file(workspace, rel_path, extra_roots=roots)
        name = os.path.relpath(os.path.join(workspace, rel_path), workspace)
        dest = None
        if source and stage_root and name.split(os.sep)[0] != os.pardir:
            dest = resolve_project_dir(stage_root, os.path.dirname(name), extra_roots=roots)
        if not dest:
            collected.append({"path": rel_path, "status": "skipped"})
            continue
        dest = os.path.normpath(os.path.join(dest, os.path.basename(name)))
        _safe_mkdir(os.path.dirname(dest))
        _drop_link_that_leads_out(dest, (stage_root, project_root))
        if os.path.isdir(source):
            _copy_tree(source, dest, project_root=project_root, own=(artifacts_root,))
        else:
            shutil.copy2(source, dest)
        collected.append({"path": rel_path, "status": "copied", "dest": dest})
    return collected


def _candidate_requirements_files(workspace: str) -> Optional[str]:
    if not workspace or not os.path.isdir(workspace):
        return None
    priority = [
        "requirements.txt",
        "requirements-dev.txt",
        "requirements-dev.in",
        "requirements.in",
        "requirements-test.txt",
        "req.txt",
    ]
    for name in priority:
        candidate = os.path.join(workspace, name)
        if os.path.isfile(candidate):
            return name
    try:
        for name in sorted(os.listdir(workspace)):
            if name.startswith("requirements") and name.endswith(".txt"):
                return name
            if name.startswith("req") and name.endswith(".txt"):
                return name
    except Exception:
        return None
    return None


def _project_packaging_signals(workspace: str) -> Dict[str, bool]:
    def _exists(name: str) -> bool:
        return os.path.isfile(os.path.join(workspace, name))

    has_pyproject = _exists("pyproject.toml")
    has_poetry = False
    if has_pyproject:
        try:
            with open(os.path.join(workspace, "pyproject.toml"), "r", encoding="utf-8", errors="ignore") as handle:
                text = handle.read(4096)
            has_poetry = "[tool.poetry]" in text
        except Exception:
            has_poetry = False

    return {
        "pyproject": has_pyproject,
        "poetry": has_poetry or _exists("poetry.lock"),
        "pipfile": _exists("Pipfile"),
        "setup_py": _exists("setup.py"),
        "setup_cfg": _exists("setup.cfg"),
        "package_json": _exists("package.json"),
    }


def _plan_recovery(
    *,
    command: str,
    result: Dict[str, Any],
    workspace: str,
) -> Optional[Dict[str, Any]]:
    text = ((result.get("stdout") or "") + "\n" + (result.get("stderr") or "")).lower()
    recovery: Dict[str, Any] = {"reason": "", "commands": []}

    venv_path = _find_workspace_venv(workspace)
    python_exec = os.path.join(venv_path, "bin", "python") if venv_path else "python"
    pip_cmd = f"{python_exec} -m pip"
    packaging = _project_packaging_signals(workspace)
    lang_info = detect_languages(workspace)
    languages = set(lang_info.get("languages") or [])
    python_signals = bool(
        packaging.get("pyproject")
        or packaging.get("setup_py")
        or packaging.get("setup_cfg")
        or packaging.get("pipfile")
        or "python" in languages
    )

    if python_signals and (".venv/bin/python" in command or ".venv\\scripts\\python" in command.lower()):
        venv_candidate = os.path.join(workspace, ".venv", "bin", "python")
        if not os.path.exists(venv_candidate):
            recovery["reason"] = "missing venv"
            recovery["commands"] = [
                "python -m venv .venv",
                "python -m ensurepip --upgrade",
                f"{pip_cmd} install -U pip setuptools wheel",
            ]
            return recovery

    if python_signals and ("no module named pip" in text or "pip: command not found" in text):
        recovery["reason"] = "pip missing"
        recovery["commands"] = [
            "python -m ensurepip --upgrade",
            f"{pip_cmd} install -U pip setuptools wheel",
        ]
        return recovery

    if python_signals and (
        "could not open requirements file" in text
        or ("no such file or directory" in text and "requirements" in text)
    ):
        req_file = _candidate_requirements_files(workspace)
        if req_file:
            recovery["reason"] = "requirements file missing; fallback to available requirements"
            recovery["commands"] = [f"{pip_cmd} install -r {req_file}"]
            return recovery
        if packaging["poetry"]:
            recovery["reason"] = "requirements missing; poetry project detected"
            commands = []
            if shutil.which("poetry") is None:
                commands.append(f"{pip_cmd} install -U poetry")
            commands.append("poetry install")
            recovery["commands"] = commands
            return recovery
        if packaging["pipfile"]:
            recovery["reason"] = "requirements missing; pipenv project detected"
            commands = []
            if shutil.which("pipenv") is None:
                commands.append(f"{pip_cmd} install -U pipenv")
            commands.append("pipenv install --dev")
            recovery["commands"] = commands
            return recovery
        if packaging["pyproject"] or packaging["setup_py"] or packaging["setup_cfg"]:
            recovery["reason"] = "requirements missing; install project package"
            recovery["commands"] = [f"{pip_cmd} install -e ."]
            return recovery

    if python_signals and ("no module named pytest" in text or "pytest: command not found" in text):
        recovery["reason"] = "pytest missing"
        req_file = _candidate_requirements_files(workspace)
        if req_file:
            recovery["commands"] = [f"{pip_cmd} install -r {req_file}"]
        else:
            recovery["commands"] = [f"{pip_cmd} install -U pytest"]
        return recovery

    if python_signals and (
        "no module named" in text
        and ("pip install" in command or "-m pytest" in command or "pytest" in command)
    ):
        if packaging["pyproject"] or packaging["setup_py"] or packaging["setup_cfg"]:
            recovery["reason"] = "dependency missing; install project package"
            recovery["commands"] = [f"{pip_cmd} install -e ."]
            return recovery
        req_file = _candidate_requirements_files(workspace)
        if req_file:
            recovery["reason"] = "dependency missing; reinstall requirements"
            recovery["commands"] = [f"{pip_cmd} install -r {req_file}"]
            return recovery

    if python_signals and ("error: invalid command 'bdist_wheel'" in text or "bdist_wheel" in text):
        recovery["reason"] = "wheel missing"
        recovery["commands"] = [f"{pip_cmd} install -U wheel"]
        return recovery

    if python_signals and "poetry: command not found" in text and packaging["poetry"]:
        recovery["reason"] = "poetry missing"
        recovery["commands"] = [f"{pip_cmd} install -U poetry", "poetry install"]
        return recovery

    if python_signals and "pipenv: command not found" in text and packaging["pipfile"]:
        recovery["reason"] = "pipenv missing"
        recovery["commands"] = [f"{pip_cmd} install -U pipenv", "pipenv install --dev"]
        return recovery

    if "pytest" in command and ("failed" in text or "error" in text) and "--lf" not in command:
        recovery["reason"] = "pytest failure; retry last failed tests"
        recovery["commands"] = [command + " --lf"]
        return recovery

    if ("go: command not found" in text or "go: not found" in text) and "go" in languages:
        recovery["reason"] = "go toolchain missing"
        recovery["commands"] = []
        return recovery

    if ("cargo: command not found" in text or "rustc: command not found" in text) and "rust" in languages:
        recovery["reason"] = "rust toolchain missing"
        recovery["commands"] = []
        return recovery

    if ("gcc: command not found" in text or "g++: command not found" in text) and ("c" in languages or "cpp" in languages):
        recovery["reason"] = "c/c++ toolchain missing"
        recovery["commands"] = []
        return recovery

    if ("gfortran: command not found" in text or "fortran: command not found" in text) and "fortran" in languages:
        recovery["reason"] = "fortran toolchain missing"
        recovery["commands"] = []
        return recovery

    if ("fpc: command not found" in text or "pascal: command not found" in text) and "pascal" in languages:
        recovery["reason"] = "pascal toolchain missing"
        recovery["commands"] = []
        return recovery

    if packaging["package_json"] and ("npm: command not found" in text or "node: command not found" in text):
        recovery["reason"] = "node tooling missing"
        recovery["commands"] = []
        return recovery

    return None


def _classify_failure(command: str, result: Dict[str, Any]) -> Dict[str, str]:
    stdout = result.get("stdout") or ""
    stderr = result.get("stderr") or ""
    combined = (stdout + "\n" + stderr).lower()
    summary = _tail_output(stdout or stderr)

    if "timed out" in combined or "timeout" in combined:
        return {"failure_type": "timeout", "failure_summary": summary}
    if "permission denied" in combined:
        return {"failure_type": "permission_denied", "failure_summary": summary}
    if "pytest" in command:
        if "no module named" in combined or "importerror" in combined:
            return {"failure_type": "pytest_import_error", "failure_summary": summary}
        if "failed" in combined or "errors" in combined or "error" in combined:
            return {"failure_type": "test_failure", "failure_summary": summary}
    if "no such file or directory" in combined:
        return {"failure_type": "missing_file", "failure_summary": summary}
    if "command not found" in combined:
        return {"failure_type": "missing_command", "failure_summary": summary}
    return {"failure_type": "unknown", "failure_summary": summary}


def _write_solver_context(
    *,
    paths: ConfigPaths,
    output_dir: str,
    project_root: str,
    solver_workspace: Optional[str],
    stage_name: str,
    command: str,
    failure_type: str,
    failure_summary: str,
) -> str:
    context_dir = paths.own(output_dir, "solver_context")
    _safe_mkdir(context_dir)
    filename = f"{stage_name}_failure_context.md"
    path = paths.own(context_dir, filename)
    focus = _focus_files_from_failure(project_root, failure_summary or "")
    focus_files = focus.get("focus_files") or []
    req_ids = focus.get("req_ids") or []
    hints = focus.get("hints") or []
    recent_git = _recent_git_changes(project_root)
    recent_workspace = _recent_solver_workspace_changes(solver_workspace)
    focus_block = ""
    if focus_files or req_ids or hints:
        lines = ["Focus hints:"]
        if req_ids:
            lines.append(f"- Requirement IDs: {', '.join(req_ids)}")
        if hints:
            lines.append(f"- Symbols: {', '.join(hints)}")
        if focus_files:
            lines.append("- Files/excerpts:")
            for item in focus_files[:4]:
                entry = f"  - {item.get('path')}"
                if item.get("line"):
                    entry += f":{item.get('line')}"
                lines.append(entry)
                excerpt = (item.get("excerpt") or "").strip()
                if excerpt:
                    excerpt_lines = "\n".join(f"    {line}" for line in excerpt.splitlines()[:6])
                    lines.append(excerpt_lines)
        focus_block = "\n".join(lines) + "\n\n"
    recent_block = ""
    if recent_git or recent_workspace:
        lines = ["Recent change hints (for prioritization):"]
        if recent_git:
            lines.append("- git status/diff:")
            for path in recent_git:
                lines.append(f"  - {path}")
        if recent_workspace:
            lines.append("- recent workspace files:")
            for recent_path in recent_workspace[:6]:
                lines.append(f"  - {recent_path}")
        recent_block = "\n".join(lines) + "\n\n"
    content = (
        "# Delivery pipeline solver context\n\n"
        f"Stage: {stage_name}\n"
        f"Command: `{command}`\n"
        f"Failure type: {failure_type}\n\n"
        "Failure summary:\n\n"
        f"{failure_summary}\n\n"
        f"{focus_block}"
        f"{recent_block}"
        "Objective:\n"
        "- Fix the failing build/tests in the project source code.\n"
        "- Prefer minimal, targeted changes.\n"
        "- Do not alter tests unless absolutely required by requirements.\n"
    )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
    return path


def _extract_req_ids(text: str) -> List[str]:
    if not text:
        return []
    return sorted({match.group(0) for match in re.finditer(r"\b(?:GLOBAL-)?REQ-\d+", text, re.IGNORECASE)})


def _extract_paths(text: str) -> List[Dict[str, str]]:
    if not text:
        return []
    pattern = re.compile(
        r"(?<![\w./\\-])"
        r"(?P<path>[\w./\\-]+\.(?:py|rs|go|c|cc|cpp|cxx|h|hpp|hxx|js|ts|tsx|jsx|java|cs|rb|php|sh|ps1)):(?P<line>\d+)",
        re.IGNORECASE,
    )
    results = []
    for match in pattern.finditer(text):
        results.append({"path": match.group("path"), "line": match.group("line")})
    # de-dupe by path
    seen = set()
    deduped = []
    for item in results:
        path = item["path"]
        if path in seen:
            continue
        seen.add(path)
        deduped.append(item)
    return deduped


def _extract_symbol_hints(text: str) -> List[str]:
    if not text:
        return []
    hints = set()
    attr = re.search(r"AttributeError: '([^']+)' object has no attribute '([^']+)'", text)
    if attr:
        hints.add(attr.group(1))
        hints.add(attr.group(2))
    name_err = re.search(r"NameError: name '([^']+)' is not defined", text)
    if name_err:
        hints.add(name_err.group(1))
    for match in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", text):
        token = match.group(1)
        if len(token) >= 4 and token[0].isupper():
            hints.add(token)
    return sorted(hints)


def _looks_like_requirements_doc(path: str) -> bool:
    if not path:
        return False
    ext = os.path.splitext(path)[1].lower()
    doc_exts = {
        ".md",
        ".txt",
        ".rst",
        ".adoc",
        ".pdf",
        ".docx",
        ".odt",
        ".html",
        ".htm",
        ".json",
        ".yaml",
        ".yml",
    }
    code_exts = {
        ".py",
        ".rs",
        ".go",
        ".c",
        ".cc",
        ".cpp",
        ".cxx",
        ".h",
        ".hpp",
        ".hxx",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",
        ".java",
        ".cs",
        ".rb",
        ".php",
        ".sh",
        ".ps1",
    }
    if ext in doc_exts:
        return True
    if ext in code_exts:
        return False
    if not ext:
        return True
    basename = os.path.basename(path).lower()
    return "requirement" in basename or "spec" in basename


def _cap_excerpt(text: str) -> str:
    """Keep an excerpt readable: a line of generated code can be a whole file."""

    lines = (text or "").strip().splitlines()[:6]
    return "\n".join(line if len(line) <= 240 else line[:240] + "..." for line in lines)


def _path_in_project(project_root: str, raw_path: str) -> Optional[str]:
    """Return a path from a failure text relative to the project, or None.

    A failure text can name any file, such as a library of the interpreter.
    Only files of the project, with links resolved, are shown to the solver.
    """

    root = os.path.realpath(project_root)
    path = os.path.realpath(os.path.join(root, raw_path))
    if not path.startswith(root + os.sep):
        return None
    return os.path.relpath(path, root)


def _excerpt_for_path(path: str, line: Optional[int]) -> str:
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            lines = handle.readlines()
    except Exception:
        return ""
    if not lines:
        return ""
    idx = (line - 1) if line and line > 0 else 0
    start = max(idx - 3, 0)
    end = min(idx + 3, len(lines))
    return _cap_excerpt("".join(lines[start:end]))


def _focus_files_from_failure(project_root: str, summary: str) -> Dict[str, Any]:
    paths = _extract_paths(summary)
    req_ids = _extract_req_ids(summary)
    hints = _extract_symbol_hints(summary)
    focus_files: Dict[str, Dict[str, Any]] = {}

    for entry in paths:
        path = _path_in_project(project_root, entry["path"])
        if path is None or path in focus_files:
            continue
        if len(focus_files) >= 4:
            break
        line = int(entry["line"])
        excerpt = _excerpt_for_path(os.path.join(project_root, path), line)
        focus_files[path] = {"path": path, "line": line, "excerpt": excerpt}

    if len(focus_files) < 4 and hints:
        try:
            repo_index = RepoIndex.build(project_root, max_files=200)
            for hint in hints:
                for match in repo_index.search(hint, limit=3):
                    if len(focus_files) >= 4:
                        break
                    if match.path not in focus_files:
                        focus_files[match.path] = {
                            "path": match.path,
                            "line": None,
                            "excerpt": _cap_excerpt(match.excerpt),
                        }
        except Exception as exc:
            logger.warning("No file hints for the failure: repository index failed: %s: %s", type(exc).__name__, exc)

    return {"focus_files": list(focus_files.values()), "req_ids": req_ids, "hints": hints}


def _recent_git_changes(project_root: str, max_files: int = 8) -> List[str]:
    if not os.path.isdir(project_root):
        return []
    try:
        result = run_git(
            ["git", "-C", project_root, "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []
    paths = []
    for line in (result.stdout or "").splitlines():
        if not line:
            continue
        path = line[3:].strip()
        if path and path not in paths:
            paths.append(path)
        if len(paths) >= max_files:
            break
    if paths:
        return paths
    try:
        result = run_git(
            ["git", "-C", project_root, "diff", "--name-only", "HEAD~1"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []
    for line in (result.stdout or "").splitlines():
        path = line.strip()
        if path and path not in paths:
            paths.append(path)
        if len(paths) >= max_files:
            break
    return paths


def _recent_solver_workspace_changes(workspace_root: Optional[str], max_files: int = 8) -> List[str]:
    if not workspace_root or not os.path.isdir(workspace_root):
        return []
    candidates: List[Tuple[float, str]] = []
    for dirpath, dirs, files in os.walk(workspace_root):
        dirs[:] = [d for d in dirs if d not in {".git", "__pycache__", ".venv", "venv", "node_modules"}]
        for filename in files:
            if filename.endswith((".py", ".rs", ".go", ".c", ".cpp", ".h", ".js", ".ts", ".tsx", ".jsx")):
                path = os.path.join(dirpath, filename)
                try:
                    mtime = os.path.getmtime(path)
                except Exception:
                    continue
                candidates.append((mtime, path))
        if len(candidates) > 2000:
            break
    candidates.sort(reverse=True)
    recent = [path for _, path in candidates[:max_files]]
    return recent


def _approval_status(
    stage: PipelineStage,
    approvals_cfg: Dict[str, str],
    paths: ConfigPaths,
    approvals_dir: str,
) -> Tuple[bool, str]:
    if not stage.requires_approval:
        return True, ""
    name = f"{stage.name}{approvals_cfg.get('default_suffix') or '.ok'}"
    if not is_single_name(name):
        name = f"{stage.name}.ok"
    return paths.approval(stage.approval_file, approvals_dir, name)


def _solver_output_dir(
    configured: Any,
    default: Optional[str],
    *,
    solver_root: str,
    paths: ConfigPaths,
) -> Optional[str]:
    """Return the configured output folder if it is allowed, else the default."""

    path = str(configured or "").strip()
    if not path:
        return default
    if os.path.isabs(path):
        return paths.resolve(path) or default
    return resolve_project_dir(solver_root, path) or default


def _load_project_solution(path: str) -> Optional[Dict[str, Any]]:
    if not path:
        return None
    if not os.path.exists(path):
        return None
    try:
        data = _read_json(path)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _solver_ai_orchestration(data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not data:
        return {}
    ai = data.get("ai_orchestration")
    return ai if isinstance(ai, dict) else {}


def _summarize_solver_ai(
    project_solution_ai: Optional[Dict[str, Any]],
    fallback_attempts: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    attempts = fallback_attempts or []
    latest: Dict[str, Any] = {}
    attempts_with_ai = 0
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        ai = attempt.get("ai_orchestration")
        if not isinstance(ai, dict) or not ai:
            continue
        attempts_with_ai += 1
        latest = ai
    return {
        "project_solution": project_solution_ai if isinstance(project_solution_ai, dict) else {},
        "solver_fallback": {
            "attempts_with_ai": attempts_with_ai,
            "latest": latest,
        },
    }


def _solver_summary(data: Optional[Dict[str, Any]], project_root: str) -> Dict[str, Any]:
    if not data:
        return {}
    completion = data.get("completion_summary") if isinstance(data.get("completion_summary"), dict) else {}
    solver_workspace = data.get("solver_workspace")
    solver_workspace_path = None
    if isinstance(solver_workspace, str) and solver_workspace:
        solver_workspace_path = _resolve_path(project_root, solver_workspace)
    return {
        "completion_summary": completion,
        "solver_workspace": solver_workspace,
        "solver_workspace_path": solver_workspace_path,
        "needs_more_iterations": bool(completion.get("needs_more_iterations")),
        "unresolved_verification_failures": completion.get("unresolved_verification_failures") or [],
    }


def _is_deploy_stage(stage: PipelineStage) -> bool:
    if stage.requires_solver_completion:
        return True
    kind = (stage.kind or stage.name or "").strip().lower()
    deploy_kinds = {"deploy", "delivery", "release", "production", "prod", "staging", "uat"}
    return kind in deploy_kinds


def _is_production_rollout_stage(stage: PipelineStage) -> bool:
    release_kinds = {"deploy", "delivery", "release", "production", "prod", "staging", "uat", "preprod", "pre-production"}
    labels = re.split(r"[^a-z0-9-]+", f"{stage.kind or ''} {stage.name or ''}".lower())
    return bool(release_kinds.intersection(labels))


def _git_output(project_root: str, args: List[str]) -> Optional[str]:
    try:
        result = run_git(
            ["git", "-C", project_root, *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    output = (result.stdout or "").strip()
    return output or None


def _pipeline_current_branch(project_root: str) -> Optional[str]:
    return _git_output(project_root, ["rev-parse", "--abbrev-ref", "HEAD"])


def _pipeline_head_sha(project_root: str) -> Optional[str]:
    """Return the exact commit that delivery must prove in GitHub Actions."""

    return _git_output(project_root, ["rev-parse", "HEAD"])


def _pipeline_remote_url(project_root: str, remote: str) -> Optional[str]:
    if not remote:
        return None
    return _git_output(project_root, ["remote", "get-url", remote])


def _parse_github_repo_url(repo_url: str) -> Optional[Tuple[str, str]]:
    trimmed = (repo_url or "").strip().rstrip("/")
    if not trimmed:
        return None

    if trimmed.startswith("git@"):
        _, _, path = trimmed.partition(":")
    elif trimmed.startswith("https://") or trimmed.startswith("http://"):
        _, _, remainder = trimmed.partition("://")
        _, _, path = remainder.partition("/")
    else:
        return None

    owner, _, repo = path.partition("/")
    repo = repo.strip().removesuffix(".git")
    owner = owner.strip()
    if not owner or not repo:
        return None
    return owner, repo


GITHUB_DEFAULT_API_BASE = "https://api.github.com"
#: Platform variables the gate may read: GitHub token names only, so even a
#: trusted GitHub endpoint is never sent the Gail token or another credential.
_GITHUB_TOKEN_ENV_RE = re.compile(r"^(X_)?(GITHUB|GH)_[A-Z0-9_]+$")


def _github_api_base_trusted(api_base_url: str) -> bool:
    """True when ``api_base_url`` is the GitHub API the operator trusts.

    That is the public API (``https://api.github.com``) or the server's
    ``GITHUB_API_URL`` (GitHub Enterprise), compared on scheme, host, port
    and path.  A URL with user info, a query or a fragment is never trusted.
    Users cannot set ``GITHUB_API_URL`` in a job: it is not on the user
    allow-list in ``refiner.runtime.env``.
    """
    raw = str(api_base_url or "").strip()
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    if parts.query or parts.fragment or "@" in parts.netloc:
        return False
    normalized = normalize_endpoint(raw)
    if not normalized:
        return False
    trusted = {normalize_endpoint(GITHUB_DEFAULT_API_BASE)}
    configured = normalize_endpoint(os.environ.get("GITHUB_API_URL"))
    if configured:
        trusted.add(configured)
    return normalized in trusted


def _github_actions_token(cfg: Dict[str, Any], api_base_url: str = GITHUB_DEFAULT_API_BASE) -> Optional[str]:
    """Token for the GitHub Actions gate, from ``token_env`` or its fallbacks.

    The user's own secrets are tried first.  The same config chooses
    ``api_base_url``, so inside a Refiner job a server-held token follows
    only to a trusted GitHub API (:func:`_github_api_base_trusted`), and only
    from a GitHub token variable (``GITHUB_*``, ``GH_*``, ``X_GITHUB_*``).
    For any other endpoint only the user's own secrets qualify, and the gate
    queries without a token.  Outside a job (local CLI use) any name is read
    from the environment.
    """
    env_names: List[str] = []
    token_env = str(cfg.get("token_env") or "").strip()
    if token_env:
        env_names.append(token_env)
    env_names.extend(
        [
            str(name).strip()
            for name in (cfg.get("token_env_fallbacks") or ["GITHUB_TOKEN", "GH_TOKEN", "X_GITHUB_TOKEN"])
            if str(name).strip()
        ]
    )
    for name in env_names:
        value = job_user_secret(name)
        if value:
            return value
    if in_refiner_job() and _github_api_base_trusted(api_base_url):
        for name in env_names:
            if not _GITHUB_TOKEN_ENV_RE.match(name):
                continue
            value = os.environ.get(name, "").strip()
            if value:
                return value
    return None


def _github_actions_report(
    project_root: str,
    cfg: Dict[str, Any],
    allow_run: bool,
    *,
    expected_sha: Optional[str] = None,
) -> Dict[str, Any]:
    enabled = bool(cfg.get("enabled", False))
    required = bool(cfg.get("require_success", enabled))
    workflow_file = str(cfg.get("workflow_file") or "ci.yml").strip() or "ci.yml"
    report: Dict[str, Any] = {
        "enabled": enabled,
        "required": required,
        "checked": False,
        "workflow_file": workflow_file,
        "owner": None,
        "repo": None,
        "branch": None,
        "expected_sha": expected_sha,
        "succeeded": None,
        "reason": "GitHub Actions gate disabled",
        "run": None,
    }
    if not enabled:
        return report
    if not allow_run:
        report["reason"] = "GitHub Actions gate not queried during dry-run"
        return report

    remote = str(cfg.get("remote") or "origin").strip() or "origin"
    repo_url = str(cfg.get("repo_url") or "").strip() or (_pipeline_remote_url(project_root, remote) or "")
    owner = str(cfg.get("owner") or "").strip()
    repo = str(cfg.get("repo") or "").strip()
    if (not owner or not repo) and repo_url:
        parsed = _parse_github_repo_url(repo_url)
        if parsed:
            owner, repo = parsed
    branch = (
        str(cfg.get("branch") or "").strip()
        or _pipeline_current_branch(project_root)
        or str(cfg.get("default_branch") or "").strip()
        or "main"
    )
    report["owner"] = owner or None
    report["repo"] = repo or None
    report["branch"] = branch or None
    if not owner or not repo or not branch:
        report["checked"] = True
        report["succeeded"] = False
        report["reason"] = "production rollout requires GitHub repository and branch context for GitHub Actions verification"
        return report

    api_base_url = str(cfg.get("api_base_url") or "https://api.github.com").rstrip("/")
    # Query queued/in-progress runs too: delivery must wait for the workflow
    # generated by this push, rather than accidentally accepting an older run.
    query = urllib.parse.urlencode(
        {"branch": branch, "per_page": 50},
        quote_via=urllib.parse.quote,
    )
    url = f"{api_base_url}/repos/{owner}/{repo}/actions/workflows/{workflow_file}/runs?{query}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "refiner-delivery-pipeline",
    }
    token = _github_actions_token(cfg, api_base_url)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")

    expected_sha = (expected_sha or "").strip() or None
    if not expected_sha or not re.fullmatch(r"[0-9a-fA-F]{40}", expected_sha):
        report["checked"] = True
        report["succeeded"] = False
        report["reason"] = "release validation requires an exact full source commit SHA"
        return report
    wait_timeout = max(
        0.0,
        float(cfg.get("wait_timeout_sec", cfg.get("timeout_sec", 900)) or 0),
    )
    poll_interval = max(0.1, float(cfg.get("poll_interval_sec", 10) or 10))
    deadline = time.monotonic() + wait_timeout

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

    while True:
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            message = ""
            try:
                error_payload = json.loads(exc.read().decode("utf-8"))
                message = str(error_payload.get("message") or error_payload.get("error") or "")
            except Exception:
                pass
            report["checked"] = True
            report["succeeded"] = False
            detail = message or str(exc)
            report["reason"] = (
                f"GitHub Actions workflow {workflow_file} is unavailable for {owner}/{repo}"
                if exc.code == 404
                else f"unable to verify GitHub Actions workflow {workflow_file}: {detail}"
            )
            return report
        except Exception as exc:
            report["checked"] = True
            report["succeeded"] = False
            report["reason"] = f"unable to verify GitHub Actions workflow {workflow_file}: {exc}"
            return report

        workflow_runs = payload.get("workflow_runs") or []
        report["checked"] = True
        matching_runs = [
            run for run in workflow_runs
            if str(run.get("head_sha") or "").strip().lower() == expected_sha.lower()
        ]
        run = matching_runs[0] if matching_runs else None

        if run is not None:
            report["run"] = _run_summary(run)
            status = str(run.get("status") or "").strip().lower()
            conclusion = str(run.get("conclusion") or "").strip().lower()
            if status == "completed":
                report["succeeded"] = conclusion == "success"
                if report["succeeded"]:
                    report["reason"] = (
                        f"GitHub Actions workflow {workflow_file} succeeded for commit "
                        f"{expected_sha} on {owner}/{repo} branch {branch}"
                    )
                else:
                    report["reason"] = (
                        f"GitHub Actions workflow {workflow_file} concluded with "
                        f"{conclusion or 'unknown'} for commit {expected_sha}"
                    )
                return report

        if time.monotonic() >= deadline:
            report["succeeded"] = False
            report["reason"] = (
                f"timed out waiting for GitHub Actions workflow {workflow_file} for commit "
                f"{expected_sha} on {owner}/{repo} branch {branch}"
            )
            return report
        time.sleep(min(poll_interval, max(0.1, deadline - time.monotonic())))


def _is_security_stage(stage: PipelineStage) -> bool:
    kind = (stage.kind or stage.name or "").strip().lower()
    return kind == "security" or "security" in kind or "security" in (stage.name or "").lower()


def _run_remediation_commands(
    commands: List[Any],
    *,
    workspace: str,
    env: Dict[str, str],
    timeout_sec: int,
    stage_name: str,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for item in commands or []:
        if isinstance(item, dict):
            command = item.get("command") or item.get("cmd") or ""
            timeout = int(item.get("timeout_sec") or timeout_sec)
        else:
            command = str(item)
            timeout = timeout_sec
        command = command.strip()
        if not command:
            continue
        result = _run_command(
            command,
            workdir=workspace,
            env=env,
            timeout_sec=timeout,
            stage_name=stage_name,
            attempt=None,
        )
        result["kind"] = "remediation"
        results.append(result)
    return results


def _append_security_issue(
    output_dir: str,
    *,
    paths: ConfigPaths,
    stage_name: str,
    command_results: List[Dict[str, Any]],
    remediation_results: List[Dict[str, Any]],
) -> str:
    _safe_mkdir(output_dir)
    issue_path = paths.own(output_dir, "security_issues.jsonl")
    issue = {
        "timestamp": datetime.now(UK_TZ).strftime(UK_DATETIME_FORMAT),
        "stage": stage_name,
        "command_results": command_results,
        "remediation_results": remediation_results,
    }
    with open(issue_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(issue) + "\n")
    logger.warning("Security scan failed; logged issue to %s", issue_path)
    return issue_path


def run_delivery_pipeline(
    project_root: str,
    *,
    config_path: str,
    output_path: Optional[str] = None,
    allow_run: bool = False,
    project_solution_path: Optional[str] = None,
    allow_unfinished: bool = False,
    enable_interim: bool = False,
    llm_provider: Optional[str] = None,
    llm_model: Optional[str] = None,
    fallback_llm_provider: Optional[str] = None,
    fallback_llm_model: Optional[str] = None,
    ollama_base_url: Optional[str] = None,
    llm_max_tokens: Optional[int] = None,
    llm_temperature: float = 0.2,
    llm_timeout: Optional[int] = None,
    llm_reasoning_effort: Optional[str] = None,
    llm_api_key: Optional[str] = None,
    fallback_llm_api_key: Optional[str] = None,
    codingagent: Optional[str] = None,
    codingagent_fallback: Optional[str] = None,
    codingagent_model: Optional[str] = None,
    codingagent_reasoning_effort: Optional[str] = None,
    project_output_dir: Optional[str] = None,
    solver_fallback_override: Optional[bool] = None,
) -> int:
    if not os.path.isdir(project_root):
        raise ValueError(f"Project root is not a directory: {project_root}")

    config = load_pipeline_config(config_path)
    if enable_interim:
        for stage in config.stages:
            if stage.name in {"interim_deploy", "interim_teardown"}:
                stage.enabled = True
    solver_cfg = config.solver_fallback or {}
    solver_enabled = bool(solver_cfg.get("enabled", False))
    if solver_fallback_override is not None:
        solver_enabled = bool(solver_fallback_override)
    solver_max_attempts = int(solver_cfg.get("max_attempts") or 1)
    solver_failure_types = set(
        [str(item) for item in (solver_cfg.get("on_failure_types") or ["test_failure", "pytest_import_error"])]
    )
    solver_allow_run = bool(solver_cfg.get("allow_run", False))
    solver_max_steps = int(solver_cfg.get("max_steps") or 25)
    solver_max_iterations = int(solver_cfg.get("max_iterations") or 2)
    solver_requirements_path = solver_cfg.get("requirements_path")
    solver_requirements_only = bool(solver_cfg.get("requirements_only", False))
    solver_use_workspace = bool(solver_cfg.get("use_workspace", True))
    solver_llm_provider = solver_cfg.get("llm_provider") or llm_provider
    solver_llm_model = solver_cfg.get("llm_model") or llm_model
    solver_fallback_provider = solver_cfg.get("fallback_llm_provider") or fallback_llm_provider
    solver_fallback_model = solver_cfg.get("fallback_llm_model") or fallback_llm_model
    solver_ollama_base_url = solver_cfg.get("ollama_base_url") or ollama_base_url
    solver_codingagent = solver_cfg.get("codingagent") or codingagent
    solver_codingagent_fallback = solver_cfg.get("codingagent_fallback") or codingagent_fallback
    solver_codingagent_model = solver_cfg.get("codingagent_model") or codingagent_model
    solver_codingagent_reasoning = solver_cfg.get("codingagent_reasoning_effort") or codingagent_reasoning_effort
    solver_llm_api_key = solver_cfg.get("llm_api_key") or llm_api_key
    solver_fallback_api_key = solver_cfg.get("fallback_llm_api_key") or fallback_llm_api_key
    solver_llm_temperature = (
        float(solver_cfg.get("llm_temperature"))
        if solver_cfg.get("llm_temperature") is not None
        else llm_temperature
    )
    solver_llm_max_tokens = solver_cfg.get("llm_max_tokens") or llm_max_tokens
    solver_llm_timeout = solver_cfg.get("llm_timeout") or llm_timeout
    solver_llm_reasoning = solver_cfg.get("llm_reasoning_effort") or llm_reasoning_effort

    if solver_enabled and not solver_llm_provider:
        logger.warning("Solver fallback enabled but no llm_provider configured; disabling solver fallback.")
        solver_enabled = False
    version = _compute_version(project_root, config.versioning)

    paths = ConfigPaths.for_config(project_root, config_path)
    output_dir = paths.resolve(config.output_dir) or paths.own(project_root, DEFAULT_OUTPUT_DIR)
    workspace_root = paths.resolve(config.workspace_root) or paths.own(output_dir, "workspaces")
    artifacts_root = paths.resolve(config.artifacts_root) or paths.own(output_dir, "artifacts")
    approvals_cfg = config.approvals or {}
    approvals_dir = paths.resolve(approvals_cfg.get("base_dir")) or paths.own(output_dir, "approvals")

    _safe_mkdir(output_dir)
    _safe_mkdir(workspace_root)
    _safe_mkdir(artifacts_root)
    _safe_mkdir(approvals_dir)

    if not output_path:
        output_path = paths.own(output_dir, f"pipeline_report_{version}.json")

    version_file = _write_version_file(
        version,
        versioning=config.versioning,
        paths=paths,
        output_dir=output_dir,
    )

    platform_selection = select_platform(project_root, config.platform)
    platform_details = {
        "tier": platform_selection.tier,
        "engine": platform_selection.engine,
        "provider": platform_selection.provider,
        "available": platform_selection.available,
        "reason": platform_selection.reason,
        "detected": platform_selection.detected,
        "env": platform_selection.env,
    }
    language_details = detect_languages(project_root)

    solver_data = _load_project_solution(project_solution_path) if project_solution_path else None
    solver_summary = _solver_summary(solver_data, project_root)
    solver_ai_orchestration = _solver_ai_orchestration(solver_data)
    solver_incomplete = bool(solver_summary.get("needs_more_iterations"))
    solver_gate = config.solver_gate
    if config.require_solver_completion:
        solver_gate = "block_all"
    if config.allow_unfinished_deploy or allow_unfinished:
        solver_gate = "warn"

    if solver_gate == "block_all" and solver_incomplete:
        report = {
            "status": "blocked",
            "blocked_reason": "project_solver_incomplete",
            "version": version,
            "project_root": project_root,
            "config_path": config_path,
            "version_file": version_file,
            "solver_summary": solver_summary,
            "platform": platform_details,
            "languages": language_details,
            "solver_gate": solver_gate,
            "solver_incomplete": solver_incomplete,
            "allow_unfinished_deploy": bool(config.allow_unfinished_deploy or allow_unfinished),
            "solver_fallback": {
                "enabled": solver_enabled,
                "requirements_only": solver_requirements_only,
                "attempts": [],
                "attempt_count": 0,
            },
            "ai_orchestration": _summarize_solver_ai(solver_ai_orchestration),
        }
        with open(output_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
        return 2

    vcs_result = run_vcs_workflow(
        project_root,
        config=config.vcs,
        version=version,
        allow_run=allow_run,
        approvals_dir=approvals_dir,
        paths=paths,
    )
    vcs_details = vcs_result.details
    expected_sha = _pipeline_head_sha(project_root) if allow_run else None
    github_actions_report = _github_actions_report(
        project_root,
        config.github_actions or {},
        allow_run,
        expected_sha=expected_sha,
    )

    if vcs_result.status in {"failed", "blocked"}:
        report = {
            "status": vcs_result.status,
            "blocked_reason": vcs_details.get("blocked_reason") if vcs_result.status == "blocked" else None,
            "version": version,
            "project_root": project_root,
            "config_path": config_path,
            "output_dir": output_dir,
            "workspace_root": workspace_root,
            "artifacts_root": artifacts_root,
            "approvals_dir": approvals_dir,
            "version_file": version_file,
            "allow_run": allow_run,
            "solver_summary": solver_summary,
            "vcs": vcs_details,
            "platform": platform_details,
            "languages": language_details,
            "solver_gate": solver_gate,
            "solver_incomplete": solver_incomplete,
            "allow_unfinished_deploy": bool(config.allow_unfinished_deploy or allow_unfinished),
            "solver_fallback": {
                "enabled": solver_enabled,
                "requirements_only": solver_requirements_only,
                "attempts": [],
                "attempt_count": 0,
            },
            "github_actions": github_actions_report,
            "ai_orchestration": _summarize_solver_ai(solver_ai_orchestration),
            "stages": [],
            "workflow": None,
        }
        with open(output_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
        return 2 if vcs_result.status == "blocked" else 1

    ignored_dirs = set(DEFAULT_IGNORED_DIRS)
    ignored_dirs.add(DEFAULT_OUTPUT_DIR)
    for item in config.extra_ignored:
        if item:
            ignored_dirs.add(item)
    if output_dir:
        try:
            rel = os.path.relpath(output_dir, project_root)
        except Exception:
            rel = None
        if rel and not rel.startswith(".."):
            ignored_dirs.add(rel.split(os.sep)[0])
    ignore = _build_ignore(project_root, output_dir, config.extra_ignored)

    rag_index, rag_meta = _build_rag_index(project_root, config.rag or {}, sorted(ignored_dirs))
    mcp_servers = _resolve_mcp_servers(config.mcp or {})
    mcp_server_masks = [server.masked() for server in mcp_servers.values()]

    workflow = AgenticWorkflow(
        phases=[stage.name for stage in config.stages],
        max_cycles=1,
        logger=logger,
        label="delivery_pipeline",
    )
    cycle = workflow.start_cycle(1, context={"project_root": project_root, "version": version})

    stage_results: List[Dict[str, Any]] = []
    solver_fallback_log: List[Dict[str, Any]] = []
    pipeline_status = "success"
    blocked = False
    failed = False

    for stage in config.stages:
        stage_start = time.time()
        stage_retry_attempts: Optional[int] = None
        stage_auto_recover: Optional[bool] = None
        remediation_results: List[Dict[str, Any]] = []
        security_issue_path: Optional[str] = None
        approval_present, approval_path = _approval_status(
            stage,
            approvals_cfg,
            paths,
            approvals_dir=approvals_dir,
        )
        stage_notes: List[str] = []
        if stage.requires_approval and not approval_present:
            stage_notes.append("approval missing")
        stage_kind = stage.kind or stage.name
        if not stage.enabled:
            stage_result = {
                "name": stage.name,
                "description": stage.description,
                "kind": stage.kind,
                "status": "skipped_disabled",
                "workspace": None,
                "workspace_mode": stage.workspace_mode,
                "approval_required": stage.requires_approval,
                "approval_present": approval_present,
                "approval_file": approval_path,
                "commands": stage.commands,
                "command_results": [],
                "recovery_actions": [],
                "solver_attempts": [],
                "rag": {},
                "mcp_calls": [],
                "artifacts": [],
                "notes": stage_notes + ["disabled"],
                "duration_sec": round(time.time() - stage_start, 2),
            }
            stage_results.append(stage_result)
            continue
        if allow_run and solver_incomplete and solver_gate == "block_deploy" and _is_deploy_stage(stage):
            stage_status = "blocked"
            blocked = True
            phase_result = PhaseResult.halt("solver incomplete")
            stage_notes.append("solver incomplete; deploy stage gated")
            command_results: List[Dict[str, Any]] = []
            stage_recoveries: List[Dict[str, Any]] = []
            stage_solver_attempts: List[Dict[str, Any]] = []
            stage_rag_info: Dict[str, Any] = {}
            stage_mcp_results: List[Dict[str, Any]] = []
            workspace = None
            artifacts = []
        elif (
            allow_run
            and github_actions_report.get("enabled")
            and github_actions_report.get("required")
            and _is_production_rollout_stage(stage)
            and github_actions_report.get("succeeded") is not True
        ):
            stage_status = "blocked"
            blocked = True
            phase_result = PhaseResult.halt("github actions gate")
            stage_notes.append(str(github_actions_report.get("reason") or "GitHub Actions gate failed"))
            command_results = []
            stage_recoveries = []
            stage_solver_attempts = []
            stage_rag_info = {}
            stage_mcp_results = []
            workspace = None
            artifacts = []
        elif allow_run and stage.requires_approval and not approval_present:
            stage_status = "blocked"
            blocked = True
            phase_result = PhaseResult.halt("approval missing")
            command_results = []
            stage_recoveries = []
            stage_solver_attempts = []
            stage_rag_info = {}
            stage_mcp_results = []
            workspace = None
            artifacts = []
        elif workspace_problem := _stage_workspace_problem(
            stage,
            project_root=project_root,
            workspace_root=workspace_root,
            version=version,
            clean_workspaces=config.clean_workspaces,
        ):
            stage_status = "failed"
            failed = True
            phase_result = PhaseResult.error("stage workspace not usable")
            stage_notes.append(workspace_problem)
            logger.error("Stage %s: %s", stage.name, workspace_problem)
            command_results = []
            stage_recoveries = []
            stage_solver_attempts = []
            stage_rag_info = {}
            stage_mcp_results = []
            workspace = None
            artifacts = []
        else:
            workspace, workspace_notes = _resolve_stage_workspace(
                stage,
                project_root=project_root,
                output_dir=output_dir,
                workspace_root=workspace_root,
                version=version,
                clean_workspaces=config.clean_workspaces,
                ignore=ignore,
                overlay_root=solver_summary.get("solver_workspace_path"),
                overlay_enabled=config.overlay_solver_workspace,
            )
            stage_notes.extend(workspace_notes)

            command_results = []
            stage_status = "skipped"
            stage_recoveries: List[Dict[str, Any]] = []
            stage_solver_attempts: List[Dict[str, Any]] = []
            stage_rag_info: Dict[str, Any] = {}
            stage_mcp_results: List[Dict[str, Any]] = []
            stage_retry_attempts = stage.retry_attempts if stage.retry_attempts else config.retry_attempts
            stage_retry_delay = stage.retry_delay_sec if stage.retry_delay_sec else config.retry_delay_sec
            stage_auto_recover = config.auto_recover if stage.auto_recover is None else bool(stage.auto_recover)
            solver_attempts_used = 0
            security_stage = _is_security_stage(stage)
            security_failed = False

            if allow_run:
                # Allowlisted sandbox env, never the runner's (REFINER-G02).
                env = build_command_env()
                env.update(platform_selection.env)
                env.update(stage.env)
                env.update(
                    {
                        "PIPELINE_STAGE": stage.name,
                        "PIPELINE_STAGE_KIND": stage_kind,
                        "PIPELINE_VERSION": version,
                        "PIPELINE_WORKSPACE": workspace,
                        "PIPELINE_PROJECT_ROOT": project_root,
                        "PIPELINE_SOLVER_INCOMPLETE": str(solver_incomplete).lower(),
                        "PIPELINE_SOLVER_GATE": solver_gate,
                        "PIPELINE_LANGUAGES": ",".join(language_details.get("languages") or []),
                        "PIPELINE_BUILD_SYSTEMS": ",".join(language_details.get("build_systems") or []),
                    }
                )
                context_map = {
                    "version": version,
                    "stage": stage.name,
                    "kind": stage_kind,
                    "project_root": project_root,
                    "workspace": workspace,
                    "output_dir": output_dir,
                }
                if rag_index and stage.rag:
                    stage_rag_info = _stage_rag_context(
                        stage=stage,
                        rag_index=rag_index,
                        rag_cfg=config.rag or {},
                        paths=paths,
                        output_dir=output_dir,
                    )
                    if stage_rag_info.get("context_path"):
                        env["PIPELINE_RAG_CONTEXT"] = str(stage_rag_info.get("context_path"))
                    if stage_rag_info.get("meta_path"):
                        env["PIPELINE_RAG_METADATA"] = str(stage_rag_info.get("meta_path"))
                    if stage_rag_info.get("query"):
                        env["PIPELINE_RAG_QUERY"] = str(stage_rag_info.get("query"))
                mcp_failed = False
                if stage.mcp_calls:
                    mcp_results, mcp_failed = _run_mcp_calls(
                        calls=stage.mcp_calls,
                        when="pre",
                        allow_run=allow_run,
                        servers=mcp_servers,
                        context=context_map,
                    )
                    stage_mcp_results.extend(mcp_results)
                    if mcp_failed and not stage.allow_failure:
                        stage_status = "failed"
                        stage_notes.append("mcp calls failed")
                        failed = True
                if stage_status == "failed" and failed:
                    pass
                elif stage.commands:
                    stage_status = "ok"
                    for item in stage.commands:
                        if isinstance(item, dict):
                            command = item.get("command") or item.get("cmd") or ""
                            timeout = int(item.get("timeout_sec") or stage.timeout_sec)
                        else:
                            command = str(item)
                            timeout = stage.timeout_sec
                        command = command.strip()
                        if not command:
                            continue
                        attempt = 0
                        while True:
                            result = _run_command(
                                command,
                                workdir=workspace,
                                env=env,
                                timeout_sec=timeout,
                                stage_name=stage.name,
                                attempt=attempt + 1,
                            )
                            if result["status"] != "ok":
                                result.update(_classify_failure(command, result))
                                logger.warning(
                                    "Failure classified stage=%s type=%s summary=%s",
                                    stage.name,
                                    result.get("failure_type"),
                                    result.get("failure_summary"),
                                )
                            command_results.append(result)
                            if result["status"] == "ok":
                                break
                            if attempt >= stage_retry_attempts:
                                failure_type = result.get("failure_type") or "unknown"
                                failure_summary = result.get("failure_summary") or ""
                                solver_should_try = (
                                    solver_enabled
                                    and allow_run
                                    and solver_attempts_used < solver_max_attempts
                                    and (failure_type in solver_failure_types or "any" in solver_failure_types)
                                )
                                if solver_should_try:
                                    solver_attempts_used += 1
                                    solver_root = workspace if (solver_use_workspace and workspace) else project_root
                                    solver_out_dir = paths.own(output_dir, "solver_attempts")
                                    _safe_mkdir(solver_out_dir)
                                    solver_out_path = paths.own(
                                        solver_out_dir, f"{stage.name}_attempt{solver_attempts_used}.json"
                                    )
                                    req_path = None
                                    context_path = None
                                    if solver_requirements_path:
                                        req_candidate = (
                                            solver_requirements_path
                                            if os.path.isabs(str(solver_requirements_path))
                                            else _resolve_path(project_root, str(solver_requirements_path))
                                        )
                                        if not req_candidate or not os.path.exists(req_candidate):
                                            logger.warning(
                                                "Configured solver requirements_path not found: %s", req_candidate
                                            )
                                        elif not _looks_like_requirements_doc(req_candidate):
                                            logger.warning(
                                                "Configured solver requirements_path does not look like a requirements doc: %s",
                                                req_candidate,
                                            )
                                        else:
                                            req_path = req_candidate
                                    if not req_path:
                                        context_path = _write_solver_context(
                                            paths=paths,
                                            output_dir=output_dir,
                                            project_root=project_root,
                                            solver_workspace=workspace,
                                            stage_name=stage.name,
                                            command=command,
                                            failure_type=failure_type,
                                            failure_summary=failure_summary,
                                        )
                                        req_path = context_path
                                        logger.info("Solver context written: %s", context_path)
                                    logger.warning(
                                        "Solver requirements: path=%s requirements_only=%s",
                                        req_path,
                                        solver_requirements_only,
                                    )
                                    logger.warning(
                                        "Invoking project_solver for stage %s (attempt %s)",
                                        stage.name,
                                        solver_attempts_used,
                                    )
                                    solver_exit = run_project_solver(
                                        solver_root,
                                        requirements_path=req_path,
                                        requirements_only=solver_requirements_only,
                                        output_path=solver_out_path,
                                        llm_provider=solver_llm_provider,
                                        llm_model=solver_llm_model,
                                        ollama_base_url=solver_ollama_base_url,
                                        llm_max_tokens=solver_llm_max_tokens,
                                        llm_temperature=solver_llm_temperature,
                                        llm_timeout=solver_llm_timeout,
                                        llm_reasoning_effort=solver_llm_reasoning,
                                        llm_api_key=solver_llm_api_key,
                                        fallback_llm_provider=solver_fallback_provider,
                                        fallback_llm_model=solver_fallback_model,
                                        fallback_llm_api_key=solver_fallback_api_key,
                                        llm_inter_request_gap=0.0,
                                        allow_run=solver_allow_run,
                                        max_steps=solver_max_steps,
                                        max_iterations=solver_max_iterations,
                                        project_output_dir=_solver_output_dir(
                                            solver_cfg.get("project_output_dir"),
                                            project_output_dir,
                                            solver_root=solver_root,
                                            paths=paths,
                                        ),
                                        codingagent=solver_codingagent,
                                        codingagent_fallback=solver_codingagent_fallback,
                                        codingagent_model=solver_codingagent_model,
                                        codingagent_reasoning_effort=solver_codingagent_reasoning,
                                    )
                                    solver_attempt_data = _load_project_solution(solver_out_path)
                                    solver_summary = _solver_summary(solver_attempt_data, solver_root)
                                    solver_attempt_ai = _solver_ai_orchestration(solver_attempt_data)
                                    solver_attempt = {
                                        "attempt": solver_attempts_used,
                                        "stage": stage.name,
                                        "failure_type": failure_type,
                                        "requirements_path": req_path,
                                        "requirements_only": solver_requirements_only,
                                        "context_path": context_path,
                                        "solver_root": solver_root,
                                        "output_path": solver_out_path,
                                        "exit_code": solver_exit,
                                        "summary": solver_summary,
                                        "ai_orchestration": solver_attempt_ai,
                                    }
                                    stage_solver_attempts.append(solver_attempt)
                                    solver_fallback_log.append(solver_attempt)
                                    if solver_exit == 0:
                                        attempt = 0
                                        continue
                                stage_status = "failed"
                                if security_stage:
                                    security_failed = True
                                elif not stage.allow_failure:
                                    failed = True
                                break
                            recovery = None
                            if stage_auto_recover:
                                recovery = _plan_recovery(
                                    command=command,
                                    result=result,
                                    workspace=workspace,
                                )
                            if recovery:
                                logger.warning(
                                    "Attempting recovery for stage %s: %s",
                                    stage.name,
                                    recovery.get("reason"),
                                )
                                recovery_results = []
                                for rec_cmd in recovery.get("commands") or []:
                                    rec_result = _run_command(
                                        rec_cmd,
                                        workdir=workspace,
                                        env=env,
                                        timeout_sec=timeout,
                                        stage_name=stage.name,
                                        attempt=attempt + 1,
                                    )
                                    recovery_results.append(rec_result)
                                stage_recoveries.append(
                                    {
                                        "reason": recovery.get("reason"),
                                        "commands": recovery.get("commands"),
                                        "results": recovery_results,
                                    }
                                )
                            else:
                                stage_recoveries.append(
                                    {
                                        "reason": "retry without recovery",
                                        "commands": [],
                                        "results": [],
                                    }
                                )
                            if stage_retry_delay:
                                time.sleep(stage_retry_delay)
                            attempt += 1
                            continue
                        if stage_status == "failed" and failed:
                            break
                else:
                    stage_status = "no_op"

                if stage_status in {"ok", "no_op"} and stage.mcp_calls:
                    post_results, post_failed = _run_mcp_calls(
                        calls=stage.mcp_calls,
                        when="post",
                        allow_run=allow_run,
                        servers=mcp_servers,
                        context=context_map,
                    )
                    stage_mcp_results.extend(post_results)
                    if post_failed and not stage.allow_failure:
                        stage_status = "failed"
                        failed = True

                if security_stage and security_failed:
                    if stage.remediation:
                        remediation_results = _run_remediation_commands(
                            stage.remediation,
                            workspace=workspace,
                            env=env,
                            timeout_sec=stage.timeout_sec,
                            stage_name=stage.name,
                        )
                        rerun_ok = True
                        for item in stage.commands:
                            if isinstance(item, dict):
                                command = item.get("command") or item.get("cmd") or ""
                                timeout = int(item.get("timeout_sec") or stage.timeout_sec)
                            else:
                                command = str(item)
                                timeout = stage.timeout_sec
                            command = command.strip()
                            if not command:
                                continue
                            retry_result = _run_command(
                                command,
                                workdir=workspace,
                                env=env,
                                timeout_sec=timeout,
                                stage_name=stage.name,
                                attempt=None,
                            )
                            retry_result["remediation_retry"] = True
                            command_results.append(retry_result)
                            if retry_result["status"] != "ok":
                                rerun_ok = False
                        if rerun_ok:
                            stage_status = "ok"
                            security_failed = False
                    if security_failed:
                        security_issue_path = _append_security_issue(
                            output_dir,
                            paths=paths,
                            stage_name=stage.name,
                            command_results=command_results,
                            remediation_results=remediation_results,
                        )
                        stage_notes.append("security scan failed; continuing")

                effective_allow_failure = stage.allow_failure or (security_stage and stage_status == "failed")

                if stage_status in {"ok", "no_op"}:
                    phase_result = PhaseResult.ok("stage completed")
                elif effective_allow_failure:
                    phase_result = PhaseResult.ok("stage failed (allowed)")
                else:
                    phase_result = PhaseResult.error("stage failed")
            else:
                stage_status = "planned"
                phase_result = PhaseResult.ok("dry-run")

            artifacts = _collect_artifacts(
                stage,
                project_root=project_root,
                workspace=workspace,
                artifacts_root=artifacts_root,
                version=version,
            )

        stage_result = {
            "name": stage.name,
            "description": stage.description,
            "kind": stage.kind,
            "status": stage_status,
            "workspace": workspace,
            "workspace_mode": stage.workspace_mode,
            "approval_required": stage.requires_approval,
            "approval_present": approval_present,
            "approval_file": approval_path,
            "commands": stage.commands,
            "command_results": command_results,
            "recovery_actions": stage_recoveries,
            "solver_attempts": stage_solver_attempts,
            "rag": stage_rag_info,
            "mcp_calls": stage_mcp_results,
            "github_actions": github_actions_report if _is_production_rollout_stage(stage) else {},
            "remediation": {
                "commands": stage.remediation,
                "results": remediation_results,
                "issue_path": security_issue_path,
            },
            "artifacts": artifacts,
            "notes": stage_notes,
            "duration_sec": round(time.time() - stage_start, 2),
            "retry_attempts": stage_retry_attempts,
            "auto_recover": stage_auto_recover,
        }
        stage_results.append(stage_result)
        cycle.record(stage.name, phase_result)

        if blocked or failed:
            break

    if blocked:
        pipeline_status = "blocked"
    elif failed:
        pipeline_status = "failed"
    elif not allow_run:
        pipeline_status = "planned"
    elif solver_incomplete and solver_gate == "warn":
        pipeline_status = "warn"

    stage_counts: Dict[str, int] = {}
    failed_stage_names: List[str] = []
    for stage in stage_results:
        status = stage.get("status") if isinstance(stage, dict) else None
        if status:
            stage_counts[status] = stage_counts.get(status, 0) + 1
        if status in {"failed", "blocked", "error"}:
            failed_stage_names.append(str(stage.get("name") or ""))
    run_summary = {
        "stage_counts": stage_counts,
        "failed_stages": [name for name in failed_stage_names if name],
        "solver_fallback_attempts": len(solver_fallback_log),
    }
    logger.info("Delivery pipeline summary: status=%s stages=%s solver_attempts=%s", pipeline_status, stage_counts, len(solver_fallback_log))

    report = {
        "generated_at": datetime.now(UK_TZ).strftime(UK_DATETIME_FORMAT),
        "status": pipeline_status,
        "version": version,
        "project_root": project_root,
        "config_path": config_path,
        "output_dir": output_dir,
        "workspace_root": workspace_root,
        "artifacts_root": artifacts_root,
        "approvals_dir": approvals_dir,
        "version_file": version_file,
        "allow_run": allow_run,
        "solver_summary": solver_summary,
        "vcs": vcs_details,
        "platform": platform_details,
        "languages": language_details,
        "solver_gate": solver_gate,
        "solver_incomplete": solver_incomplete,
        "allow_unfinished_deploy": bool(config.allow_unfinished_deploy or allow_unfinished),
        "solver_fallback": {
            "enabled": solver_enabled,
            "requirements_only": solver_requirements_only,
            "attempts": solver_fallback_log,
            "attempt_count": len(solver_fallback_log),
        },
        "github_actions": github_actions_report,
        "ai_orchestration": _summarize_solver_ai(solver_ai_orchestration, solver_fallback_log),
        "rag": rag_meta,
        "mcp": {"servers": mcp_server_masks},
        "summary": run_summary,
        "stages": stage_results,
        "workflow": workflow.export(),
    }

    with open(output_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)

    if blocked:
        return 2
    if failed:
        return 1
    return 0
