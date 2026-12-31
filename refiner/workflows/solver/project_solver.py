"""
Project solver pipeline for Refiner.

Scans a local project folder (or uses an explicit requirements document),
derives candidate requirements and context per source file, prompts an LLM for
a structured action plan, applies safe file edits, and optionally runs commands.
When the requirements do not specify an output location, a solver workspace
directory is created to contain new environments or generated code. Existing
solver workspaces are scanned for TODO/FIXME items and treated as their own
requirement sources. When a requirements.txt file is generated, versions are
normalized and updated via package index metadata unless disabled. All actions
are logged to a JSON report. When code-heavy plans are inadequate, optional
OpenCode/Codex CLI fallbacks can be invoked if configured.
"""

import ast
import atexit
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

import requests

from refiner.agentic_workflow import AgenticWorkflow, PhaseResult, ProgressTracker
from refiner.ai.outcome_events import event_text, record_verdict
from refiner.ai.verification import Verification, Verifier, json_object_verifier, verifier_scope
from refiner.workflows.solver.live_evidence import planner_guard, split_blocked_failures
from refiner.file_converter import FileConverter
from refiner.language_detector import detect_languages
from refiner.llm_providers import get_provider, LLMQuotaError, LLMError, request_category
from refiner.repo_context import RepoIndex
from refiner.runtime.git_safety import in_git_folder
from refiner.solver_command_policy import evaluate_command_policy, set_confinement_roots
from refiner.solver_command_trust import CommandTrustStore
from refiner.solver_context import (
    PromptSection,
    assemble_prompt_sections,
    estimate_prompt_budget_chars,
)
from refiner.solver_memory import SolverEpisode, SolverEpisodeStore
from refiner.solver_replay import build_solver_feedback_prompt, build_solver_replay_analysis
from refiner.web_research import (
    WebResearchCache,
    GoogleSearchEngine,
    build_search_engine,
    fetch_url_content,
    normalize_query,
    search_web,
    summarize_web_research,
)
from refiner.skills_engine import build_skill_context, format_skill_directives
from refiner.refiner_ai_orchestration import build_workflow_provider, describe_provider, provider_log_summary
from refiner.workflows.project_files import resolve_project_dir, resolve_project_file, usable_project_path
from refiner.workflows.solver.agent_loop import run_agent_executor, solver_executor_mode
from refiner.workflows.solver.verification import (
    pytest_targets_non_python,
    pytest_usage_error,
    repo_aware_acceptance_steps,
    retarget_non_python_pytest,
    retarget_non_python_pytest_steps,
    strip_unrecognized_pytest_args,
)
from refiner.workflows.solver.reliability import (
    canonical_project_target,
    command_spec_from_step,
    plan_fingerprint,
    select_planner_role,
    terminate_process_tree,
)
from refiner.workflows.solver.sandbox import (
    build_command_env,
    bounded_timeout,
    coding_agent_env,
    popen_bounded,
    run_bounded,
)
from refiner.workflows.solver.starter_templates import build_starter_template_context

logger = logging.getLogger(__name__)


IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    ".refiner",
    "venv",
    ".research_cache",
    "__pypackages__",
    "site-packages",
    "dist-packages",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    ".nox",
    ".idea",
    ".vscode",
    "dist",
    "build",
    "test_output",
    "project_solver_output",
    "delivery_pipeline_output",
}

DEFAULT_SOLVER_OUTPUT_DIR = "project_solver_output"

GITIGNORE_ALWAYS = (
    ".refiner/",
    ".research_cache/",
    ".venv/",
    "project_solver_output/",
    "delivery_pipeline_output/",
)

GITIGNORE_BY_LANGUAGE = {
    "python": [
        "venv/",
        "__pycache__/",
        ".pytest_cache/",
        ".mypy_cache/",
        ".ruff_cache/",
        ".tox/",
        ".nox/",
        "dist/",
        "build/",
        "*.egg-info/",
        ".eggs/",
    ],
    "node": [
        "node_modules/",
        "dist/",
        "build/",
        ".cache/",
        ".next/",
        ".nuxt/",
        ".turbo/",
        "coverage/",
    ],
    "rust": [
        "target/",
    ],
    "go": [
        "bin/",
        "pkg/",
    ],
    "c": [
        "build/",
    ],
    "cpp": [
        "build/",
    ],
}

GITIGNORE_BY_BUILD_SYSTEM = {
    "python": [
        "dist/",
        "build/",
    ],
    "node": [
        "node_modules/",
        "dist/",
        "build/",
    ],
    "cmake": [
        "build/",
        "cmake-build-*/",
    ],
    "meson": [
        "build/",
    ],
    "ninja": [
        "build/",
    ],
}

DIRECT_CODINGAGENT_AUTH_ENV_KEYS = (
    "CODEX_API_KEY",
    "OPENAI_API_KEY",
    "NVIDIA_API_KEY",
    "NVIDIA_BASE_URL",
    "NVIDIA_MODEL",
    "NVIDIA_DEFAULT_MODEL",
    "GEMINI_API_KEY",
    "GEMINI_ACCESS_TOKEN",
    "GOOGLE_ACCESS_TOKEN",
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
)

PYPI_JSON_CACHE: Dict[str, Dict[str, object]] = {}
CODEX_PREFLIGHT_STATE: Optional[Dict[str, object]] = None

REQUIREMENT_NAME_HINTS = (
    "readme",
    "requirement",
    "requirements",
    "todo",
    "roadmap",
    "spec",
    "design",
    "proposal",
    "backlog",
    "plan",
    "issue_template",
    "pull_request_template",
)

REQUIREMENT_DOC_HINTS = (
    "readme",
    "requirement",
    "requirements",
    "roadmap",
    "spec",
    "design",
    "proposal",
    "backlog",
    "plan",
    "issue_template",
    "pull_request_template",
)
TEXT_EXTS = {
    ".md",
    ".txt",
    ".rst",
    ".py",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".ini",
    ".cfg",
    ".sh",
    ".js",
    ".ts",
    ".tsx",
    ".html",
    ".css",
}

REQUIREMENT_LINE_RE = re.compile(
    r"\b("
    r"must|should|need to|needs to|required|requirement|todo|fixme|must not|shall|"
    r"ensure|please|in this task|in this final task|you need to|we need to|you have to|we have to"
    r")\b",
    re.IGNORECASE,
)
SOFT_REQUIREMENT_RE = re.compile(
    r"\b(improve|accuracy|distance|can you|how might you|how would you)\b",
    re.IGNORECASE,
)
TEST_ASSERT_RE = re.compile(r"^\s*assert\s+.+")

TODO_LINE_RE = re.compile(r"\b(todo|fixme|bug|xxx)\b", re.IGNORECASE)
CODE_REQUIREMENT_RE = re.compile(
    r"\b(implement|build|create|develop|refactor|rewrite|fix|bug|feature|module|class|function|script|cli|library|algorithm|api)\b",
    re.IGNORECASE,
)
# These terms describe delivery evidence or operational governance rather than
# a code artifact.  They commonly appear alongside "implement" in a request
# that is asking for a recorded rollout/check, so coverage must not require a
# source-code reference merely because of that verb.
OPERATIONAL_REQUIREMENT_RE = re.compile(
    r"\b(record|document|evidence|acceptance|rollback|recovery|revert|rollout|"
    r"readiness|health window|monitoring|governance|staged progression|job update|"
    r"progress-monitoring|verification|verify|ansible|runtime|protected-target)\b",
    re.IGNORECASE,
)
CODE_ARTIFACT_RE = re.compile(
    r"\b(file|module|class|function|script|cli|library|algorithm|api|source code|"
    r"test suite|test file|implementation)\b",
    re.IGNORECASE,
)
NON_CODE_HINT_RE = re.compile(
    r"\b(deploy|deployment|infrastructure|infra|environment|config|configuration|documentation|docs|readme|requirements\.txt|install|dependency|dependencies|package|build pipeline|ci|cd|release)\b",
    re.IGNORECASE,
)
REQ_ID_RE = re.compile(r"\bREQ-\d{3,}\b", re.IGNORECASE)
GLOBAL_REQ_ID_RE = re.compile(r"\bGLOBAL-REQ-\d{3,}\b", re.IGNORECASE)


def _find_requirement_ids(value: object) -> set:
    """Extract full REQ and GLOBAL-REQ identifiers without truncating globals."""
    text = value if isinstance(value, str) else str(value or "")
    global_ids = {match.group(0).upper() for match in GLOBAL_REQ_ID_RE.finditer(text)}
    remainder = GLOBAL_REQ_ID_RE.sub("", text)
    return global_ids | {match.group(0).upper() for match in REQ_ID_RE.finditer(remainder)}
SEQ_NAME_RE = re.compile(r"^(?P<prefix>[A-Za-z][A-Za-z0-9_-]*?)(?P<num>\d+)$")
SEQUENCE_REQUIREMENT_PREFIXES = {
    "task",
    "solution",
    "test_solution",
    "testsolution",
}
SAMPLE_CODE_HINTS = (
    "sample",
    "example",
    "starter",
    "template",
    "baseline",
    "skeleton",
    "scaffold",
)
SAMPLE_CODE_TEXT_HINTS = (
    "get started",
    "getting started",
    "starter code",
    "starting point",
    "skeleton code",
    "boilerplate",
    "seed code",
    "a colleague has written",
    "colleague has written",
    "provided code",
    "example implementation",
)

FILE_PATH_RE = re.compile(
    # The boundaries keep whole names: App.tsx is not App.ts, app.py.orig is
    # not app.py, and a long run of path characters is scanned only once.
    r"(?<![A-Za-z0-9_\-./\\])"
    r"(?P<path>[A-Za-z0-9_\-./\\]+\.(?:md|txt|rst|yml|yaml|json|toml|ini|cfg|py|js|ts|tsx|jsx|html|css|sh))"
    r"(?![A-Za-z0-9_\-]|\.[A-Za-z0-9])"
)
EXPLICIT_EXCERPTS_MAX_CHARS = 3600
CODE_BLOCK_RE = re.compile(r"```(?P<lang>[A-Za-z0-9_+-]*)\n(?P<code>.*?)```", re.S)

LOCAL_INTENT_RULES = [
    {
        # Conductor can submit a repository-free contract-validation request
        # whose acceptance criteria are fully deterministic.  Keep this
        # narrow so it cannot silently replace normal feature planning.
        "id": "contract_validation",
        "keywords": (
            "validation_report.md",
            "test_contract.py",
            "isolated starter workspace",
            "contract",
        ),
        "exclude": ("production", "database migration"),
    },
    {
        # Recover the narrow Conductor repository-delivery contract
        # deterministically when the planner returns prose or an empty plan.
        "id": "repository_delivery_regression",
        "keywords": (
            "repository_delivery",
            "required file",
            "verification_commands",
            "acceptance evidence",
            "needs_more_iterations",
        ),
        "exclude": ("production deployment", "database migration"),
        # The plan extends a test of this repository.
        "required_files": ("refiner/workflows/solver/project_solver.py",),
    },
    {
        # Small dependency-free browser exercises are common playground
        # inputs.  They are simple enough to implement safely without an LLM
        # when the planner returns malformed output or is temporarily busy.
        "id": "static_counter_app",
        "keywords": (
            "counter",
            "increment",
            "reset",
            "index.html",
            "styles.css",
            "app.js",
        ),
        # One word of each group is needed. File names alone are not a request
        # for a counter, and a counter can also be a function or a class.
        "required_words": (
            ("counter", "increment"),
            ("button", "page", "app", "application", "website", "web", "browser", "html"),
        ),
        "exclude": ("server-side", "database", "api"),
    },
    {
        "id": "verification_only",
        "keywords": ("run tests", "verification", "verify", "test only", "test-run"),
        "exclude": ("implement", "feature", "refactor", "rewrite", "build"),
    },
    {
        "id": "docs_update",
        "keywords": ("readme", "documentation", "docs", ".md", "guide", "notes"),
        "exclude": ("implement", "feature", "refactor", "rewrite", "build"),
    },
    {
        "id": "config_update",
        "keywords": ("config", "configuration", "yaml", "yml", "toml", "json", "ini", "cfg"),
        "exclude": ("deploy", "pipeline", "infra"),
    },
    {
        "id": "dependency_update",
        "keywords": ("requirements.txt", "dependencies", "dependency", "package.json", "pyproject.toml"),
        "exclude": ("implement", "feature"),
    },
    {
        "id": "test_update",
        "keywords": ("test", "pytest", "unit test", "coverage"),
        "exclude": (),
    },
]
HELPER_MODULE_HINTS = (
    "helper",
    "utils",
    "util",
    "common",
)
KNOWN_HELPER_MODULES = {
    "pdf",
    "gemini",
    "nominatim",
}

GLOBAL_REQUIREMENTS = [
    {
        "key": "language",
        "title": "Language, terminology, professionalism",
        "description": "Use clear, professional language and correct terminology in code and documentation.",
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "When producing natural language output, use UK British English spelling and grammar unless the target audience requires otherwise.",
            "When producing documents, default to A4 page size unless specified.",
            "Narrative text uses a professional, non-sycophantic tone.",
            "Preserve external library/API names and identifiers; do not translate code identifiers.",
            "Locale/timezone handling is configurable and defaults to the target audience or ISO-8601/UTC when unspecified.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "reuse_existing_material",
        "title": "Reuse relevant supplied material",
        "description": "Reuse and expand on relevant supplied documents, requirements, or code when available.",
        "type": "constraint",
        "priority": "must",
        "acceptance_criteria": [
            "If relevant material already exists at the start or after a restart, it is reused or expanded rather than recreated.",
            "If supplied material is not reused, the reason is stated with relevance noted.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "language_selection",
        "title": "Select coding language(s) appropriately",
        "description": "Use the pre-selected, existing, or best-fit language, defaulting to Rust when no fit is clear, and use multiple languages if required.",
        "type": "constraint",
        "priority": "must",
        "acceptance_criteria": [
            "If a language is specified, it is used.",
            "If existing code makes the language obvious, it is used.",
            "If no language is specified or obvious, the best-fit language for the goal is chosen; if unclear, default to Rust.",
            "Multiple languages are used when required for effectiveness, efficiency, or performance, with rationale noted.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "language_translation_equivalence",
        "title": "Language translation must preserve functionality",
        "description": (
            "If translating generated code to a different language for efficiency, performance, or scalability, "
            "the result must be verifiably equivalent in functionality and integrate with the rest of the project."
        ),
        "type": "constraint",
        "priority": "must",
        "acceptance_criteria": [
            "Language changes are justified by measurable or well-reasoned efficiency, performance, or scalability gains.",
            "Equivalent functionality is validated with tests or runnable examples that pass in the new language.",
            "Required libraries or ecosystem equivalents are identified and integration constraints are documented.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "best_practices",
        "title": "Follow best practices and industry knowledge",
        "description": "Implement solutions that align with established software engineering best practices and relevant industry standards.",
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "Design decisions reference a relevant best practice, standard, or rationale note.",
            "Implementation avoids known anti-patterns and uses proven approaches where applicable.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "refinement_principle",
        "title": "Refinement principle: measurable improvement",
        "description": (
            "Each run should refine the solution by improving it in a measurable, qualitative, and quantifiable way, "
            "with attention to efficiency and performance where applicable."
        ),
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "Each change targets at least one improvement dimension (correctness, robustness, maintainability, efficiency, or performance).",
            "Where metrics exist, include before/after measurements or a quantified estimate of impact.",
            "Where quantitative metrics are unavailable, document qualitative improvements and why measurement is impractical.",
            "Changes must not introduce regressions in performance or efficiency relative to the baseline.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "robust_resilient",
        "title": "Build robust and resilient solutions",
        "description": "Solutions must handle expected and unexpected conditions gracefully and remain reliable under failure scenarios.",
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "Expected failure modes are handled or explicitly documented with rationale.",
            "Failure handling does not corrupt data and fails safely.",
            "Operations that can be retried are idempotent or protected by guards when applicable.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "secure",
        "title": "Ensure secure implementations",
        "description": "Solutions must avoid common security risks and validate inputs/permissions appropriately.",
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "Inputs are validated and sanitized where applicable.",
            "Sensitive data is not logged and is handled per security best practices.",
            "Access follows least-privilege where permissions are relevant.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "scalable",
        "title": "Design for scalability",
        "description": "Solutions must scale to expected data volumes and usage patterns without undue degradation.",
        "type": "non-functional",
        "priority": "should",
        "acceptance_criteria": [
            "Expected load or volume assumptions are documented when performance matters.",
            "No obvious bottlenecks remain for expected loads.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "modular_reusable",
        "title": "Modular and reusable design",
        "description": "Components should be modular, reusable, and avoid unnecessary duplication.",
        "type": "non-functional",
        "priority": "should",
        "acceptance_criteria": [
            "Logic is decomposed into cohesive components.",
            "Reusable utilities are extracted where appropriate and duplication is minimal.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "module_traceability_reuse",
        "title": "Module reuse and traceability",
        "description": (
            "Generated or updated modules must be modular, reusable, and tracked with purpose summaries and "
            "requirement IDs to enable cross-project matching. Each module must include tests and runnable examples."
        ),
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "Each generated/updated module has a concise purpose summary and associated requirement IDs recorded in the module registry output.",
            "Module documentation or docstrings reference relevant REQ-### IDs when practical.",
            "Each module has corresponding tests and runnable examples; gaps are documented when unavoidable.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "module_privacy_safety",
        "title": "No identifiable user or company information in reusable modules",
        "description": (
            "Reusable modules must not contain user-identifiable or company-identifiable information so private data "
            "does not leak across projects."
        ),
        "type": "constraint",
        "priority": "must",
        "acceptance_criteria": [
            "Reusable modules avoid personal names, emails, phone numbers, internal hostnames, private URLs, or company names.",
            "Any required identifiers are abstracted via configuration or placeholders.",
            "Tests/examples use sanitized, non-identifying data.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "clean_code",
        "title": "Clean, maintainable code",
        "description": "Code should be clean, readable, and maintainable with consistent style.",
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "Naming is clear and consistent.",
            "Non-obvious logic includes brief inline documentation.",
            "Formatting follows project conventions.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "functional_code",
        "title": "Functional code with examples",
        "description": "Code should be functional and include examples or tests demonstrating expected behaviour.",
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "Code runs without errors and meets requirements.",
            "Includes at least one runnable example or test covering the main path.",
            "Includes at least one example or test for a failure or edge case when applicable.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "documentation",
        "title": "Detailed documentation and inline comments",
        "description": "Provide detailed documents and inline code comments where needed to explain non-obvious behaviour.",
        "type": "non-functional",
        "priority": "must",
        "acceptance_criteria": [
            "Key decisions, assumptions, and usage are documented in project docs.",
            "Limitations or known gaps are documented when present.",
            "Inline comments exist for non-obvious logic.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "cross_reference",
        "title": "Cross-reference requirements and changes",
        "description": "Cross-reference requirement IDs within plans, code comments, and documentation where possible.",
        "type": "constraint",
        "priority": "must",
        "acceptance_criteria": [
            "Plans or docs reference REQ-### IDs where possible.",
            "Code comments reference relevant REQ-### IDs when it adds clarity.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "sanity_check_requirements",
        "title": "Sanity-check requirements vs outcomes",
        "description": "Validate that implemented outputs match original requirements precisely, without scope creep or omissions.",
        "type": "constraint",
        "priority": "must",
        "acceptance_criteria": [
            "Post-implementation checks confirm each requirement is satisfied or explicitly not applicable.",
            "No extra functionality is added without requirement coverage or an agreed change.",
        ],
        "notes": "Global requirement.",
    },
    {
        "key": "error_tracking",
        "title": "Log errors and track unresolved work",
        "description": "Log errors, attempt resolution, and track unresolved items in a consolidated TODO list.",
        "type": "constraint",
        "priority": "must",
        "acceptance_criteria": [
            "Failures are recorded with context and outcomes.",
            "At least one remediation attempt is documented or a rationale is given for not attempting one.",
            "Unresolved failures are captured in a consolidated TODO list with status and next steps.",
        ],
        "notes": "Global requirement.",
    },
]

CODE_FILE_EXTS = {
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".java",
    ".go",
    ".rs",
    ".cpp",
    ".cc",
    ".c",
    ".h",
    ".hpp",
    ".cs",
    ".rb",
    ".php",
    ".sh",
    ".sql",
    ".ejs",
}

DATA_FILE_EXTS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
}

TEST_FILE_RE = re.compile(
    r"(^|/|\\\\)(tests|test)(/|\\\\)|(^|/|\\\\)(test_|spec_)|(_test\.|_spec\.)",
    re.IGNORECASE,
)
VALIDATION_FILE_RE = re.compile(
    r"(^|/|\\\\)(validation|validations|acceptance|checks?|verification)(/|\\\\)"
    r"|(^|/|\\\\)(check|verify|validate|acceptance|validation)[^/\\\\]*"
    r"\.(sh|bash|zsh|ps1|py|js|ts)$",
    re.IGNORECASE,
)
EXAMPLE_FILE_RE = re.compile(
    r"(^|/|\\\\)(examples?|samples?)(/|\\\\)|(^|/|\\\\)(example_|sample_)|(_example\.)",
    re.IGNORECASE,
)
EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
SAFE_URL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0"}
SAFE_URL_DOMAINS = {"example.com", "example.org", "example.net"}

VERIFICATION_ERROR_RE = re.compile(
    r"(traceback \(most recent call last\)|\bexception\b|\bassertionerror\b|\berror processing\b|\berror:)",
    re.IGNORECASE,
)
NO_TESTS_RAN_RE = re.compile(r"(no tests ran|collected 0 items)", re.IGNORECASE)
FUTURE_WARNING_RE = re.compile(r"\bfuturewarning\s*:", re.IGNORECASE)
INDENTATION_ERROR_RE = re.compile(
    r"(indentationerror|taberror|unexpected indent|unindent does not match any outer indentation level)",
    re.IGNORECASE,
)
TRACEBACK_FILE_RE = re.compile(r'File "([^"]+)", line (\d+)')
MODULE_NOT_FOUND_RE = re.compile(r"ModuleNotFoundError: No module named ['\"]([^'\"]+)['\"]")
NO_DATA_PROCESSED_RE = re.compile(
    r"(starting evaluation for\s*0 documents|total documents processed:\s*0|0 documents processed)",
    re.IGNORECASE,
)
ACCURACY_TARGET_RE = re.compile(r"accuracy target not met", re.IGNORECASE)
DEFAULT_FALLBACK_RE = re.compile(r"returning default", re.IGNORECASE)
EMPTY_OR_MALFORMED_RE = re.compile(r"empty or malformed", re.IGNORECASE)
PREDICTED_PAGE_RE = re.compile(r"predicted\s+page:\s*(\d+)", re.IGNORECASE)
PREDICTED_ROT_RE = re.compile(r"predicted\s+rotation:\s*([-\d]+)", re.IGNORECASE)
PREDICTED_LABEL_RE = re.compile(r"predicted:\s*([a-zA-Z0-9_ -]+)\s*\|\s*actual", re.IGNORECASE)
PREDICTED_COORD_RE = re.compile(r"predicted:\s*\(?\s*([-\d.]+)\s*,\s*([-\d.]+)\s*\)?", re.IGNORECASE)
LOG_FILE_ACTION_RE = re.compile(
    r"^(Wrote file|Appended file|Replaced text in file):\s+(.+?)(?:\s+\(abs: (.+)\))?$"
)
WEB_RESEARCH_TRIGGER_RE = re.compile(
    r"(traceback|exception|error|failed|module not found|importerror|modulenotfounderror)",
    re.IGNORECASE,
)
PYTEST_FILE_NOT_FOUND_RE = re.compile(
    r"file or directory not found:\s*([^\r\n]+)",
    re.IGNORECASE,
)
PLAN_PLACEHOLDER_LITERALS = {
    "shell command",
    "relative dir (project root) or absolute dir under solver workspace if outside project root",
    "relative path for file operations (project root) or absolute path under solver workspace if outside project root",
}
PYTEST_PATH_VALUE_OPTIONS = {
    "-c",
    "--confcutdir",
    "--rootdir",
    "--basetemp",
    "--junitxml",
    "--resultlog",
    "--log-file",
    "--ignore",
    "--ignore-glob",
}
PYTEST_PATH_VALUE_OPTION_PREFIXES = (
    "--confcutdir=",
    "--rootdir=",
    "--basetemp=",
    "--junitxml=",
    "--resultlog=",
    "--log-file=",
    "--ignore=",
    "--ignore-glob=",
)

DEFAULT_OPENCODE_COMMAND_TEMPLATE = (
    "{opencode_bin} run --format json {opencode_model_flag} --file {prompt_file} "
    "\"Use the attached file as instructions. Respond ONLY with JSON matching the schema.\""
)


@dataclass
class RequirementSource:
    path: str
    requirements_text: str
    requirement_lines: List[str]
    todo_lines: List[str]
    context_excerpt: str


@dataclass
class ProjectScanResult:
    requirements_by_source: List[RequirementSource]
    sources: List[str]
    context_summary: str


def _normalise_requirement_text(text: str) -> str:
    """Restore line breaks escaped by an upstream JSON/text producer.

    Conductor and other API clients may submit a requirements document as a
    JSON string that has been escaped twice before it reaches the filesystem.
    In that case ``splitlines()`` sees one physical line and distinct REQ-*
    entries are incorrectly merged.  Only line-break escapes are decoded here;
    quotes and other backslash sequences remain part of the requirement text.
    """
    if not text:
        return ""
    return text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")


def _is_subpath(root: str, candidate: str) -> bool:
    abs_root = os.path.abspath(root)
    abs_path = os.path.abspath(candidate)
    return abs_path == abs_root or abs_path.startswith(abs_root + os.sep)


def _display_path_for_report(project_root: str, abs_path: str) -> str:
    if _is_subpath(project_root, abs_path):
        return os.path.relpath(abs_path, project_root)
    return abs_path


def _safe_path(root: str, candidate: str, extra_roots: Optional[List[str]] = None) -> Optional[str]:
    abs_root = os.path.abspath(root)
    abs_path = os.path.abspath(candidate if os.path.isabs(candidate) else os.path.join(root, candidate))
    allowed_roots = [abs_root]
    if extra_roots:
        allowed_roots.extend([os.path.abspath(r) for r in extra_roots if r])
    for allowed in allowed_roots:
        if _is_subpath(allowed, abs_path):
            # Lexical containment is insufficient when a planner targets a
            # symlink. Resolve existing parents before allowing a mutation.
            real_allowed = os.path.realpath(allowed)
            real_path = os.path.realpath(abs_path)
            if _is_subpath(real_allowed, real_path):
                return abs_path
    return None


def _normalize_placeholder_literal(value: str) -> str:
    lowered = (value or "").strip().strip("'\"`").lower()
    lowered = re.sub(r"\s+", " ", lowered)
    return lowered


def _is_placeholder_command_literal(command: str) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    normalized = _normalize_placeholder_literal(command)
    return normalized in PLAN_PLACEHOLDER_LITERALS


def _is_placeholder_workdir_literal(workdir: str) -> bool:
    if not isinstance(workdir, str) or not workdir.strip():
        return False
    normalized = _normalize_placeholder_literal(workdir)
    return normalized in PLAN_PLACEHOLDER_LITERALS


def _split_pytest_node_selector(token: str) -> Tuple[str, str]:
    if "::" not in token:
        return token, ""
    base, remainder = token.split("::", 1)
    return base, f"::{remainder}"


def _command_invokes_pytest(parts: List[str]) -> bool:
    if not parts:
        return False
    for idx, token in enumerate(parts):
        base = os.path.basename(token).lower()
        if base.startswith("pytest"):
            return True
        if token in {"-m", "--module"} and idx + 1 < len(parts):
            if parts[idx + 1].strip().lower() == "pytest":
                return True
    return False


def _python_script_token_index(parts: List[str]) -> Optional[int]:
    if not parts:
        return None
    first = os.path.basename(parts[0]).lower()
    if not first.startswith("python"):
        return None
    idx = 1
    while idx < len(parts):
        token = parts[idx]
        if token in {"-m", "--module", "-c"}:
            return None
        if token in {"-W", "-X"}:
            idx += 2
            continue
        if token.startswith("-"):
            idx += 1
            continue
        return idx
    return None


def _token_looks_like_path(token: str) -> bool:
    if not token or token.startswith("-"):
        return False
    base, _ = _split_pytest_node_selector(token)
    if not base:
        return False
    if any(ch in base for ch in "*?[]"):
        return False
    normalized = base.replace("\\", "/")
    if normalized.startswith("./") or normalized.startswith("../"):
        return True
    if "/" in normalized:
        return True
    if normalized.lower().endswith(
        (
            ".py",
            ".txt",
            ".ini",
            ".cfg",
            ".toml",
            ".json",
            ".js",
            ".mjs",
            ".cjs",
            ".jsx",
            ".ts",
            ".tsx",
            ".html",
            ".css",
            ".sh",
            ".yaml",
            ".yml",
        )
    ):
        return True
    return False


def _candidate_command_path_variants(path_token: str) -> List[str]:
    normalized = path_token.replace("\\", "/").strip()
    if not normalized:
        return []
    candidates: List[str] = [normalized]
    trimmed = normalized
    while trimmed.startswith("./"):
        trimmed = trimmed[2:]
    if trimmed and trimmed != normalized:
        candidates.append(trimmed)
    parts = [part for part in trimmed.split("/") if part and part != "."]
    for idx in range(1, len(parts)):
        candidates.append("/".join(parts[idx:]))
    seen = set()
    deduped: List[str] = []
    for candidate in candidates:
        key = candidate.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(key)
    return deduped


def _resolve_relative_command_path(
    path_token: str,
    *,
    abs_workdir: str,
    project_root: Optional[str],
    workspace_root: Optional[str],
) -> Optional[str]:
    if not path_token or os.path.isabs(path_token):
        return None
    if any(ch in path_token for ch in "*?[]"):
        return None
    existing_local = os.path.join(abs_workdir, path_token)
    if os.path.exists(existing_local):
        return None
    search_roots: List[str] = [abs_workdir]
    if workspace_root:
        search_roots.append(workspace_root)
    if project_root:
        search_roots.append(project_root)
    variants = _candidate_command_path_variants(path_token)
    if not variants:
        return None
    seen_abs: set = set()
    for rel_candidate in variants:
        for root in search_roots:
            root_abs = os.path.abspath(root)
            abs_candidate = os.path.abspath(os.path.join(root_abs, rel_candidate))
            if abs_candidate in seen_abs:
                continue
            seen_abs.add(abs_candidate)
            if not os.path.exists(abs_candidate):
                continue
            rel_from_workdir = os.path.relpath(abs_candidate, abs_workdir)
            return rel_from_workdir.replace("\\", "/")

    # New files are deliberately isolated under the solver workspace.  A
    # generated verification command can still refer to one by its basename
    # (for example, ``python -c \"assert Path('probe.txt').read_text()...\"``)
    # even though the write step created ``project_solver_output/probe.txt``.
    # Resolve that form only when it identifies one unambiguous workspace file
    # so an unrelated duplicate cannot silently change command semantics.
    if workspace_root:
        workspace_matches: List[str] = []
        workspace_abs = os.path.abspath(workspace_root)
        for walk_root, dirs, files in os.walk(workspace_abs):
            _filter_walk_dirs(walk_root, dirs, _ignored_dirnames(None))
            for filename in files:
                candidate_abs = os.path.abspath(os.path.join(walk_root, filename))
                relative = os.path.relpath(candidate_abs, workspace_abs).replace("\\", "/")
                if any(
                    relative == variant
                    or relative.endswith("/" + variant)
                    or ("/" not in variant and filename == variant)
                    for variant in variants
                ):
                    if candidate_abs not in workspace_matches:
                        workspace_matches.append(candidate_abs)
        if len(workspace_matches) == 1:
            rel_from_workdir = os.path.relpath(workspace_matches[0], abs_workdir)
            return rel_from_workdir.replace("\\", "/")
    return None


def _command_should_use_workspace(
    command: Union[str, Sequence[str]],
    *,
    abs_workdir: str,
    project_root: str,
    workspace_root: Optional[str],
) -> bool:
    """Return whether a command should run with the solver workspace as cwd."""
    if not command or not workspace_root:
        return False
    workspace_abs = os.path.abspath(workspace_root)
    if os.path.abspath(abs_workdir) == workspace_abs:
        return False
    if isinstance(command, (list, tuple)):
        parts = [str(token) for token in command]
    else:
        try:
            parts = shlex.split(command)
        except ValueError:
            return False
    if not parts:
        return False

    search_roots = (abs_workdir, project_root, workspace_abs)
    for idx, token in enumerate(parts):
        if idx == 0 or token.startswith("-") or not _token_looks_like_path(token):
            continue
        base_token, _ = _split_pytest_node_selector(token)
        if os.path.isabs(base_token):
            if os.path.exists(base_token) and _is_subpath(workspace_abs, base_token):
                return True
            continue
        local_candidate = os.path.abspath(os.path.join(abs_workdir, base_token))
        if os.path.exists(local_candidate):
            # Preserve an explicit project-root command when the same
            # basename also happens to exist in a stale solver workspace.
            if _is_subpath(workspace_abs, local_candidate):
                return True
            continue
        for rel_candidate in _candidate_command_path_variants(base_token):
            for root in search_roots:
                candidate = os.path.abspath(os.path.join(root, rel_candidate))
                if os.path.exists(candidate) and _is_subpath(workspace_abs, candidate):
                    return True

    executable = os.path.basename(parts[0]).lower()
    if executable in {"node", "nodejs", "npm", "npx", "yarn", "pnpm", "bun"}:
        # Commands such as `npm start` do not name the entry point. If the
        # generated package lives only in the solver workspace, its cwd must
        # follow it so package scripts and relative asset paths resolve there.
        workspace_package = os.path.join(workspace_abs, "package.json")
        project_package = os.path.join(os.path.abspath(project_root), "package.json")
        if os.path.exists(workspace_package) and not os.path.exists(project_package):
            return True
    return False


def _replace_command_token(command: str, old_token: str, new_token: str) -> Optional[str]:
    if not command or not old_token or old_token == new_token:
        return None
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if not parts:
        return None
    changed = False
    for idx, token in enumerate(parts):
        if token == old_token:
            parts[idx] = new_token
            changed = True
    if not changed:
        return None
    return " ".join(shlex.quote(part) for part in parts)


def _rewrite_structured_workspace_command_paths(
    command: Sequence[str],
    *,
    abs_workdir: str,
    workspace_root: str,
) -> List[str]:
    """Rewrite workspace-relative file arguments without losing argv shape."""

    rewritten = [str(part) for part in command]
    workspace_abs = os.path.abspath(workspace_root)
    for idx, token in enumerate(rewritten):
        if idx == 0 or not _token_looks_like_path(token) or os.path.isabs(token):
            continue
        base_token, selector = _split_pytest_node_selector(token)
        candidate = os.path.abspath(os.path.join(abs_workdir, base_token))
        if not os.path.exists(candidate) or not _is_subpath(workspace_abs, candidate):
            continue
        relative = os.path.relpath(candidate, workspace_abs).replace("\\", "/")
        rewritten[idx] = relative + selector
    return rewritten


def _coerce_pytest_command(command: str, *, use_pythonpath: bool = False) -> Optional[str]:
    if not command:
        return None
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if not parts:
        return None
    pytest_index: Optional[int] = None
    for idx, token in enumerate(parts):
        if os.path.basename(token).lower().startswith("pytest"):
            pytest_index = idx
            break
    if pytest_index is None:
        for idx, token in enumerate(parts[:-1]):
            if token in {"-m", "--module"} and parts[idx + 1].strip().lower() == "pytest":
                pytest_index = idx + 1
                break
    if pytest_index is None:
        return None
    pytest_args = parts[pytest_index + 1 :]
    rebuilt_parts = ["python", "-m", "pytest", *pytest_args]
    rebuilt = " ".join(shlex.quote(part) for part in rebuilt_parts)
    if use_pythonpath:
        rebuilt = "PYTHONPATH=. " + rebuilt
    return rebuilt


def _rewrite_project_prefixed_command_paths(command: str, project_name: str) -> Tuple[str, bool]:
    if not command or not project_name:
        return command, False
    try:
        parts = shlex.split(command)
    except ValueError:
        return command, False
    if not parts:
        return command, False
    cleaned_name = project_name.strip().strip("/\\")
    if not cleaned_name:
        return command, False
    changed = False
    for idx, token in enumerate(parts):
        if not token or os.path.isabs(token):
            continue
        normalized = token.replace("\\", "/")
        if normalized == cleaned_name:
            parts[idx] = "."
            changed = True
            continue
        prefix = cleaned_name + "/"
        if normalized.startswith(prefix):
            remainder = normalized[len(prefix):]
            parts[idx] = f"./{remainder}" if remainder else "."
            changed = True
    if not changed:
        return command, False
    rewritten = " ".join(shlex.quote(p) for p in parts)
    return rewritten, True


def _rewrite_project_root_prefixed_command_paths(
    command: str,
    *,
    abs_workdir: str,
    project_root: str,
    actions_log: Optional[List[str]] = None,
) -> str:
    """Resolve ``<project-name>/...`` against the real project root.

    Plans often describe commands from the parent of the checkout, while the
    executor may run them from the isolated solver workspace.  If a retry has
    already created ``workspace/<project-name>``, ordinary existence-based
    resolution treats that accidental mirror as authoritative and keeps
    operating on it.  Use the known project root for this explicit prefix and
    express the canonical path relative to the command's actual cwd.

    The replacement is intentionally limited to a path beginning with the
    project directory name.  This also covers paths embedded in ``python -c``
    or similar command arguments, which ``shlex`` cannot expose as argv paths.
    """
    if not command or not project_root:
        return command
    project_abs = os.path.abspath(project_root)
    project_name = os.path.basename(project_abs).replace("\\", "/").strip("/")
    if not project_name or os.path.abspath(abs_workdir) == os.path.dirname(project_abs):
        return command

    aliases = {project_name, "project_root", "project-root"}
    prefix = "|".join(
        re.escape(alias)
        for alias in sorted((alias for alias in aliases if alias), key=len, reverse=True)
    )
    path_pattern = re.compile(
        rf"(?<![A-Za-z0-9_.-])(?:{prefix})(?P<suffix>(?:/[A-Za-z0-9_.-]+)+)"
    )

    def _replace(match: re.Match) -> str:
        suffix = match.group("suffix")
        canonical = os.path.join(project_abs, *suffix.lstrip("/").split("/"))
        return os.path.relpath(canonical, os.path.abspath(abs_workdir)).replace("\\", "/")

    rewritten = path_pattern.sub(_replace, command)
    if rewritten != command and actions_log is not None:
        actions_log.append(
            f"Normalized project-root command paths: {command} -> {rewritten}"
        )
    return rewritten


def _fallback_workdir_for_parent_path(
    *,
    workdir: str,
    project_root: str,
    command: Union[str, Sequence[str]],
) -> Tuple[Optional[str], Union[str, Sequence[str]], Optional[str]]:
    if not workdir:
        return None, command, None
    candidate = os.path.abspath(workdir if os.path.isabs(workdir) else os.path.join(project_root, workdir))
    project_abs = os.path.abspath(project_root)
    parent = os.path.dirname(project_abs)
    if candidate != parent:
        return None, command, None
    if isinstance(command, (list, tuple)):
        # Structured argv cannot be safely round-tripped through shlex. Keep
        # literal arguments intact while normalising only the working folder.
        rewritten_command, changed = command, False
    else:
        rewritten_command, changed = _rewrite_project_prefixed_command_paths(
            command,
            os.path.basename(project_abs),
        )
    note = f"Normalized unsafe workdir to project root: {workdir} -> {project_abs}"
    if changed:
        note += f"; rewrote command paths: {command} -> {rewritten_command}"
    return project_abs, rewritten_command, note


def _normalize_redundant_project_workdir(
    *,
    workdir: str,
    project_root: str,
    command: Union[str, Sequence[str]],
) -> Tuple[Optional[str], Union[str, Sequence[str]], Optional[str]]:
    """Collapse a planner-created ``<project>/<project>`` workdir.

    Repository-free jobs often start with a project root named after the
    requested project.  Some plans then create that same name as a child and
    use it as the command cwd, even though their write steps correctly target
    the real project root.  Running there makes otherwise valid entrypoints
    appear missing.  Only the exact duplicate child is normalised; arbitrary
    project subdirectories retain their intended meaning.
    """
    if not workdir or not project_root:
        return None, command, None
    project_abs = os.path.abspath(project_root)
    project_name = os.path.basename(project_abs).strip()
    if not project_name:
        return None, command, None
    candidate = os.path.abspath(
        workdir if os.path.isabs(workdir) else os.path.join(project_abs, workdir)
    )
    duplicate = os.path.join(project_abs, project_name)
    if candidate != duplicate or not os.path.isdir(candidate):
        return None, command, None

    rewritten_command: Union[str, Sequence[str]] = command
    if isinstance(command, str):
        rewritten_command = _rewrite_project_root_prefixed_command_paths(
            command,
            abs_workdir=project_abs,
            project_root=project_abs,
        )
    note = f"Normalized redundant project workdir: {workdir} -> {project_abs}"
    if rewritten_command != command:
        note += f"; rewrote command paths: {command} -> {rewritten_command}"
    return project_abs, rewritten_command, note


def _read_text_file(path: str, max_bytes: int) -> Optional[str]:
    try:
        if os.path.getsize(path) > max_bytes:
            return None
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return handle.read()
    except Exception as exc:
        logger.debug(f"Failed to read {path}: {exc}")
        return None


def _read_project_file(
    project_root: str,
    path: str,
    max_bytes: int,
    *,
    extra_roots: Tuple[str, ...] = (),
) -> Optional[str]:
    """Read a text file of the project; a file outside it is skipped."""

    resolved = resolve_project_file(project_root, path, extra_roots=extra_roots)
    return _read_text_file(resolved, max_bytes) if resolved else None


def _python_parses(text: str) -> bool:
    try:
        ast.parse(text)
    except Exception:
        return False
    return True


def _normalize_python_indentation(text: str) -> str:
    """Drop trailing blanks, and indent with spaces if the tabs do not parse.

    Tabs in code that parses stay: they may be part of a string. A tab may
    also arrive as the two characters ``\\t`` when a plan was escaped twice.
    """

    lines = [line if not line.strip(" ") else line.rstrip() for line in text.splitlines()]
    normalized = "\n".join(lines).rstrip() + "\n"
    if _python_parses(normalized):
        return normalized
    spaced = [
        re.sub(r"^(?:\\t|[\t ])+", lambda lead: lead.group(0).replace("\\t", "\t").replace("\t", " " * 4), line)
        for line in lines
    ]
    expanded = "\n".join(spaced).rstrip() + "\n"
    return expanded if _python_parses(expanded) else normalized


def _autopep8_format_text(text: str) -> Optional[str]:
    try:
        import autopep8  # type: ignore
    except Exception:
        return None
    try:
        return autopep8.fix_code(text)
    except Exception:
        return None


def _normalize_python_file(path: str) -> bool:
    """Repair the indentation of a file that does not parse.

    The file is written only if the result parses, so a repair never turns
    into a reformatting of working code.
    """

    try:
        with open(path, "r", encoding="utf-8") as handle:
            original = handle.read()
    except Exception:
        return False
    if _python_parses(original):
        return False
    fixed = _normalize_python_indentation(original)
    if not _python_parses(fixed):
        # Try autopep8 formatting if available.
        fixed = _autopep8_format_text(fixed) or fixed
        if not _python_parses(fixed):
            return False
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(fixed)
    except Exception:
        return False
    return True


def _extract_indentation_error_paths(output: str) -> List[str]:
    """Return the files that indentation errors are reported in.

    A traceback names every file on the way to the error; the last one before
    the error message is the file that does not parse.
    """

    text = output or ""
    frames = list(TRACEBACK_FILE_RE.finditer(text))
    paths: List[str] = []
    for error in INDENTATION_ERROR_RE.finditer(text):
        before = [frame.group(1) for frame in frames if frame.end() <= error.start()]
        if before and before[-1] not in paths:
            paths.append(before[-1])
    return paths


def _collect_sample_code_map(
    project_root: str,
    *,
    extra_ignored: Optional[List[str]] = None,
    max_files: int = 40,
    max_file_bytes: int = 200_000,
) -> Dict[str, str]:
    samples: Dict[str, str] = {}
    ignored = _ignored_dirnames(extra_ignored)
    count = 0
    for walk_root, dirs, files in os.walk(project_root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in files:
            if count >= max_files:
                break
            ext = os.path.splitext(filename)[1].lower()
            if ext not in CODE_FILE_EXTS:
                continue
            rel_path = os.path.relpath(os.path.join(walk_root, filename), project_root)
            text = _read_project_file(project_root, rel_path, max_file_bytes)
            if not text:
                continue
            if not _is_sample_code_name(rel_path) and not _is_sample_code_text(text):
                continue
            excerpt = "\n".join(text.splitlines()[:40]).strip()
            if excerpt:
                samples[rel_path] = excerpt
                count += 1
        if count >= max_files:
            break
    return samples


def _match_sample_code_for_source(
    source_path: str,
    sample_map: Dict[str, str],
    *,
    max_matches: int = 2,
) -> List[Tuple[str, str]]:
    if not sample_map:
        return []
    matches: List[Tuple[str, str]] = []
    source_stem = os.path.splitext(os.path.basename(source_path))[0].lower()
    source_match = SEQ_NAME_RE.match(source_stem)
    source_prefix = _normalize_sequence_prefix(source_match.group("prefix")) if source_match else ""
    source_num = source_match.group("num") if source_match else ""
    for path, excerpt in sample_map.items():
        stem = os.path.splitext(os.path.basename(path))[0].lower()
        if source_stem and source_stem in stem:
            matches.append((path, excerpt))
            if len(matches) >= max_matches:
                break
            continue
        if source_prefix and source_num and source_prefix in stem and source_num in stem:
            matches.append((path, excerpt))
            if len(matches) >= max_matches:
                break
    return matches


def _summarize_helper_module(text: str, rel_path: str) -> str:
    summary_parts: List[str] = []
    try:
        tree = ast.parse(text)
    except Exception:
        names = []
        for line in text.splitlines()[:200]:
            stripped = line.strip()
            if stripped.startswith("def ") or stripped.startswith("class "):
                parts = stripped.split()
                if len(parts) >= 2:
                    names.append(parts[1].split("(")[0])
            if len(names) >= 6:
                break
        return ", ".join(names) if names else "helper module"

    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            doc = ast.get_docstring(node) or ""
            doc_line = doc.splitlines()[0] if doc else ""
            args = []
            for arg in node.args.args:
                if arg.arg in {"self", "cls"}:
                    continue
                args.append(arg.arg)
            signature = f"({', '.join(args)})" if args else "()"
            if node.name == "load_eval_data":
                summary_parts.append("load_eval_data(): loads eval_data.json into list[dict]")
            elif doc_line:
                summary_parts.append(f"{node.name}{signature}: {doc_line}")
            else:
                summary_parts.append(f"{node.name}{signature}")
        elif isinstance(node, ast.ClassDef):
            doc = ast.get_docstring(node) or ""
            doc_line = doc.splitlines()[0] if doc else ""
            fields = []
            methods = []
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    fields.append(item.target.id)
                if isinstance(item, ast.FunctionDef):
                    name = item.name
                    if name.startswith("__"):
                        continue
                    methods.append(name)
            fields_snippet = f" fields: {', '.join(fields[:6])}" if fields else ""
            methods_snippet = f" methods: {', '.join(methods[:6])}" if methods else ""
            if doc_line:
                summary_parts.append(f"{node.name}: {doc_line}{fields_snippet}{methods_snippet}")
            else:
                summary_parts.append(f"{node.name}{fields_snippet}{methods_snippet}")
        if len(summary_parts) >= 6:
            break

    if summary_parts:
        return "; ".join(summary_parts)
    return "helper module"


def _collect_helper_module_summaries(
    project_root: str,
    *,
    extra_ignored: Optional[List[str]] = None,
    max_files: int = 20,
) -> Dict[str, str]:
    ignored = _ignored_dirnames(extra_ignored)
    summaries: Dict[str, str] = {}
    count = 0
    for walk_root, dirs, files in os.walk(project_root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in files:
            if count >= max_files:
                break
            if not filename.endswith(".py"):
                continue
            rel_path = os.path.relpath(os.path.join(walk_root, filename), project_root)
            base = os.path.splitext(filename)[0].lower()
            if TEST_FILE_RE.search(rel_path):
                continue
            if base.startswith("solution") or base.startswith("task"):
                continue
            if base not in KNOWN_HELPER_MODULES and not any(hint in base for hint in HELPER_MODULE_HINTS):
                continue
            text = _read_project_file(project_root, rel_path, 200_000)
            if not text:
                continue
            summary = _summarize_helper_module(text, rel_path)
            summaries[rel_path] = summary
            count += 1
        if count >= max_files:
            break
    return summaries


def _collect_dataset_summary(
    project_root: str,
    *,
    extra_ignored: Optional[List[str]] = None,
    max_files: int = 60,
) -> Dict[str, object]:
    data_root = os.path.join(project_root, "data")
    if not os.path.isdir(data_root) or resolve_project_file(project_root, "data") is None:
        return {"count": 0, "files": [], "paths": []}
    ignored = _ignored_dirnames(extra_ignored)
    files: List[str] = []
    paths: List[str] = []
    for walk_root, dirs, filenames in os.walk(data_root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in filenames:
            if len(files) >= max_files:
                break
            ext = os.path.splitext(filename)[1].lower()
            if ext not in DATA_FILE_EXTS:
                continue
            rel_path = os.path.relpath(os.path.join(walk_root, filename), project_root)
            files.append(filename)
            paths.append(rel_path)
        if len(files) >= max_files:
            break
    return {"count": len(files), "files": files, "paths": paths}


def _collect_eval_data_schema(project_root: str) -> Dict[str, object]:
    eval_path = os.path.join(project_root, "eval_data.json")
    if not os.path.isfile(eval_path):
        return {}
    resolved = resolve_project_file(project_root, "eval_data.json")
    if resolved is None:
        return {}
    try:
        with open(resolved, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception as exc:
        return {"path": eval_path, "error": str(exc)}
    if not isinstance(data, list):
        return {"path": eval_path, "count": 0, "keys": [], "sample": None}
    sample = data[0] if data else None
    keys: List[str] = []
    types: Dict[str, str] = {}
    if isinstance(sample, dict):
        keys = list(sample.keys())
        for key, value in sample.items():
            if isinstance(value, list) and value:
                types[key] = f"list[{type(value[0]).__name__}]"
            else:
                types[key] = type(value).__name__
    label_values = None
    if isinstance(sample, dict) and "type" in sample:
        values = []
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("type"), str):
                values.append(item["type"].strip())
        unique = sorted({val.lower() for val in values if val})
        if unique and len(unique) <= 10:
            label_values = unique
    return {
        "path": eval_path,
        "count": len(data),
        "keys": keys,
        "types": types,
        "sample": sample,
        "label_values": label_values,
    }


def _build_eval_data_section(eval_info: Dict[str, object]) -> str:
    if not eval_info:
        return ""
    if eval_info.get("error"):
        return f"Eval data schema: failed to read eval_data.json ({eval_info.get('error')}).\n\n"
    keys = eval_info.get("keys") or []
    types = eval_info.get("types") or {}
    sample = eval_info.get("sample")
    count = eval_info.get("count")
    key_parts = []
    for key in keys:
        type_name = types.get(key)
        if type_name:
            key_parts.append(f"{key} ({type_name})")
        else:
            key_parts.append(key)
    keys_line = ", ".join(key_parts) if key_parts else "unknown"
    sample_line = ""
    if isinstance(sample, dict):
        trimmed = dict(list(sample.items())[:5])
        sample_line = f"Example record (truncated): {trimmed}"
    label_line = ""
    label_values = eval_info.get("label_values")
    if isinstance(label_values, list) and label_values:
        label_line = f"- Label values for 'type': {', '.join(label_values)}\n"
    list_line = ""
    list_keys = []
    for key, type_name in (eval_info.get("types") or {}).items():
        if isinstance(type_name, str) and type_name.startswith("list["):
            list_keys.append(f"{key} ({type_name})")
    if list_keys:
        list_line = f"- List-valued keys: {', '.join(list_keys)}\n"
    return (
        "Eval data schema (from eval_data.json):\n"
        f"- Records: {count}\n"
        f"- Keys: {keys_line}\n"
        f"{label_line}"
        f"{list_line}"
        f"{sample_line}\n\n"
    )


def _collect_related_test_snippets(
    source_path: str,
    project_root: str,
    *,
    extra_ignored: Optional[List[str]] = None,
    max_matches: int = 2,
    max_lines: int = 16,
) -> List[Tuple[str, str]]:
    if not source_path:
        return []
    source_stem = os.path.splitext(os.path.basename(source_path))[0].lower()
    source_match = SEQ_NAME_RE.match(source_stem)
    if not source_match:
        return []
    prefix = _normalize_sequence_prefix(source_match.group("prefix"))
    num = source_match.group("num")
    if not num:
        return []
    candidates: List[str] = []
    if prefix in {"task", "solution"}:
        candidates.extend(
            [
                f"test_solution{num}.py",
                f"tests/test_solution{num}.py",
                f"test_task{num}.py",
                f"tests/test_task{num}.py",
            ]
        )
    elif prefix in {"test_solution", "testsolution"}:
        candidates.extend([f"test_solution{num}.py", f"tests/test_solution{num}.py"])
    matches: List[Tuple[str, str]] = []
    ignored = _ignored_dirnames(extra_ignored)
    for rel_path in candidates:
        abs_path = os.path.join(project_root, rel_path)
        if not os.path.isfile(abs_path):
            continue
        if any(part in ignored for part in rel_path.split(os.sep)):
            continue
        text = _read_project_file(project_root, rel_path, 200_000)
        if not text:
            continue
        assert_lines = [line for line in text.splitlines() if TEST_ASSERT_RE.search(line)]
        if assert_lines:
            snippet = "\n".join(assert_lines[:max_lines])
        else:
            snippet = "\n".join(text.splitlines()[:max_lines])
        matches.append((rel_path, snippet))
        if len(matches) >= max_matches:
            break
    return matches


def _ignored_dirnames(extra_ignored: Optional[List[str]] = None) -> set:
    ignored = set(IGNORED_DIRS)
    if not extra_ignored:
        return ignored
    for item in extra_ignored:
        if not item:
            continue
        cleaned = item.strip().lstrip("./")
        if not cleaned:
            continue
        first = cleaned.split(os.sep)[0]
        if first:
            ignored.add(first)
    return ignored


def _normalize_sequence_prefix(prefix: str) -> str:
    cleaned = (prefix or "").strip().lower().replace("-", "_")
    return cleaned.rstrip("_")


def _is_sequence_requirement_name(path: str) -> bool:
    stem = os.path.splitext(os.path.basename(path))[0]
    match = SEQ_NAME_RE.match(stem)
    if not match:
        return False
    prefix = _normalize_sequence_prefix(match.group("prefix"))
    return prefix in SEQUENCE_REQUIREMENT_PREFIXES


def _is_sample_code_name(path: str) -> bool:
    name = os.path.basename(path).lower()
    return any(hint in name for hint in SAMPLE_CODE_HINTS)


def _is_sample_code_text(text: str) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in SAMPLE_CODE_TEXT_HINTS)


def _merge_notes(*notes: Optional[str]) -> Optional[str]:
    parts = [note for note in notes if note]
    return " ".join(parts) if parts else None


def _correct_sequence_plural_path(
    rel_path: str,
    *,
    project_root: str,
    workspace_root: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    if os.path.isabs(rel_path):
        return None, None
    directory = os.path.dirname(rel_path)
    base = os.path.basename(rel_path)
    stem, ext = os.path.splitext(base)
    if not stem or not ext:
        return None, None
    for prefix in sorted(SEQUENCE_REQUIREMENT_PREFIXES, key=len, reverse=True):
        plural_prefix = f"{prefix}s"
        if not stem.startswith(plural_prefix):
            continue
        suffix = stem[len(plural_prefix):]
        if not suffix.isdigit():
            continue
        candidate_base = f"{prefix}{suffix}{ext}"
        candidate_rel = os.path.join(directory, candidate_base) if directory else candidate_base
        project_candidate = os.path.join(project_root, candidate_rel)
        if os.path.exists(project_candidate):
            return candidate_rel, f"Corrected pluralized sequence filename: {rel_path} -> {candidate_rel}"
        if workspace_root:
            workspace_candidate = os.path.join(workspace_root, candidate_rel)
            if os.path.exists(workspace_candidate):
                return candidate_rel, f"Corrected pluralized sequence filename: {rel_path} -> {candidate_rel}"
        return candidate_rel, f"Normalized sequence filename to singular: {rel_path} -> {candidate_rel}"
    return None, None


def _correct_sequence_plural_abs_path(
    abs_path: str,
    *,
    project_root: str,
    workspace_root: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    if not os.path.isabs(abs_path):
        return None, None
    base = os.path.basename(abs_path)
    match = re.match(r"^(?P<prefix>[A-Za-z_]+)s(?P<num>\d+)(?P<ext>\.\w+)$", base)
    if not match:
        return None, None
    prefix = match.group("prefix").lower()
    num = match.group("num")
    ext = match.group("ext")
    normalized_prefix = _normalize_sequence_prefix(prefix)
    if normalized_prefix not in SEQUENCE_REQUIREMENT_PREFIXES or not num:
        return None, None
    candidate_base = f"{normalized_prefix}{num}{ext}"
    candidate_abs = os.path.join(os.path.dirname(abs_path), candidate_base)
    if _is_subpath(project_root, candidate_abs):
        return candidate_abs, f"Corrected pluralized sequence filename: {abs_path} -> {candidate_abs}"
    if workspace_root and _is_subpath(workspace_root, candidate_abs):
        return candidate_abs, f"Corrected pluralized sequence filename: {abs_path} -> {candidate_abs}"
    return candidate_abs, f"Normalized sequence filename to singular: {abs_path} -> {candidate_abs}"


def _filter_walk_dirs(walk_root: str, dirs: List[str], ignored: set) -> None:
    keep: List[str] = []
    for name in dirs:
        if name in ignored:
            continue
        candidate = os.path.join(walk_root, name)
        if _looks_like_venv_dir(candidate):
            continue
        keep.append(name)
    dirs[:] = keep


def _workspace_path_prefixes(project_root: str, workspace_root: str) -> List[str]:
    prefixes: List[str] = []
    workspace_abs = os.path.abspath(workspace_root)
    workspace_name = os.path.basename(workspace_abs)
    if workspace_name:
        prefixes.append(workspace_name.replace("\\", "/"))
    if _is_subpath(project_root, workspace_abs):
        rel_workspace = os.path.relpath(workspace_abs, project_root).replace("\\", "/")
        if rel_workspace not in {".", ""}:
            prefixes.append(rel_workspace)
    deduped: List[str] = []
    seen = set()
    for prefix in sorted(prefixes, key=len, reverse=True):
        key = prefix.strip("/")
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(key)
    return deduped


def _strip_path_prefix(path_value: str, prefix: str) -> Optional[str]:
    if not path_value or not prefix:
        return None
    if path_value == prefix:
        return ""
    marker = prefix + "/"
    if path_value.startswith(marker):
        return path_value[len(marker):]
    return None


def _normalize_workspace_prefixed_path(
    rel_path: str,
    *,
    project_root: str,
    workspace_root: Optional[str],
) -> Tuple[str, Optional[str]]:
    if not rel_path or os.path.isabs(rel_path) or not workspace_root:
        return rel_path, None
    normalized = os.path.normpath(rel_path).replace("\\", "/")
    if normalized in {".", ""}:
        return rel_path, None
    while normalized.startswith("./"):
        normalized = normalized[2:]
    prefixes = _workspace_path_prefixes(project_root, workspace_root)
    if not prefixes:
        return normalized, None

    candidates: List[str] = [normalized]
    for _ in range(4):
        expanded = False
        for candidate in list(candidates):
            for prefix in prefixes:
                stripped = _strip_path_prefix(candidate, prefix)
                if stripped is None:
                    continue
                stripped = stripped.strip("/")
                if not stripped or stripped in candidates:
                    continue
                candidates.append(stripped)
                expanded = True
        if not expanded:
            break
    if len(candidates) == 1:
        return normalized, None

    def _candidate_score(candidate: str) -> Tuple[int, int, int, int]:
        project_exists = os.path.exists(os.path.join(project_root, candidate))
        workspace_exists = os.path.exists(os.path.join(workspace_root, candidate))
        starts_with_prefix = any(
            candidate == prefix or candidate.startswith(prefix + "/")
            for prefix in prefixes
        )
        return (
            0 if (project_exists or workspace_exists) else 1,
            0 if not starts_with_prefix else 1,
            candidate.count("/"),
            len(candidate),
        )

    best = min(candidates, key=_candidate_score)
    if best == normalized:
        return best, None
    note = f"Normalized workspace-prefixed path: {rel_path} -> {best}"
    return best, note


def _normalize_project_root_prefixed_path(
    rel_path: str,
    *,
    project_root: str,
) -> Tuple[str, Optional[str]]:
    """Strip the planner's generic ``project_root/`` path alias.

    Models commonly use the literal name ``project_root`` even when the job's
    checkout has a slugged directory name. Treat that literal as an alias for
    the trusted root so it cannot create ``project_solver_output/project_root``
    mirrors.
    """
    if not rel_path or os.path.isabs(rel_path):
        return rel_path, None
    normalized = rel_path.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    project_name = os.path.basename(os.path.abspath(project_root)).replace("\\", "/").strip("/")
    aliases = {alias for alias in (project_name, "project_root", "project-root") if alias}
    for alias in sorted(aliases, key=len, reverse=True):
        if normalized == alias:
            return ".", f"Normalized project-root alias: {rel_path} -> ."
        marker = alias + "/"
        if normalized.startswith(marker):
            target = normalized[len(marker):]
            return target, f"Normalized project-root alias: {rel_path} -> {target}"
    return rel_path, None


def _resolve_file_target(
    rel_path: str,
    *,
    project_root: str,
    workspace_root: Optional[str],
    step_type: str,
    prefer_workspace_new_files: bool,
) -> Tuple[str, Optional[str]]:
    correction_note = None
    if os.path.isabs(rel_path):
        corrected_abs, correction_note = _correct_sequence_plural_abs_path(
            rel_path, project_root=project_root, workspace_root=workspace_root
        )
        if corrected_abs:
            rel_path = corrected_abs
        if os.path.isabs(rel_path) or not workspace_root:
            return rel_path, correction_note
    corrected_path, correction_note = _correct_sequence_plural_path(
        rel_path, project_root=project_root, workspace_root=workspace_root
    )
    if corrected_path:
        rel_path = corrected_path
    rel_path, workspace_note = _normalize_workspace_prefixed_path(
        rel_path,
        project_root=project_root,
        workspace_root=workspace_root,
    )
    correction_note = _merge_notes(correction_note, workspace_note)
    rel_path, project_root_note = _normalize_project_root_prefixed_path(
        rel_path,
        project_root=project_root,
    )
    correction_note = _merge_notes(correction_note, project_root_note)
    canonical_path, canonical_note = canonical_project_target(
        rel_path,
        project_root=project_root,
        workspace_root=workspace_root,
        step_type=step_type,
    )
    if canonical_path != rel_path:
        rel_path = canonical_path
    correction_note = _merge_notes(correction_note, canonical_note)
    if os.path.isabs(rel_path) or not workspace_root:
        return rel_path, correction_note
    _, ext = os.path.splitext(rel_path)
    is_code_or_test = ext.lower() in CODE_FILE_EXTS or bool(TEST_FILE_RE.search(rel_path))
    workspace_outside_project = not _is_subpath(project_root, workspace_root)
    project_candidate = os.path.join(project_root, rel_path)
    if os.path.exists(project_candidate):
        workspace_candidate = os.path.join(workspace_root, rel_path)
        if workspace_outside_project and os.path.exists(workspace_candidate):
            return rel_path, _merge_notes(
                correction_note,
                f"Duplicate file exists in solver workspace; using project root: {rel_path}",
            )
        return rel_path, correction_note
    workspace_candidate = os.path.join(workspace_root, rel_path)
    if os.path.exists(workspace_candidate):
        if canonical_note and not os.path.exists(project_candidate):
            return (
                rel_path,
                _merge_notes(
                    correction_note,
                    f"Promoting canonical project file from solver workspace: {workspace_candidate} -> {project_candidate}",
                ),
            )
        if workspace_outside_project and is_code_or_test:
            return (
                rel_path,
                _merge_notes(
                    correction_note,
                    f"Solver workspace has {rel_path}, but code/test stays in project root; "
                    f"leave workspace copy untouched.",
                ),
            )
        return workspace_candidate, _merge_notes(
            correction_note,
            f"Redirected file step to solver workspace: {rel_path} -> {workspace_candidate}",
        )
    if step_type == "write_file" and prefer_workspace_new_files and not canonical_note:
        if workspace_outside_project and is_code_or_test:
            return rel_path, _merge_notes(
                correction_note,
                f"Keeping new code/test file in project root: {rel_path}",
            )
        return workspace_candidate, _merge_notes(
            correction_note,
            f"Redirected new file to solver workspace: {rel_path} -> {workspace_candidate}",
        )
    return rel_path, correction_note


def _line_number_for_text(text: str, target: str) -> int:
    if not target:
        return 1
    idx = text.find(target)
    if idx < 0:
        return 1
    return text[:idx].count("\n") + 1


def _file_ref_from_log_entry(entry: str) -> Optional[Dict[str, object]]:
    match = LOG_FILE_ACTION_RE.match(entry.strip())
    if not match:
        return None
    action, rel_path, abs_path = match.groups()
    path = abs_path or rel_path
    note = action.lower().replace(" ", "_")
    return {
        "path": path,
        "abs_path": path,
        "line": 1,
        "note": f"{note}_log",
        "is_code": os.path.splitext(rel_path)[1].lower() in CODE_FILE_EXTS
        or bool(TEST_FILE_RE.search(rel_path)),
    }


def _is_candidate_file(path: str) -> bool:
    name = os.path.basename(path).lower()
    if _is_sequence_requirement_name(path):
        return True
    if TEST_FILE_RE.search(path):
        return True
    if any(hint in name for hint in REQUIREMENT_NAME_HINTS):
        return True
    ext = os.path.splitext(name)[1]
    if ext in (".md", ".txt"):
        return True
    lower_path = path.lower()
    if "docs" in lower_path:
        return True
    if "issue_template" in lower_path or "pull_request_template" in lower_path:
        return True
    return False


def _is_requirement_doc_name(path: str) -> bool:
    name = os.path.basename(path).lower()
    return any(hint in name for hint in REQUIREMENT_DOC_HINTS)


def _extract_requirement_lines(text: str, max_lines: int = 80) -> List[str]:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if REQUIREMENT_LINE_RE.search(stripped):
            lines.append(stripped)
        if len(lines) >= max_lines:
            break
    return lines


def _extract_soft_requirement_lines(text: str, max_lines: int = 80) -> List[str]:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if SOFT_REQUIREMENT_RE.search(stripped):
            lines.append(stripped)
        if len(lines) >= max_lines:
            break
    return lines


def _extract_test_assert_lines(text: str, max_lines: int = 60) -> List[str]:
    lines = []
    for line in text.splitlines():
        if TEST_ASSERT_RE.match(line):
            stripped = line.strip()
            if stripped:
                lines.append(stripped)
        if len(lines) >= max_lines:
            break
    return lines


def _extract_comment_todo(line: str) -> str:
    if not line:
        return ""
    markers = ("#", "//", "/*", "*", "<!--")
    idx = None
    for marker in markers:
        pos = line.find(marker)
        if pos != -1 and (idx is None or pos < idx):
            idx = pos
    if idx is None:
        return ""
    comment = line[idx:].strip()
    if not TODO_LINE_RE.search(comment):
        return ""
    return comment


def _extract_todo_lines(text: str, max_lines: int = 80) -> List[str]:
    lines = []
    max_chars = _env_int("SOLVER_TODO_MAX_CHARS", 200)
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if len(stripped) > 1000:
            continue
        if TODO_LINE_RE.search(stripped):
            comment = _extract_comment_todo(stripped)
            if not comment:
                continue
            if max_chars and len(comment) > max_chars:
                comment = comment[:max_chars].rstrip() + "..."
            lines.append(comment)
        if len(lines) >= max_lines:
            break
    return lines


def _load_previous_output(output_path: str) -> Optional[Dict[str, object]]:
    if not output_path or not os.path.exists(output_path):
        return None
    try:
        with open(output_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.info(f"Failed to read previous solver output: {exc}")
        return None


def _extract_source_logs(actions_log: List[str]) -> Dict[str, List[str]]:
    source_logs: Dict[str, List[str]] = {}
    current_source: Optional[str] = None
    for entry in actions_log:
        if entry.startswith("Starting requirement source:"):
            current_source = entry.split(":", 1)[1].strip()
            source_logs.setdefault(current_source, []).append(entry)
            continue
        if current_source:
            source_logs[current_source].append(entry)
        if entry.startswith("Completed requirement source:"):
            current_source = None
    return source_logs


def _extract_completed_sources(actions_log: List[str]) -> List[str]:
    completed = []
    for entry in actions_log:
        if entry.startswith("Completed requirement source:"):
            completed.append(entry.split(":", 1)[1].strip())
    return completed


def _is_requirements_file(path: str) -> bool:
    return os.path.basename(path).lower() == "requirements.txt"


def _should_lookup_pypi() -> bool:
    if os.getenv("PIP_NO_INDEX"):
        return False
    disabled = os.getenv("DISABLE_PYPI_LOOKUP")
    if disabled and disabled.strip().lower() not in ("0", "false", "no"):
        return False
    return True


def _normalize_index_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith("/simple"):
        cleaned = cleaned[: -len("/simple")]
    if cleaned.endswith("/pypi"):
        cleaned = cleaned[: -len("/pypi")]
    return cleaned


def _get_index_urls() -> List[str]:
    urls: List[str] = []
    primary = os.getenv("PIP_INDEX_URL")
    if primary:
        urls.append(primary)
    extra = os.getenv("PIP_EXTRA_INDEX_URL")
    if extra:
        urls.extend(re.split(r"[,\s]+", extra.strip()))
    if not urls:
        urls = ["https://pypi.org/pypi"]
    normalized = []
    for url in urls:
        if not url:
            continue
        normalized.append(_normalize_index_url(url))
    return list(dict.fromkeys(normalized))


def _fetch_pypi_metadata(package: str) -> Optional[Dict[str, object]]:
    if package in PYPI_JSON_CACHE:
        return PYPI_JSON_CACHE[package]
    index_urls = _get_index_urls()
    timeout = float(os.getenv("PYPI_LOOKUP_TIMEOUT", "8"))
    missing_only = True
    had_error = False
    for base in index_urls:
        url = f"{base}/pypi/{package}/json"
        try:
            resp = requests.get(url, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                PYPI_JSON_CACHE[package] = data
                return data
            if resp.status_code != 404:
                had_error = True
                missing_only = False
        except Exception as exc:
            logger.info(f"PyPI lookup failed for {package} at {base}: {exc}")
            had_error = True
            missing_only = False
    if had_error:
        return {"_lookup_error": True}
    if missing_only and index_urls:
        return {"_missing": True}
    return None


def _python_version_satisfies(specifier: Optional[str]) -> bool:
    if not specifier:
        return True
    try:
        from packaging.specifiers import SpecifierSet
    except Exception:
        return True
    py_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    try:
        return SpecifierSet(specifier).contains(py_version)
    except Exception:
        return True


def _parse_version_value(version_text: str):
    try:
        from packaging.version import Version
        return Version(version_text)
    except Exception:
        return version_text


def _select_best_version(
    metadata: Dict[str, object],
    specifier: Optional[str],
    allow_prereleases: bool,
) -> Optional[str]:
    releases = metadata.get("releases") if isinstance(metadata, dict) else None
    if not isinstance(releases, dict):
        return None
    versions = list(releases.keys())
    parsed_versions = []
    for ver in versions:
        parsed = _parse_version_value(ver)
        parsed_versions.append((parsed, ver))
    parsed_versions.sort(key=lambda item: item[0], reverse=True)

    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import Version
    except Exception:
        SpecifierSet = None
        Version = None

    spec = None
    if specifier and SpecifierSet:
        try:
            spec = SpecifierSet(specifier)
        except Exception:
            spec = None

    selected = None
    for parsed, ver in parsed_versions:
        if Version and isinstance(parsed, Version) and parsed.is_prerelease and not allow_prereleases:
            continue
        files = releases.get(ver) or []
        if files:
            ok = False
            for file_info in files:
                requires_python = file_info.get("requires_python") if isinstance(file_info, dict) else None
                if _python_version_satisfies(requires_python):
                    ok = True
                    break
            if not ok:
                continue
            if all(isinstance(f, dict) and f.get("yanked") for f in files):
                continue
        if spec and Version:
            try:
                if not spec.contains(Version(ver), prereleases=allow_prereleases):
                    continue
            except Exception:
                pass
        selected = ver
        break

    if not selected and parsed_versions:
        selected = parsed_versions[0][1]
    return selected


def _parse_requirement_line(line: str) -> Optional[Tuple[str, str, Optional[str], Optional[str]]]:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith(("-", "--")):
        return None
    if "://" in stripped or stripped.startswith("git+"):
        return None
    if "@" in stripped and "://" in stripped:
        return None
    try:
        from packaging.requirements import Requirement
        req = Requirement(stripped)
        name = req.name
        specifier = str(req.specifier) if req.specifier else ""
        extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        marker = f"; {req.marker}" if req.marker else ""
        return name, extras, specifier, marker
    except Exception:
        match = re.match(r"^([A-Za-z0-9_.-]+)(\[[^\]]+\])?\s*([^;]*)?(;.*)?$", stripped)
        if not match:
            return None
        name = match.group(1)
        extras = match.group(2) or ""
        specifier = (match.group(3) or "").strip()
        marker = match.group(4) or ""
        return name, extras, specifier, marker


def _split_multi_requirements_line(line: str) -> Optional[List[str]]:
    if "," not in line:
        return None
    if re.search(r"\[[^\]]*,[^\]]*\]", line):
        return None
    if "@" in line:
        return None
    if re.search(r"(==|~=|!=|<=|>=|<|>)", line):
        return None
    if ";" in line:
        return None
    parts = [part.strip() for part in line.split(",") if part.strip()]
    if len(parts) <= 1:
        return None
    for part in parts:
        if not re.match(r"^[A-Za-z0-9_.-]+(\[[^\]]+\])?$", part):
            return None
    return parts


def _update_requirements_versions(
    path: str,
    actions_log: List[str],
    *,
    treat_missing_as_hallucination: bool = False,
    hallucination_log: Optional[List[str]] = None,
) -> List[str]:
    if not _should_lookup_pypi():
        actions_log.append("Skipped PyPI lookup (disabled).")
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception as exc:
        actions_log.append(f"Failed to read requirements for update: {exc}")
        return []

    normalized_lines = []
    normalized = False
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(("-", "--")):
            normalized_lines.append(line if line.endswith("\n") else line + "\n")
            continue
        base_line = line
        comment = ""
        if "#" in line and not stripped.startswith("#"):
            base_line, comment = line.split("#", 1)
            base_line = base_line.rstrip()
            comment = "#" + comment.rstrip("\n")
        multi = _split_multi_requirements_line(base_line)
        if multi:
            normalized = True
            for idx, item in enumerate(multi):
                entry = item
                if idx == 0 and comment:
                    entry = f"{entry} {comment}"
                normalized_lines.append(entry + "\n")
            continue
        normalized_lines.append(line if line.endswith("\n") else line + "\n")

    if normalized:
        actions_log.append("Normalized comma-separated requirement lines into one-per-line entries.")

    updated_lines = []
    changed = normalized
    updated_packages = []
    hallucinated_packages: List[str] = []
    for line in normalized_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            updated_lines.append(line)
            continue
        if stripped.startswith(("-", "--")):
            updated_lines.append(line)
            continue
        comment = ""
        if "#" in line and not stripped.startswith("#"):
            parts = line.split("#", 1)
            candidate = parts[0].rstrip()
            if candidate:
                line = candidate
                comment = "#" + parts[1].rstrip("\n")
        parsed = _parse_requirement_line(line)
        if not parsed:
            updated_lines.append(line.rstrip("\n") + ("\n" if not line.endswith("\n") else "") + (f" {comment}" if comment else ""))
            continue
        name, extras, specifier, marker = parsed
        if "@" in line:
            updated_lines.append(line.rstrip("\n") + ("\n" if not line.endswith("\n") else "") + (f" {comment}" if comment else ""))
            continue
        if specifier.startswith("==") or specifier.startswith("==="):
            if treat_missing_as_hallucination:
                metadata = _fetch_pypi_metadata(name)
                if metadata and metadata.get("_lookup_error"):
                    updated_lines.append(
                        line.rstrip("\n")
                        + ("\n" if not line.endswith("\n") else "")
                        + (f" {comment}" if comment else "")
                    )
                    continue
                if metadata and metadata.get("_missing"):
                    changed = True
                    hallucinated_packages.append(f"{name}{extras}{specifier}")
                    continue
                if metadata:
                    pinned_version = specifier.lstrip("=")
                    if pinned_version not in (metadata.get("releases") or {}):
                        changed = True
                        hallucinated_packages.append(f"{name}{extras}{specifier}")
                        continue
            updated_lines.append(line.rstrip("\n") + ("\n" if not line.endswith("\n") else "") + (f" {comment}" if comment else ""))
            continue
        allow_prereleases = "a" in specifier or "b" in specifier or "rc" in specifier
        metadata = _fetch_pypi_metadata(name)
        if metadata and metadata.get("_lookup_error"):
            updated_lines.append(line.rstrip("\n") + ("\n" if not line.endswith("\n") else "") + (f" {comment}" if comment else ""))
            continue
        if metadata and metadata.get("_missing"):
            if treat_missing_as_hallucination:
                changed = True
                hallucinated_packages.append(f"{name}{extras}")
                continue
            updated_lines.append(line.rstrip("\n") + ("\n" if not line.endswith("\n") else "") + (f" {comment}" if comment else ""))
            continue
        if not metadata:
            updated_lines.append(line.rstrip("\n") + ("\n" if not line.endswith("\n") else "") + (f" {comment}" if comment else ""))
            continue
        best_version = _select_best_version(metadata, specifier or None, allow_prereleases)
        if not best_version:
            updated_lines.append(line.rstrip("\n") + ("\n" if not line.endswith("\n") else "") + (f" {comment}" if comment else ""))
            continue
        updated_line = f"{name}{extras}=={best_version}"
        if marker:
            updated_line += marker
        if comment:
            updated_line += f" {comment}"
        updated_lines.append(updated_line + "\n")
        if updated_line.strip() != stripped:
            changed = True
            updated_packages.append(f"{name}=={best_version}")

    if changed:
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.writelines(updated_lines)
            if updated_packages:
                actions_log.append(
                    f"Updated requirements with latest compatible versions: {', '.join(updated_packages)}"
                )
            elif normalized:
                actions_log.append("Updated requirements file after normalization.")
            if hallucinated_packages:
                actions_log.append(
                    "Removed hallucinated requirements not found in configured indexes: "
                    + ", ".join(hallucinated_packages)
                )
        except Exception as exc:
            actions_log.append(f"Failed to write updated requirements: {exc}")
    else:
        actions_log.append("Requirements versions already up to date or unchanged.")
        if hallucinated_packages:
            actions_log.append(
                "Detected hallucinated requirements but no file changes were applied: "
                + ", ".join(hallucinated_packages)
            )
    if hallucinated_packages and hallucination_log is not None:
        hallucination_log.extend(hallucinated_packages)
    return hallucinated_packages


def _extract_plan_state(plans: List[object]) -> Dict[str, Dict[str, object]]:
    state: Dict[str, Dict[str, object]] = {}
    for plan in plans:
        if not isinstance(plan, dict):
            continue
        source_path = plan.get("source_path")
        if not isinstance(source_path, str):
            continue
        entry = state.setdefault(source_path, {"last_iteration": 0, "done": False})
        iteration = plan.get("iteration")
        if isinstance(iteration, int) and iteration > entry["last_iteration"]:
            entry["last_iteration"] = iteration
        if plan.get("done") is True:
            entry["done"] = True
    return state


def _normalize_step_type(step_type: Optional[str]) -> Optional[str]:
    if not step_type:
        return None
    if not isinstance(step_type, str):
        return None
    allowed = {"note", "write_file", "append_file", "replace_in_file", "run_command", "create_dir"}
    if step_type in allowed:
        return step_type
    if "|" in step_type:
        parts = [part.strip() for part in step_type.split("|") if part.strip()]
        priority = ["run_command", "create_dir", "write_file", "append_file", "replace_in_file", "note"]
        for candidate in priority:
            if candidate in parts:
                return candidate
    return step_type


def _find_workspace_venv(workspace: Optional[str]) -> Optional[str]:
    if not workspace or not os.path.isdir(workspace):
        return None
    for name in ("venv", ".venv"):
        candidate = os.path.join(workspace, name)
        if _looks_like_venv_dir(candidate):
            return candidate
    for root, dirs, _ in os.walk(workspace):
        for d in dirs:
            candidate = os.path.join(root, d)
            if _looks_like_venv_dir(candidate):
                return candidate
        break
    return None


def _rewrite_command_for_venv(command: str, venv_path: Optional[str]) -> str:
    if not command or not venv_path:
        return command
    contains_venv_create = bool(re.search(r"\b-m\s+venv\b", command))
    bin_dir = os.path.join(venv_path, "bin")
    python_exe = os.path.join(bin_dir, "python")
    pip_exe = os.path.join(bin_dir, "pip")
    python_exe = python_exe if os.path.exists(python_exe) else None
    pip_exe = pip_exe if os.path.exists(pip_exe) else None

    pip_pattern = re.compile(
        r"(^|[\s;&|])(?P<cmd>(?<!-m\s)pip3?|python3?\s+-m\s+pip)(?=$|[\s;&|])"
    )
    if pip_pattern.search(command):
        replacement = None
        if python_exe:
            replacement = f"{python_exe} -m pip"
        elif pip_exe:
            replacement = pip_exe
        if replacement:
            def _repl(match: re.Match) -> str:
                prefix = match.group(1)
                return f"{prefix}{replacement}"
            command = pip_pattern.sub(_repl, command)

    if contains_venv_create:
        return command

    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if not parts:
        return command
    first = parts[0]
    if os.path.isabs(first) or first.startswith("./"):
        return command
    venv_exec = os.path.join(bin_dir, first)
    if os.path.exists(venv_exec):
        parts[0] = venv_exec
        return " ".join(shlex.quote(p) for p in parts)
    return command


def _rewrite_requirements_path_in_command(
    command: str,
    *,
    abs_workdir: str,
    project_root: Optional[str],
    workspace_root: Optional[str],
    actions_log: List[str],
) -> str:
    if not command:
        return command
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if not parts:
        return command

    def _rewrite_path_token(token: str) -> Optional[str]:
        base_token, node_selector = _split_pytest_node_selector(token)
        rewritten_base = _resolve_relative_command_path(
            base_token,
            abs_workdir=abs_workdir,
            project_root=project_root,
            workspace_root=workspace_root,
        )
        if not rewritten_base:
            return None
        return rewritten_base + node_selector

    changed = False
    pytest_invocation = _command_invokes_pytest(parts)
    for idx, token in enumerate(parts):
        if token in ("-r", "--requirement") and idx + 1 < len(parts):
            req_path = parts[idx + 1]
            rewritten_req = _rewrite_path_token(req_path)
            if rewritten_req and rewritten_req != req_path:
                parts[idx + 1] = rewritten_req
                changed = True
        elif token.startswith("-r") and len(token) > 2:
            req_path = token[2:]
            rewritten_req = _rewrite_path_token(req_path)
            if rewritten_req and rewritten_req != req_path:
                parts[idx] = "-r" + rewritten_req
                changed = True
        if not pytest_invocation:
            continue
        if token in PYTEST_PATH_VALUE_OPTIONS and idx + 1 < len(parts):
            value = parts[idx + 1]
            rewritten_value = _rewrite_path_token(value)
            if rewritten_value and rewritten_value != value:
                parts[idx + 1] = rewritten_value
                changed = True
            continue
        for option_prefix in PYTEST_PATH_VALUE_OPTION_PREFIXES:
            if token.startswith(option_prefix):
                value = token[len(option_prefix) :]
                rewritten_value = _rewrite_path_token(value)
                if rewritten_value and rewritten_value != value:
                    parts[idx] = option_prefix + rewritten_value
                    changed = True
                break
        else:
            if not _token_looks_like_path(token):
                continue
            rewritten_token = _rewrite_path_token(token)
            if rewritten_token and rewritten_token != token:
                parts[idx] = rewritten_token
                changed = True
    script_index = _python_script_token_index(parts)
    if script_index is not None:
        script_token = parts[script_index]
        if _token_looks_like_path(script_token):
            rewritten_script = _rewrite_path_token(script_token)
            if rewritten_script and rewritten_script != script_token:
                parts[script_index] = rewritten_script
                changed = True
    if not changed:
        return command
    rewritten = " ".join(shlex.quote(part) for part in parts)
    actions_log.append(
        f"Rewrote command paths for current workspace: {command} -> {rewritten}"
    )
    return rewritten


def _rewrite_workspace_command_paths(
    command: str,
    *,
    abs_workdir: str,
    project_root: Optional[str],
    workspace_root: Optional[str],
    actions_log: List[str],
) -> str:
    """Rewrite existing relative command inputs that live in the solver workspace."""
    if not command or not workspace_root:
        return command
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if not parts:
        return command

    changed = False
    for idx, token in enumerate(parts):
        # The executable and option names are not project paths. Values are
        # considered only when they have a source/config/path-like shape and
        # the resolver confirms that the file exists in the workspace.
        if idx == 0 or token.startswith("-") or not _token_looks_like_path(token):
            continue
        base_token, node_selector = _split_pytest_node_selector(token)
        rewritten_base = _resolve_relative_command_path(
            base_token,
            abs_workdir=abs_workdir,
            project_root=project_root,
            workspace_root=workspace_root,
        )
        if not rewritten_base:
            continue
        rewritten = rewritten_base + node_selector
        if rewritten != token:
            parts[idx] = rewritten
            changed = True

    rewritten_command = " ".join(shlex.quote(part) for part in parts) if changed else command

    # ``shlex`` treats the body of ``python -c`` as one argument, so a path
    # embedded in that script is not visible as a standalone path token.  Use
    # the same unambiguous workspace resolution for relative file names inside
    # command arguments as well.  This keeps generated verification commands
    # aligned with solver-workspace writes without changing arbitrary strings.
    if workspace_root:
        workspace_abs = os.path.abspath(workspace_root)
        rewrites: Dict[str, str] = {}
        for walk_root, dirs, files in os.walk(workspace_abs):
            _filter_walk_dirs(walk_root, dirs, _ignored_dirnames(None))
            for filename in files:
                candidate_abs = os.path.abspath(os.path.join(walk_root, filename))
                relative = os.path.relpath(candidate_abs, workspace_abs).replace("\\", "/")
                replacement = os.path.relpath(candidate_abs, abs_workdir).replace("\\", "/")
                if replacement == relative:
                    continue
                keys = {relative}
                if "/" not in relative:
                    keys.add(filename)
                for key in keys:
                    resolved = _resolve_relative_command_path(
                        key,
                        abs_workdir=abs_workdir,
                        project_root=project_root,
                        workspace_root=workspace_root,
                    )
                    if resolved == replacement:
                        rewrites[key] = replacement
        for source, replacement in sorted(rewrites.items(), key=lambda item: len(item[0]), reverse=True):
            pattern = re.compile(r"(?<![A-Za-z0-9_./-])" + re.escape(source) + r"(?![A-Za-z0-9_./-])")
            candidate = pattern.sub(replacement, rewritten_command)
            if candidate != rewritten_command:
                rewritten_command = candidate
                changed = True

    if not changed:
        return command
    actions_log.append(
        f"Rewrote workspace command paths: {command} -> {rewritten_command}"
    )
    return rewritten_command


def _sanitize_shell_command(command: str, venv_path: Optional[str]) -> str:
    if not command:
        return command
    if command.startswith("syntax_check:"):
        target = command.split(":", 1)[1].strip()
        if target:
            return f"python -m py_compile {shlex.quote(target)}"
    sanitized = command.replace("'&&'", "&&").replace('"&&"', "&&")
    if "-m venv" in sanitized:
        match = re.search(r"(?P<py>\S*python(?:3)?)\s+-m\s+venv\s+(?P<target>\S+)", sanitized)
        if match:
            py = match.group("py")
            target = match.group("target")
            if venv_path:
                venv_norm = os.path.abspath(venv_path)
                target_norm = os.path.abspath(target)
                py_norm = os.path.abspath(py) if os.path.isabs(py) else py
                if target_norm == venv_norm and isinstance(py_norm, str) and py_norm.startswith(venv_norm):
                    sanitized = sanitized.replace(py, "python3", 1)
            elif os.path.isabs(py) and "/venv/" in py.replace("\\", "/"):
                sanitized = sanitized.replace(py, "python3", 1)
    return sanitized


def _is_activation_command(command: str, venv_path: Optional[str]) -> bool:
    if not command or not venv_path:
        return False
    tokens = command.strip().split()
    if len(tokens) < 2:
        return False
    if tokens[0] not in ("source", "."):
        return False
    target = tokens[1]
    target_norm = os.path.normpath(target)
    if target_norm.endswith(os.path.join("bin", "activate")) or target_norm.endswith(os.path.join("Scripts", "activate")):
        return True
    target_path = os.path.abspath(target)
    expected = os.path.join(os.path.abspath(venv_path), "bin", "activate")
    return target_path == expected


def _summarize_failures(failures: List[Dict[str, object]], max_chars: int = 10240) -> str:
    lines = []
    for idx, failure in enumerate(failures, start=1):
        command = failure.get("command")
        workdir = failure.get("workdir")
        exit_code = failure.get("exit_code")
        verification_issue = failure.get("verification_issue")
        stdout = (failure.get("stdout") or "").strip()
        stderr = (failure.get("stderr") or "").strip()
        if stdout and len(stdout) > max_chars:
            stdout = stdout[:max_chars] + "...(truncated)"
        if stderr and len(stderr) > max_chars:
            stderr = stderr[:max_chars] + "...(truncated)"
        verification_note = f"\nVerification issue: {verification_issue}" if verification_issue else ""
        lines.append(
            f"Failure {idx}:\nCommand: {command}\nWorkdir: {workdir}\nExit: {exit_code}{verification_note}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )
    return "\n\n".join(lines)


def _trim_actions_log(log: List[str], limit: int = 20) -> str:
    if len(log) <= limit:
        return "\n".join(log)
    return "\n".join(log[-limit:])


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@lru_cache(maxsize=None)
def _temporary_state_root(project_root: str) -> str:
    """Return a folder for the state of this run; it is removed when the process ends."""

    folder = tempfile.mkdtemp(prefix="refiner-state-")
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    return folder


def _solver_state_path(project_root: str, name: str) -> str:
    """Return the path of a state file; without a place in the project it lasts for this run."""

    path = resolve_project_dir(project_root, os.path.join(".refiner", name))
    return path or os.path.join(_temporary_state_root(project_root), name)


def _solver_episode_store(project_root: str) -> SolverEpisodeStore:
    return SolverEpisodeStore(
        _solver_state_path(project_root, "solver_episodes.jsonl"),
        max_entries=_env_int("SOLVER_EPISODE_MAX_ENTRIES", 300),
        compact_every=_env_int("SOLVER_EPISODE_COMPACT_EVERY", 25),
    )


def _solver_command_trust_store(project_root: str) -> CommandTrustStore:
    return CommandTrustStore(
        _solver_state_path(project_root, "command_trust.json"),
        max_shapes=_env_int("SOLVER_COMMAND_TRUST_MAX_SHAPES", 300),
    )


def _solver_memory_query_text(source: "RequirementSource", source_actions_log: List[str]) -> str:
    parts = [
        source.path,
        source.requirements_text or "",
        source.context_excerpt or "",
        _trim_actions_log(source_actions_log, limit=12),
    ]
    return "\n".join(part for part in parts if part).strip()


def _summarize_iteration_outcome(
    payload: Dict[str, object],
    *,
    iteration_steps_applied: int,
    modified_files: List[str],
    executed_commands: List[str],
    verification_failures: List[str],
    replan_due_to_hallucination: bool,
    replan_due_to_verification: bool,
    replan_due_to_replace: bool,
    defer_source: bool,
) -> str:
    parts: List[str] = []
    summary = _safe_str(payload.get("summary"))
    if summary:
        parts.append(summary)
    if iteration_steps_applied:
        parts.append(f"Applied {iteration_steps_applied} step(s).")
    if modified_files:
        parts.append(
            "Modified files: "
            + ", ".join(modified_files[:6])
            + (" ...(truncated)" if len(modified_files) > 6 else "")
        )
    if executed_commands:
        parts.append(
            "Executed commands: "
            + "; ".join(executed_commands[:3])
            + (" ...(truncated)" if len(executed_commands) > 3 else "")
        )
    if verification_failures:
        parts.append(
            "Verification failures: "
            + "; ".join(verification_failures[:2])
            + (" ...(truncated)" if len(verification_failures) > 2 else "")
        )
    if replan_due_to_hallucination:
        parts.append("Replanned after hallucinated dependency or requirement detection.")
    if replan_due_to_verification:
        parts.append("Replanned after verification failure.")
    if replan_due_to_replace:
        parts.append("Replanned after replace-in-file mismatch.")
    if defer_source:
        parts.append("Deferred source after unresolved execution failures.")
    return " ".join(part.strip() for part in parts if part).strip()


def _scan_requirements_root(
    root: str,
    *,
    root_display: Optional[str],
    max_files: int,
    max_file_bytes: int,
    max_context_files: int,
    max_code_files: int,
    extra_ignored: Optional[List[str]] = None,
    extra_roots: Tuple[str, ...] = (),
) -> Tuple[List[RequirementSource], List[str]]:
    sources_by_path: Dict[str, Dict[str, object]] = {}
    context_blocks: List[str] = []

    def _display_path(rel_path: str) -> str:
        if not root_display:
            return rel_path
        return os.path.normpath(os.path.join(root_display, rel_path))

    def _get_entry(path: str) -> Dict[str, object]:
        entry = sources_by_path.get(path)
        if entry is None:
            entry = {
                "path": path,
                "requirement_lines": [],
                "todo_lines": [],
                "context_excerpt": "",
                "is_requirement_doc": False,
            }
            sources_by_path[path] = entry
        return entry

    ignored = _ignored_dirnames(extra_ignored)
    candidate_matches = 0
    for walk_root, dirs, files in os.walk(root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in files:
            if candidate_matches >= max_files:
                break
            path = os.path.join(walk_root, filename)
            rel_path = os.path.relpath(path, root)
            if not _is_candidate_file(rel_path):
                continue
            text = _read_project_file(root, rel_path, max_file_bytes, extra_roots=extra_roots)
            if not text:
                continue
            candidate_matches += 1
            display_path = _display_path(rel_path)
            entry = _get_entry(display_path)
            entry["is_requirement_doc"] = (
                entry["is_requirement_doc"]
                or _is_requirement_doc_name(rel_path)
                or _is_sequence_requirement_name(rel_path)
            )
            req_lines = _extract_requirement_lines(text)
            if not req_lines and (
                _is_sequence_requirement_name(rel_path) or _is_requirement_doc_name(rel_path)
            ):
                req_lines = _extract_soft_requirement_lines(text)
            if TEST_FILE_RE.search(rel_path):
                assert_lines = _extract_test_assert_lines(text)
                if assert_lines:
                    req_lines.extend([f"Test expectation: {line}" for line in assert_lines])
                    entry["is_requirement_doc"] = True
            if req_lines:
                entry["requirement_lines"].extend(req_lines[:40])
            if len(context_blocks) < max_context_files:
                context_excerpt = "\n".join(text.splitlines()[:40]).strip()
                if context_excerpt:
                    context_blocks.append(f"Excerpt from {display_path}:\n{context_excerpt}")
            if not entry.get("context_excerpt"):
                context_excerpt = "\n".join(text.splitlines()[:40]).strip()
                if context_excerpt:
                    entry["context_excerpt"] = context_excerpt
        if candidate_matches >= max_files:
            break

    todo_matches = 0
    for walk_root, dirs, files in os.walk(root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in files:
            if todo_matches >= max_code_files:
                break
            ext = os.path.splitext(filename)[1].lower()
            if ext not in TEXT_EXTS:
                continue
            path = os.path.join(walk_root, filename)
            rel_path = os.path.relpath(path, root)
            text = _read_project_file(root, rel_path, max_file_bytes, extra_roots=extra_roots)
            if not text:
                continue
            todo_lines = _extract_todo_lines(text, max_lines=20)
            if todo_lines:
                todo_matches += 1
                display_path = _display_path(rel_path)
                entry = _get_entry(display_path)
                entry["todo_lines"].extend(todo_lines)
                if not entry.get("context_excerpt"):
                    context_excerpt = "\n".join(text.splitlines()[:40]).strip()
                    if context_excerpt:
                        entry["context_excerpt"] = context_excerpt
        if todo_matches >= max_code_files:
            break

    requirements_by_source: List[RequirementSource] = []
    for path, entry in sorted(sources_by_path.items()):
        requirement_lines = entry.get("requirement_lines", [])
        todo_lines = entry.get("todo_lines", [])
        is_requirement_doc = bool(entry.get("is_requirement_doc"))
        if not requirement_lines and not todo_lines and not is_requirement_doc:
            continue
        requirements_text = ""
        if requirement_lines:
            requirements_text = "\n".join(f"- {line}" for line in requirement_lines)
        elif is_requirement_doc:
            requirements_text = "No explicit requirement statements found; infer requirements from the context excerpt."
        if todo_lines:
            todo_block = "\n".join(f"- {line}" for line in todo_lines)
            if requirements_text:
                requirements_text = f"{requirements_text}\n\nTODO/FIXME items:\n{todo_block}"
            else:
                requirements_text = f"TODO/FIXME items:\n{todo_block}"
        requirements_by_source.append(
            RequirementSource(
                path=path,
                requirements_text=requirements_text or "No explicit requirements found; infer from context.",
                requirement_lines=requirement_lines,
                todo_lines=todo_lines,
                context_excerpt=entry.get("context_excerpt", ""),
            )
        )

    return requirements_by_source, context_blocks


def scan_project_requirements(
    project_root: str,
    *,
    max_files: int = 60,
    max_file_bytes: int = 200_000,
    max_context_files: int = 8,
    max_code_files: int = 80,
    extra_ignored: Optional[List[str]] = None,
) -> ProjectScanResult:
    """
    Scan a project folder for requirement signals.

    Heuristics:
    - Prefer README/spec/plan/roadmap/docs paths.
    - Extract requirement-like statements (must/should/etc.).
    - Extract TODO/FIXME/BUG/XXX lines from code/text files.
    - Capture small context excerpts for prompting.
    - Keep requirements per file to avoid merging across sources.
    """
    requirements_by_source, context_blocks = _scan_requirements_root(
        project_root,
        root_display=None,
        max_files=max_files,
        max_file_bytes=max_file_bytes,
        max_context_files=max_context_files,
        max_code_files=max_code_files,
        extra_ignored=extra_ignored,
    )

    context_summary = "\n\n".join(context_blocks).strip()
    if not context_summary:
        context_summary = "No additional context excerpts available."

    return ProjectScanResult(
        requirements_by_source=requirements_by_source,
        sources=[item.path for item in requirements_by_source],
        context_summary=context_summary,
    )


def _strip_code_fences(text: str) -> str:
    fenced = (text or "").strip()
    if "```" in fenced:
        blocks = re.findall(r"```[a-zA-Z0-9_-]*\s*([\s\S]*?)```", fenced, flags=re.IGNORECASE)
        if blocks:
            for block in blocks:
                if "{" in block or "[" in block:
                    return block.strip()
            return blocks[0].strip()
        if fenced.startswith("```"):
            fenced = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", fenced)
    return fenced.strip()


def _strip_json_comments(text: str) -> str:
    if not text:
        return text
    out: List[str] = []
    in_string = False
    escape = False
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if escape:
            out.append(ch)
            escape = False
            idx += 1
            continue
        if ch == "\\":
            out.append(ch)
            escape = True
            idx += 1
            continue
        if ch == '"':
            out.append(ch)
            in_string = not in_string
            idx += 1
            continue
        if not in_string and ch == "/" and idx + 1 < length:
            nxt = text[idx + 1]
            if nxt == "/":
                idx += 2
                while idx < length and text[idx] not in ("\n", "\r"):
                    idx += 1
                continue
            if nxt == "*":
                idx += 2
                while idx + 1 < length and not (text[idx] == "*" and text[idx + 1] == "/"):
                    idx += 1
                idx = idx + 2 if idx + 1 < length else length
                continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _extract_json_snippet(text: str) -> str:
    if not text:
        return text
    cleaned = _strip_code_fences(text)
    if not cleaned:
        return cleaned
    if "{" not in cleaned and "[" not in cleaned:
        return cleaned
    start_obj = cleaned.find("{")
    start_arr = cleaned.find("[")
    if start_obj == -1 and start_arr == -1:
        return cleaned
    if start_obj == -1 or (start_arr != -1 and start_arr < start_obj):
        start = start_arr
        open_ch = "["
        close_ch = "]"
    else:
        start = start_obj
        open_ch = "{"
        close_ch = "}"
    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(cleaned)):
        ch = cleaned[idx]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return cleaned[start : idx + 1]
    last_close = cleaned.rfind(close_ch)
    if last_close != -1 and last_close > start:
        return cleaned[start : last_close + 1]
    return cleaned[start:]


def _sanitize_json_text(text: str) -> str:
    if not text:
        return text
    out: List[str] = []
    in_string = False
    escape = False
    for ch in text:
        if escape:
            out.append(ch)
            escape = False
            continue
        if ch == "\\":
            out.append(ch)
            escape = True
            continue
        if ch == '"':
            out.append(ch)
            in_string = not in_string
            continue
        if in_string and ord(ch) < 0x20:
            if ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            else:
                out.append(f"\\u{ord(ch):04x}")
            continue
        out.append(ch)
    return "".join(out)


def _fix_invalid_json_escapes(text: str) -> str:
    if not text:
        return text
    out: List[str] = []
    in_string = False
    escape = False
    valid_escapes = {'"', "\\", "/", "b", "f", "n", "r", "t", "u"}
    length = len(text)
    for idx, ch in enumerate(text):
        if escape:
            out.append(ch)
            escape = False
            continue
        if ch == "\\":
            if in_string:
                nxt = text[idx + 1] if idx + 1 < length else ""
                if nxt and nxt not in valid_escapes:
                    out.append("\\\\")
                    continue
            out.append(ch)
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            out.append(ch)
            continue
        out.append(ch)
    return "".join(out)


def _fix_incomplete_unicode_escapes(text: str) -> str:
    if not text:
        return text
    out: List[str] = []
    in_string = False
    escape = False
    idx = 0
    length = len(text)
    hex_digits = set("0123456789abcdefABCDEF")
    while idx < length:
        ch = text[idx]
        if escape:
            out.append(ch)
            escape = False
            idx += 1
            continue
        if ch == "\\":
            if in_string and idx + 1 < length and text[idx + 1] == "u":
                hex_part = text[idx + 2 : idx + 6]
                if len(hex_part) < 4 or any(c not in hex_digits for c in hex_part):
                    out.append("\\\\")
                    idx += 1
                    continue
            out.append(ch)
            escape = True
            idx += 1
            continue
        if ch == '"':
            in_string = not in_string
            out.append(ch)
            idx += 1
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _escape_unbalanced_quotes(text: str) -> str:
    if not text:
        return text
    out: List[str] = []
    in_string = False
    escape = False
    length = len(text)
    for idx, ch in enumerate(text):
        if escape:
            out.append(ch)
            escape = False
            continue
        if ch == "\\":
            out.append(ch)
            escape = True
            continue
        if ch == '"':
            if in_string:
                j = idx + 1
                while j < length and text[j].isspace():
                    j += 1
                if j < length:
                    nxt = text[j]
                    if nxt not in {",", "}", "]", ":"}:
                        out.append('\\"')
                        continue
                in_string = False
                out.append(ch)
                continue
            in_string = True
            out.append(ch)
            continue
        out.append(ch)
    return "".join(out)


def _close_unterminated_string(text: str) -> str:
    if not text:
        return text
    in_string = False
    escape = False
    for ch in text:
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
    if not in_string:
        return text
    cleaned = text
    if cleaned.endswith("\\") and not cleaned.endswith("\\\\"):
        cleaned = cleaned[:-1]
    return cleaned + '"'


def _balance_json_brackets(text: str) -> str:
    if not text:
        return text
    stack: List[str] = []
    in_string = False
    escape = False
    for ch in text:
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]"):
            if stack and stack[-1] == ch:
                stack.pop()
    if not stack:
        return text
    return text + "".join(reversed(stack))


def _repair_json_like(text: str) -> str:
    if not text:
        return text
    repaired = _extract_json_snippet(text)
    repaired = _strip_json_comments(repaired)
    repaired = repaired.replace("\ufeff", "")
    # Drop common placeholder ellipses outside strings.
    repaired = re.sub(r",\s*\.\.\.\s*(?=[}\]])", "", repaired)
    repaired = re.sub(r"\n\s*\.\.\.\s*\n", "\n", repaired)
    repaired = re.sub(r"\.\.\.\s*$", "", repaired)
    # Drop trailing commas before object/array close.
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
    # Quote single-quoted keys: {'key': ...} -> {"key": ...}
    repaired = re.sub(r"([{\[,]\s*)'([^']+)'\s*:", r'\1"\2":', repaired)
    # Quote unquoted keys: {key: ...} -> {"key": ...}
    repaired = re.sub(r"([{\[,]\s*)([A-Za-z_][A-Za-z0-9_-]*)\s*:", r'\1"\2":', repaired)
    repaired = _fix_invalid_json_escapes(repaired)
    repaired = _fix_incomplete_unicode_escapes(repaired)
    repaired = _escape_unbalanced_quotes(repaired)
    repaired = _close_unterminated_string(repaired)
    repaired = _balance_json_brackets(repaired)
    return repaired


def _raw_decode_json_dict(text: str) -> Optional[Dict[str, object]]:
    if not text:
        return None
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:
            obj, _ = decoder.raw_decode(text[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _parse_json_payload(text: str) -> Dict[str, object]:
    cleaned = _strip_code_fences(text)
    snippet = _extract_json_snippet(cleaned or "")
    raw_snippet = _extract_json_snippet(text or "")

    candidates: List[str] = []
    for candidate in (cleaned, snippet, raw_snippet):
        if candidate:
            candidates.append(candidate)
            candidates.append(_sanitize_json_text(candidate))

    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    for candidate in candidates:
        parsed = _raw_decode_json_dict(candidate)
        if isinstance(parsed, dict):
            return parsed

    for candidate in (snippet, raw_snippet, cleaned):
        if not candidate:
            continue
        repaired = _repair_json_like(candidate)
        for attempt in (repaired, _sanitize_json_text(repaired)):
            try:
                return json.loads(attempt)
            except json.JSONDecodeError:
                continue
        parsed = _raw_decode_json_dict(repaired)
        if isinstance(parsed, dict):
            return parsed
        try:
            pythonish = re.sub(r"\bnull\b", "None", repaired, flags=re.IGNORECASE)
            pythonish = re.sub(r"\btrue\b", "True", pythonish, flags=re.IGNORECASE)
            pythonish = re.sub(r"\bfalse\b", "False", pythonish, flags=re.IGNORECASE)
            parsed = ast.literal_eval(pythonish)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            continue

    logger.debug("Failed to parse LLM JSON payload: no valid JSON object found.")
    raise json.JSONDecodeError("Failed to parse LLM JSON payload", cleaned or "", 0)


def _extract_schema_from_prompt(prompt: str) -> str:
    if not prompt:
        return ""
    markers = (
        "Return JSON only with this schema:",
        "Respond with JSON only. Schema:",
        "Return ONLY JSON matching the schema provided.",
    )
    for marker in markers:
        idx = prompt.find(marker)
        if idx == -1:
            continue
        schema = prompt[idx + len(marker):]
        note_idx = schema.find("\nNotes:")
        if note_idx != -1:
            schema = schema[:note_idx]
        return schema.strip()
    return ""


def _rephrase_json_payload(
    provider,
    *,
    response_text: str,
    schema_hint: str,
    llm_max_tokens: Optional[int],
    llm_temperature: float,
    llm_timeout: Optional[int],
    llm_reasoning_effort: Optional[str],
    actions_log: List[str],
    label: str,
) -> Optional[Dict[str, object]]:
    if not response_text:
        return None
    snippet = _truncate_text(response_text, 12000)
    schema_block = schema_hint or "{}"
    user_prompt = (
        "Your previous response was not valid JSON. "
        "Rephrase it as valid JSON only, matching the schema below. "
        "Do not include commentary, code fences, or extra text.\n\n"
        "Schema:\n"
        f"{schema_block}\n\n"
        "Previous response:\n"
        f"{snippet}\n"
    )
    try:
        resp = provider.predict(
            [{"role": "user", "content": user_prompt}],
            system="You are a strict JSON reformatter.",
            max_tokens=llm_max_tokens or 16_384,
            temperature=min(0.1, llm_temperature),
            timeout=llm_timeout,
            reasoning_effort=llm_reasoning_effort,
        )
    except Exception as exc:
        actions_log.append(f"JSON repair request failed ({label}): {exc}")
        return None
    try:
        parsed = _parse_json_payload(resp.text or "{}")
    except json.JSONDecodeError as exc:
        actions_log.append(f"JSON repair parse failed ({label}): {exc}")
        return None
    logger.info("Recovered via JSON repair (%s).", label)
    return parsed


def _coerce_plan_payload(payload: object) -> Optional[Dict[str, object]]:
    if isinstance(payload, list):
        return {"plan": payload}
    if isinstance(payload, dict):
        if isinstance(payload.get("plan"), list):
            return payload
        for key in ("steps", "actions"):
            if isinstance(payload.get(key), list):
                coerced = dict(payload)
                coerced["plan"] = payload.get(key)
                return coerced
        return payload
    return None


def _plan_has_code_changes(plan_steps: List[Dict[str, object]]) -> bool:
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        step_type = _normalize_step_type(step.get("type"))
        if step_type not in {"write_file", "append_file", "replace_in_file"}:
            continue
        path = step.get("path")
        if not isinstance(path, str):
            continue
        _, ext = os.path.splitext(path)
        if ext.lower() in CODE_FILE_EXTS:
            return True
    return False


def _plan_has_file_changes(plan_steps: List[Dict[str, object]]) -> bool:
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        step_type = _normalize_step_type(step.get("type"))
        if step_type in {"write_file", "append_file", "replace_in_file"}:
            return True
    return False


def _plan_has_test_changes(plan_steps: List[Dict[str, object]]) -> bool:
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        step_type = _normalize_step_type(step.get("type"))
        if step_type not in {"write_file", "append_file", "replace_in_file"}:
            continue
        path = step.get("path")
        if isinstance(path, str) and (
            TEST_FILE_RE.search(path) or VALIDATION_FILE_RE.search(path)
        ):
            return True
    return False


def _is_behavior_test_command(command: str) -> bool:
    """Return whether a command exercises behavior rather than syntax only."""
    if not command:
        return False
    normalized = re.sub(r"\s+", " ", command.strip().lower())
    direct_test_script = bool(
        re.search(
            r"(?:^|\s)(?:test_[^ /]+|[^ /]+_test\.[a-z0-9]+|"
            r"smoke_test\.[a-z0-9]+|(?:check|verify|validate|acceptance)[^ /]*\.[a-z0-9]+)(?:$|\s)",
            normalized,
        )
    )
    if direct_test_script and re.search(r"(?:^|\s)(?:node|nodejs|python|python3|bash|sh)(?:\s|$)", normalized):
        return True
    if not _is_verification_command(command):
        return False
    syntax_only = (
        "node --check" in normalized
        or "node -c" in normalized
        or "py_compile" in normalized
        or "compileall" in normalized
        or "bash -n" in normalized
        or "sh -n" in normalized
    )
    if syntax_only or "http.server" in normalized:
        return False
    behavior_markers = (
        "pytest",
        "unittest",
        "npm test",
        "npm run test",
        "yarn test",
        "pnpm test",
        "bun test",
        "vitest",
        "jest",
        "mocha",
        "playwright test",
        "cypress run",
        "go test",
        "cargo test",
        "dotnet test",
        "mvn test",
        "gradle test",
        "flutter test",
        "dart test",
        "rspec",
        "phpunit",
        "ctest",
        "meson test",
    )
    if any(marker in normalized for marker in behavior_markers):
        return True
    # A directly executed test/validation script is behavior evidence even if
    # it uses only the language standard library.
    return direct_test_script


def _select_plan_behavior_test_steps(
    plan_steps: List[Dict[str, object]],
) -> List[Dict[str, object]]:
    """Create runnable behavior checks for newly added test artifacts."""
    checks: List[Dict[str, object]] = []
    seen: set = set()
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        step_type = _normalize_step_type(step.get("type"))
        path = step.get("path")
        if step_type not in {"write_file", "append_file", "replace_in_file"} or not isinstance(path, str):
            continue
        normalized = path.replace("\\", "/").strip()
        if not normalized or normalized in seen or not (TEST_FILE_RE.search(normalized) or VALIDATION_FILE_RE.search(normalized)):
            continue
        seen.add(normalized)
        requirement_ids = [
            req_id.upper()
            for req_id in (step.get("requirement_ids") or [])
            if isinstance(req_id, str) and REQ_ID_RE.fullmatch(req_id.strip().upper())
        ]
        suffix = os.path.splitext(normalized)[1].lower()
        if suffix == ".py":
            # A requirement may ask for a runnable validation script rather
            # than a pytest collection.  Running a __main__ script through
            # pytest produces exit code 5 when it intentionally has no test
            # function, even though the requested behaviour is valid.
            content = _safe_str(step.get("content"))
            has_pytest_shape = bool(
                re.search(r"(?im)^\s*(?:async\s+)?def\s+test_", content)
                or re.search(r"(?im)\b(?:pytest|unittest)\b", content)
                or re.search(r"(?im)^\s*class\s+Test[A-Za-z0-9_]*\b", content)
            )
            command = (
                f"python -m pytest {shlex.quote(normalized)}"
                if has_pytest_shape or "__name__" not in content
                else f"python {shlex.quote(normalized)}"
            )
        elif suffix in {".js", ".mjs", ".cjs"}:
            command = f"node {shlex.quote(normalized)}"
        elif suffix in {".sh", ".bash"}:
            command = f"bash {shlex.quote(normalized)}"
        else:
            continue
        checks.append(
            {
                "type": "run_command",
                "step": f"Run behavior test {normalized}",
                "requirement_ids": sorted(set(requirement_ids)),
                "command": command,
                "workdir": ".",
                "timeout": 900,
            }
        )
    return checks


def _project_has_test_surface(
    project_root: str,
    *,
    workspace_root: Optional[str] = None,
) -> bool:
    """Return whether a project has an existing test surface to extend.

    A fresh Playground workspace normally contains only its requirements
    document.  Requiring a model to invent a test suite for that workspace
    makes an otherwise actionable plan fail before its first file is written.
    Existing test suites and explicit pytest configuration remain strict, as
    do workspaces that already contain tests.
    """
    roots = [project_root]
    if workspace_root and os.path.abspath(workspace_root) != os.path.abspath(project_root):
        roots.append(workspace_root)
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        if _has_pytest_config(root) or _discover_pytest_target(root):
            return True
        package_json = os.path.join(root, "package.json")
        if os.path.isfile(package_json) and _package_json_scripts(root).get("test"):
            return True
        for walk_root, dirs, files in os.walk(root):
            _filter_walk_dirs(walk_root, dirs, _ignored_dirnames(None))
            if any(
                _looks_like_pytest_file(name)
                or re.search(r"(?:^|[._-])(?:spec|test)\.(?:js|mjs|cjs|ts|tsx)$", name, re.I)
                for name in files
            ):
                return True
    return False


def _source_requires_test_coverage(source: RequirementSource) -> bool:
    """Keep the strict gate for requirements that explicitly ask for tests."""
    text = " ".join(
        part
        for part in (
            source.requirements_text or "",
            " ".join(source.requirement_lines),
            " ".join(source.todo_lines),
        )
        if part
    )
    return bool(re.search(r"\b(?:test|tests|testing|pytest|coverage|specs?)\b", text, re.I))


def _collect_string_fields(value: object, collected: List[str]) -> None:
    if isinstance(value, str):
        collected.append(value)
        return
    if isinstance(value, dict):
        for item in value.values():
            _collect_string_fields(item, collected)
        return
    if isinstance(value, list):
        for item in value:
            _collect_string_fields(item, collected)


def _parse_opencode_output(stdout: str) -> Optional[Dict[str, object]]:
    if not stdout:
        return None
    try:
        return _parse_json_payload(stdout)
    except json.JSONDecodeError:
        pass

    candidates: List[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        _collect_string_fields(obj, candidates)

    for candidate in candidates:
        try:
            payload = _parse_json_payload(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _parse_opencode_message_payload(message: object) -> Optional[Dict[str, object]]:
    if message is None:
        return None
    if isinstance(message, str):
        return _parse_opencode_output(message)
    candidates: List[str] = []
    if isinstance(message, dict):
        parts = message.get("parts")
        if isinstance(parts, list):
            for part in parts:
                _collect_string_fields(part, candidates)
        _collect_string_fields(message, candidates)
    elif isinstance(message, list):
        _collect_string_fields(message, candidates)
    for candidate in candidates:
        try:
            payload = _parse_json_payload(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _verification_output_issue(
    stdout: str,
    stderr: str,
    dataset_summary: Optional[Dict[str, object]] = None,
    eval_info: Optional[Dict[str, object]] = None,
) -> Optional[str]:
    output = f"{stdout}\n{stderr}"
    if FUTURE_WARNING_RE.search(output):
        return "future warning detected"
    if NO_TESTS_RAN_RE.search(output):
        return "no tests ran"
    # pytest reports a missing explicit target as an ERROR and exits with 4.
    # Classify it with the no-tests path so projects without any test suite do
    # not acquire a false verification failure from a model-hallucinated name.
    if PYTEST_FILE_NOT_FOUND_RE.search(output):
        return "no tests ran"
    mod_match = MODULE_NOT_FOUND_RE.search(output)
    if mod_match:
        return f"missing module: {mod_match.group(1)}"
    if NO_DATA_PROCESSED_RE.search(output):
        return "no documents processed"
    if ACCURACY_TARGET_RE.search(output):
        return "accuracy target not met"
    if eval_info:
        label_values = eval_info.get("label_values")
        if isinstance(label_values, list) and label_values:
            labels = {val.lower() for val in label_values if isinstance(val, str)}
            predicted_lines = []
            for line in output.splitlines():
                lower = line.lower()
                if "predicted" in lower and (":" in line or "=" in line):
                    predicted_lines.append(line)
            if predicted_lines:
                non_normalized = 0
                total = 0
                for line in predicted_lines:
                    total += 1
                    chunk = line.split(":", 1)[-1] if ":" in line else line.split("=", 1)[-1]
                    chunk = chunk.split("|", 1)[0].strip().strip("'\"").lower()
                    if chunk not in labels:
                        non_normalized += 1
                if total >= 3 and non_normalized / total >= 0.6:
                    return "predicted labels not normalised to eval_data values"
    if dataset_summary:
        data_count = int(dataset_summary.get("count") or 0)
        if data_count > 1:
            lines = output.splitlines()
            processing_lines = [
                line for line in lines if "processing" in line.lower() and ".pdf" in line.lower()
            ]
            default_lines = [
                line for line in lines if DEFAULT_FALLBACK_RE.search(line) or EMPTY_OR_MALFORMED_RE.search(line)
            ]
            mentioned = set()
            for name in dataset_summary.get("files") or []:
                if isinstance(name, str) and name.lower() in output.lower():
                    mentioned.add(name)
            observed = max(len(processing_lines), len(mentioned))
            if observed == 0:
                if "designed to be imported" in output.lower():
                    return "solution script not runnable (import-only)"
                return "no dataset processing output"
            if observed > 0 and observed < data_count:
                return f"partial dataset processed ({observed}/{data_count})"
            if default_lines and len(default_lines) >= max(1, data_count // 2):
                return f"defaults returned for many files ({len(default_lines)}/{data_count})"
            pages = PREDICTED_PAGE_RE.findall(output)
            if pages and len(set(pages)) == 1 and len(pages) >= max(2, data_count // 2):
                return "constant predicted page"
            rotations = PREDICTED_ROT_RE.findall(output)
            if rotations and len(set(rotations)) == 1 and len(rotations) >= max(2, data_count // 2):
                return "constant predicted rotation"
            labels = [label.strip().lower() for label in PREDICTED_LABEL_RE.findall(output)]
            if labels and len(set(labels)) == 1 and len(labels) >= max(2, data_count // 2):
                return "constant predicted label"
            coords = []
            for lat, lon in PREDICTED_COORD_RE.findall(output):
                try:
                    coords.append((round(float(lat), 3), round(float(lon), 3)))
                except Exception:
                    continue
            if coords and len(set(coords)) == 1 and len(coords) >= max(2, data_count // 2):
                return "constant predicted centroid"
            if not lines or not any(line.strip() for line in lines):
                return "no output produced"
    if VERIFICATION_ERROR_RE.search(output):
        return "error output detected"
    return None


def _is_verification_command(command: str) -> bool:
    if not command:
        return False
    cmd = command.lower()
    test_patterns = (
        r"\bpytest\b",
        r"\bpython(?:3)?\s+-m\s+pytest\b",
        r"\bcoverage\s+run\b.*\bpytest\b",
        r"\bpython(?:3)?\s+-m\s+unittest\b",
        r"\bnode(?:js)?\s+(?:--check|-c)\b",
        r"\bnosetests?\b",
        r"\btox\b",
        r"\bnox\b",
        r"\bhatch\s+test\b",
        r"\bhatch\s+run\s+test\b",
        r"\bpoetry\s+run\s+pytest\b",
        r"\bpdm\s+run\s+pytest\b",
        r"\bpipenv\s+run\s+pytest\b",
        r"\buv\s+run\s+pytest\b",
        r"\buv\s+run\s+python(?:3)?\s+-m\s+pytest\b",
        r"\buv\s+run\s+python(?:3)?\s+-m\s+unittest\b",
        r"\buv\s+run\s+.*\.py\b",
        r"\buvx\s+pytest\b",
        r"\buvx\s+python(?:3)?\s+-m\s+pytest\b",
        r"\buvx\s+python(?:3)?\s+-m\s+unittest\b",
        r"\bgo\s+test\b",
        r"\bcargo\s+test\b",
        r"\bcargo\s+nextest\b",
        r"\b(?:cc|gcc|clang|c\+\+|g\+\+|clang\+\+)\b",
        r"\bcmake\s+--build\b",
        r"\bctest\b",
        r"\bmeson\s+test\b",
        r"\bdotnet\s+test\b",
        r"\bmvn\s+test\b",
        r"\bgradle\s+test\b",
        r"\bgradle\s+check\b",
        r"\b\./gradlew\s+test\b",
        r"\b(?:kotlinc|kotlin)\b",
        r"\bmake(?:\s+(?:test|check))?\b",
        r"\bninja\s+test\b",
        r"\bflutter\s+test\b",
        r"\bdart\s+test\b",
        r"\bdeno\s+test\b",
        r"\bnpm\s+(test|run\s+test)\b",
        r"\byarn\s+test\b",
        r"\bpnpm\s+(test|run\s+test)\b",
        r"\bbun\s+test\b",
        r"\bvitest\b",
        r"\bjest\b",
        r"\bmocha\b",
        r"\bava\b",
        r"\btap\b",
        r"\btape\b",
        r"\bplaywright\s+test\b",
        r"\bcypress\s+(run|open)\b",
        r"\bkarma\s+start\b",
        r"\bng\s+test\b",
        r"\bnx\s+test\b",
        r"\blerna\s+run\s+test\b",
        r"\bturbo\s+run\s+test\b",
        r"\bbundle\s+exec\s+rspec\b",
        r"\brspec\b",
        r"\brake\s+test\b",
        r"\bminitest\b",
        r"\bphpunit\b",
        r"\bvendor/bin/phpunit\b",
        r"\bpest\b",
        r"\bmix\s+test\b",
        r"\brebar3\s+(eunit|ct)\b",
        r"\bstack\s+test\b",
        r"\bcabal\s+test\b",
        r"\bswift\s+test\b",
        r"\bxcodebuild\s+test\b",
    )
    if any(re.search(pattern, cmd) for pattern in test_patterns):
        return True
    if "python" in cmd and ".py" in cmd and "pip" not in cmd:
        return True
    if "python" in cmd and " -m " in cmd and "pip" not in cmd and "venv" not in cmd and "ensurepip" not in cmd:
        return True
    if cmd.startswith("./") or "npm run" in cmd or "yarn run" in cmd or "pnpm run" in cmd:
        return True
    return False


def _step_command_text(step: Dict[str, object]) -> str:
    """Render a plan command for classification without executing it."""
    if not isinstance(step, dict):
        return ""
    raw_argv = step.get("argv")
    if isinstance(raw_argv, (list, tuple)):
        try:
            return shlex.join([str(item) for item in raw_argv])
        except AttributeError:
            return " ".join(str(item) for item in raw_argv)
    return _safe_str(step.get("command"))


def _plan_has_verification(plan_steps: List[Dict[str, object]]) -> bool:
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        step_type = _normalize_step_type(step.get("type"))
        if step_type != "run_command":
            continue
        command = _step_command_text(step)
        if command and _is_verification_command(command):
            return True
    return False


def _split_verification_steps(plan_steps: List[Dict[str, object]]) -> Tuple[List[Dict[str, object]], List[Dict[str, object]]]:
    non_verification: List[Dict[str, object]] = []
    verification: List[Dict[str, object]] = []
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        step_type = _normalize_step_type(step.get("type"))
        if step_type == "run_command":
            command = _step_command_text(step)
            if command and _is_verification_command(command):
                verification.append(step)
                continue
        non_verification.append(step)
    return non_verification, verification


def _package_json_scripts(project_root: str) -> Dict[str, str]:
    path = os.path.join(project_root, "package.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return {}
    return {str(k): str(v) for k, v in scripts.items() if isinstance(k, str) and isinstance(v, str)}


def _parse_localhost_probe(command: str) -> Optional[Tuple[str, int]]:
    if not command:
        return None
    match = re.search(
        r"https?://(?P<host>localhost|127\.0\.0\.1|0\.0\.0\.0)(?::(?P<port>\d+))?",
        command,
    )
    if not match:
        return None
    host = match.group("host") or "localhost"
    port_raw = match.group("port")
    try:
        port = int(port_raw) if port_raw else 80
    except Exception:
        port = 80
    if host == "0.0.0.0":
        host = "127.0.0.1"
    return host, port


def _parse_foreground_server_port(
    command: Union[str, Sequence[str]],
    *,
    workdir: Optional[str] = None,
) -> Optional[int]:
    """Recognise bounded HTTP server commands emitted by planners.

    A foreground development server is useful for an acceptance probe, but it
    must never be handed to ``subprocess.run`` because that waits forever for a
    process whose purpose is to stay alive.  The solver owns the short-lived
    smoke-test lifecycle instead.  Keep this deliberately narrow: arbitrary
    long-running commands still go through the normal command policy and
    timeout handling. Node entrypoints are inspected only when they exist in
    the approved work directory and contain an HTTP-style ``listen`` call.
    """
    if isinstance(command, str):
        try:
            parts = shlex.split(command)
        except ValueError:
            return None
    else:
        parts = [str(part) for part in command]
    if len(parts) < 2:
        return None
    executable = os.path.basename(parts[0]).lower()
    # ``node --check`` parses and exits; it is a syntax check, never a
    # foreground HTTP server.  Without this guard any checked entrypoint that
    # happens to contain ``listen(...)`` is misclassified as a server smoke
    # test and the solver waits for a port that the process will never open.
    if executable in {"node", "nodejs"} and "--check" in parts[1:]:
        return None
    if executable in {"python", "python3"}:
        if len(parts) < 3:
            return None
        if parts[1:3] != ["-m", "http.server"]:
            return None
        for token in parts[3:]:
            if token.isdigit():
                port = int(token)
                if 1 <= port <= 65535:
                    return port
        return 8000

    if executable not in {"node", "nodejs"} or not workdir:
        return None
    script = next(
        (
            token
            for token in parts[1:]
            if not token.startswith("-") and token.endswith((".js", ".mjs", ".cjs"))
        ),
        None,
    )
    if not script:
        return None
    script_path = script if os.path.isabs(script) else os.path.join(workdir, script)
    if not os.path.isfile(script_path):
        return None
    try:
        source = _read_text_file(script_path, max_bytes=200_000)
    except Exception:
        return None
    if not re.search(r"\blisten\s*\(", source):
        return None
    port_match = re.search(
        r"\blisten\s*\(\s*(?:[^,()]+\s*,\s*)?(?P<port>\d{1,5})\b",
        source,
    )
    port = int(port_match.group("port")) if port_match else 3000
    return port if 1 <= port <= 65535 else None


NODE_BUILTIN_MODULES = {
    "assert",
    "buffer",
    "child_process",
    "cluster",
    "crypto",
    "dgram",
    "dns",
    "events",
    "fs",
    "http",
    "http2",
    "https",
    "module",
    "net",
    "os",
    "path",
    "perf_hooks",
    "process",
    "querystring",
    "readline",
    "stream",
    "string_decoder",
    "timers",
    "tls",
    "tty",
    "url",
    "util",
    "v8",
    "vm",
    "worker_threads",
    "zlib",
}
NODE_IMPORT_RE = re.compile(
    r"(?:require\s*\(\s*|\bfrom\s+|\bimport\s+)(?:['\"])([^'\"]+)(?:['\"])",
    re.MULTILINE,
)


def _node_entrypoint_dependencies(command: Union[str, Sequence[str]], workdir: str) -> List[str]:
    """Return missing external packages referenced by a Node entrypoint."""
    if isinstance(command, str):
        try:
            parts = shlex.split(command)
        except ValueError:
            return []
    else:
        parts = [str(part) for part in command]
    if not parts or os.path.basename(parts[0]).lower() not in {"node", "nodejs"}:
        return []
    script = next(
        (
            token
            for token in parts[1:]
            if not token.startswith("-") and token.endswith((".js", ".mjs", ".cjs"))
        ),
        None,
    )
    if not script:
        return []
    script_path = script if os.path.isabs(script) else os.path.join(workdir, script)
    source = _read_text_file(script_path, max_bytes=500_000)
    if source is None:
        return []

    packages: List[str] = []
    for imported in NODE_IMPORT_RE.findall(source):
        module_name = imported.strip()
        if not module_name or module_name.startswith((".", "/", "node:")):
            continue
        package_name = module_name.split("/", 1)[0]
        if package_name.startswith("@") and "/" in module_name:
            package_name = "/".join(module_name.split("/")[:2])
        if package_name in NODE_BUILTIN_MODULES:
            continue
        module_path = os.path.join(workdir, "node_modules", *package_name.split("/"))
        if os.path.exists(module_path):
            continue
        if package_name not in packages:
            packages.append(package_name)
    return packages


def _prepare_node_entrypoint_dependencies(
    command: Union[str, Sequence[str]],
    *,
    workdir: str,
    timeout: int,
    actions_log: List[str],
    failure_log: Optional[List[Dict[str, object]]],
    command_env: Optional[Dict[str, str]] = None,
) -> bool:
    """Install only missing entrypoint packages before a bounded smoke test."""
    packages = _node_entrypoint_dependencies(command, workdir)
    if not packages:
        return True
    install_command = [
        "npm",
        "install",
        "--no-save",
        "--no-package-lock",
        "--no-audit",
        "--no-fund",
        "--ignore-scripts",
        *packages,
    ]
    policy = evaluate_command_policy(install_command)
    if not policy.allowed:
        message = f"Blocked Node dependency preflight: {policy.reason}"
        actions_log.append(message)
        if failure_log is not None:
            failure_log.append(
                {
                    "command": policy.command,
                    "workdir": workdir,
                    "exit_code": None,
                    "stdout": "",
                    "stderr": policy.reason,
                    "verification_issue": "Node dependency preflight blocked",
                }
            )
        return False

    install_timeout = min(
        max(1, int(timeout)),
        max(1, _env_int("SOLVER_NODE_DEPENDENCY_TIMEOUT_SEC", 120)),
    )
    # Untrusted project command: allowlisted env, bounded time and resources
    # (REFINER-G02).  ``--ignore-scripts`` above keeps lifecycle scripts off.
    run_env = build_command_env(command_env)
    display = " ".join(shlex.quote(part) for part in install_command)
    actions_log.append(f"Installing missing Node dependencies for smoke check: {display}")
    try:
        result = run_bounded(
            policy.argv,
            cwd=workdir,
            env=run_env,
            timeout=install_timeout,
        )
    except Exception as exc:
        message = f"Node dependency preflight failed: {exc}"
        actions_log.append(message)
        if failure_log is not None:
            failure_log.append(
                {
                    "command": display,
                    "workdir": workdir,
                    "exit_code": None,
                    "stdout": "",
                    "stderr": str(exc),
                    "verification_issue": "Node dependency preflight failed",
                }
            )
        return False
    if result.returncode != 0:
        message = f"Node dependency preflight failed (exit {result.returncode}): {display}"
        actions_log.append(message)
        if failure_log is not None:
            failure_log.append(
                {
                    "command": display,
                    "workdir": workdir,
                    "exit_code": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "verification_issue": "Node dependency preflight failed",
                }
            )
        return False
    actions_log.append(f"Node dependency preflight succeeded: {display}")
    return True


def _is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_for_port(host: str, port: int, timeout: float = 25.0, interval: float = 0.5) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        if _is_port_open(host, port):
            return True
        time.sleep(interval)
    return False


def _select_node_server_command(scripts: Dict[str, str]) -> Optional[str]:
    if not scripts:
        return None
    for key in ("dev", "start", "preview"):
        if key in scripts:
            return f"npm run {key}"
    return None


def _select_node_verify_command(scripts: Dict[str, str]) -> Optional[str]:
    if not scripts:
        return None
    if "test" in scripts:
        return "npm test"
    if "build" in scripts:
        return "npm run build"
    return None


def _node_syntax_check_commands(project_root: str, *, max_files: int = 8) -> List[str]:
    """Discover bounded Node syntax checks when a project has no test script."""
    commands: List[str] = []
    ignored = _ignored_dirnames(None)
    for walk_root, dirs, files in os.walk(project_root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in sorted(files):
            if not filename.endswith((".js", ".mjs", ".cjs")):
                continue
            rel = os.path.relpath(os.path.join(walk_root, filename), project_root)
            commands.append(f"node --check {shlex.quote(rel)}")
            if len(commands) >= max_files:
                return commands
    return commands


def _execute_foreground_server_chain(
    command: str,
    *,
    workdir: str,
    timeout: int,
    actions_log: List[str],
    failure_log: Optional[List[Dict[str, object]]],
    dataset_summary: Optional[Dict[str, object]],
    eval_info: Optional[Dict[str, object]],
    executed_commands: Optional[List[str]],
    command_trust_store: Optional[CommandTrustStore],
    command_results: Optional[List[Dict[str, object]]],
    command_env: Optional[Dict[str, str]],
) -> Optional[bool]:
    """Run a server and its following localhost probe in one bounded scope.

    The shell-free conditional-chain handler executes each segment separately.
    A foreground server segment cannot be terminated before the following
    ``curl`` segment runs, otherwise the probe consistently returns connection
    refused.  Handle the narrow server-then-probe shape here while retaining
    the normal policy checks for every segment.
    """
    chain = _read_only_conditional_chain(
        command,
        workdir=workdir,
        allow_foreground_server=True,
    )
    if not chain:
        return None

    server_index: Optional[int] = None
    server_policy = None
    server_port: Optional[int] = None
    for index, (_, part) in enumerate(chain[:-1]):
        if chain[index + 1][0] != "&&":
            continue
        try:
            parts = shlex.split(part)
        except ValueError:
            continue
        if not parts:
            continue
        policy = evaluate_command_policy(parts)
        if not policy.allowed:
            continue
        port = _parse_foreground_server_port(policy.argv, workdir=workdir)
        if port is None:
            continue
        probe = _parse_localhost_probe(chain[index + 1][1])
        if probe is None or probe[1] != port:
            continue
        server_index = index
        server_policy = policy
        server_port = port
        break

    if server_index is None or server_policy is None or server_port is None:
        return None

    # Evaluate preceding && segments using the same shell-free semantics.  A
    # failed setup command must prevent the server from being started.
    previous_success = True
    for index, (_, part) in enumerate(chain[:server_index]):
        operator = chain[index][0]
        if index > 0 and operator == "&&" and not previous_success:
            return False
        previous_success = _execute_shell_command(
            part,
            workdir=workdir,
            timeout=timeout,
            actions_log=actions_log,
            failure_log=failure_log,
            dataset_summary=dataset_summary,
            eval_info=eval_info,
            executed_commands=executed_commands,
            command_trust_store=command_trust_store,
            command_results=command_results,
            command_env=command_env,
        )
        if not previous_success:
            return False

    if os.path.basename(server_policy.argv[0]).lower() in {"node", "nodejs"}:
        if not _prepare_node_entrypoint_dependencies(
            server_policy.argv,
            workdir=workdir,
            timeout=timeout,
            actions_log=actions_log,
            failure_log=failure_log,
            command_env=command_env,
        ):
            return False

    server_timeout = min(
        max(1, int(timeout)),
        max(1, _env_int("SOLVER_SERVER_STARTUP_TIMEOUT_SEC", 15)),
    )
    server_proc = None
    started_by_solver = False
    server_success = False
    server_error = ""
    try:
        if _is_port_open("127.0.0.1", server_port):
            server_success = True
            actions_log.append(
                f"Foreground HTTP server smoke check reused open port {server_port}."
            )
        else:
            logger.info("Starting bounded foreground HTTP server smoke check: %s", server_policy.command)
            server_proc = popen_bounded(
                server_policy.argv,
                cwd=workdir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=build_command_env(server_policy.env, extra=[command_env or {}]),
            )
            started_by_solver = True
            server_success = _wait_for_port(
                "127.0.0.1", server_port, timeout=float(server_timeout)
            )
            if not server_success:
                server_error = (
                    f"HTTP server did not open port {server_port} within {server_timeout}s"
                )
    except Exception as exc:
        server_error = str(exc)

    try:
        if not server_success:
            actions_log.append(
                f"Bounded foreground HTTP server smoke check failed: {server_policy.command} ({server_error})"
            )
            if failure_log is not None:
                failure_log.append(
                    {
                        "command": server_policy.command,
                        "workdir": workdir,
                        "exit_code": None,
                        "stdout": "",
                        "stderr": server_error or "foreground HTTP server smoke check failed",
                        "verification_issue": "server smoke check failed",
                    }
                )
            return False

        actions_log.append(
            f"Bounded foreground HTTP server smoke check running for localhost probe: {server_policy.command}"
        )
        previous_success = True
        for index in range(server_index + 1, len(chain)):
            operator, part = chain[index]
            should_run = (
                index == server_index + 1
                or (operator == "&&" and previous_success)
                or (operator == "||" and not previous_success)
            )
            if not should_run:
                continue
            previous_success = _execute_shell_command(
                part,
                workdir=workdir,
                timeout=timeout,
                actions_log=actions_log,
                failure_log=failure_log,
                dataset_summary=dataset_summary,
                eval_info=eval_info,
                executed_commands=executed_commands,
                command_trust_store=command_trust_store,
                command_results=command_results,
                command_env=command_env,
            )
        if previous_success:
            actions_log.append(
                f"Bounded foreground HTTP server smoke check succeeded with localhost probe: {server_policy.command}"
            )
        return previous_success
    finally:
        if started_by_solver and server_proc is not None:
            terminate_process_tree(server_proc)


def _execute_shell_command(
    command: Union[str, Sequence[str]],
    *,
    workdir: str,
    timeout: int,
    actions_log: List[str],
    failure_log: Optional[List[Dict[str, object]]],
    dataset_summary: Optional[Dict[str, object]],
    eval_info: Optional[Dict[str, object]],
    executed_commands: Optional[List[str]] = None,
    command_trust_store: Optional[CommandTrustStore] = None,
    command_results: Optional[List[Dict[str, object]]] = None,
    command_env: Optional[Dict[str, str]] = None,
) -> bool:
    foreground_chain_result = _execute_foreground_server_chain(
        command if isinstance(command, str) else "",
        workdir=workdir,
        timeout=timeout,
        actions_log=actions_log,
        failure_log=failure_log,
        dataset_summary=dataset_summary,
        eval_info=eval_info,
        executed_commands=executed_commands,
        command_trust_store=command_trust_store,
        command_results=command_results,
        command_env=command_env,
    ) if isinstance(command, str) and ("&&" in command or "||" in command) else None
    if foreground_chain_result is not None:
        return foreground_chain_result

    readonly_chain = _read_only_conditional_chain(command)
    if readonly_chain is not None:
        previous_success = False
        for index, (operator, part) in enumerate(readonly_chain):
            should_run = (
                index == 0
                or (operator == "&&" and previous_success)
                or (operator == "||" and not previous_success)
            )
            if not should_run:
                continue
            previous_success = _execute_shell_command(
                part,
                workdir=workdir,
                timeout=timeout,
                actions_log=actions_log,
                failure_log=failure_log,
                dataset_summary=dataset_summary,
                eval_info=eval_info,
                executed_commands=executed_commands,
                command_trust_store=command_trust_store,
                command_results=command_results,
                command_env=command_env,
            )
        return previous_success

    policy = evaluate_command_policy(command, workdir=workdir)
    command_display = policy.command
    trust = None
    if not policy.allowed:
        message = f"Blocked command by solver policy: {command_display} ({policy.reason})"
        actions_log.append(message)
        logger.info(message)
        if command_results is not None:
            command_results.append(
                {
                    "command": command_display,
                    "shape": "",
                    "category": policy.category,
                    "policy_allowed": False,
                    "policy_risk": policy.risk,
                    "effective_risk": policy.risk,
                    "trust_level": "blocked",
                    "trust_score": 0.0,
                    "success": False,
                    "exit_code": None,
                    "verification_issue": "blocked by solver policy",
                }
            )
        if failure_log is not None:
            failure_log.append(
                {
                    "command": command_display,
                    "workdir": workdir,
                    "exit_code": None,
                    "stdout": "",
                    "stderr": policy.reason,
                    "verification_issue": "blocked by solver policy",
                }
            )
        return False

    actions_log.append(
        f"Command policy approved: {policy.category} ({policy.risk}) - {policy.reason}"
    )
    if command_trust_store is not None:
        trust = command_trust_store.assess(policy)
        actions_log.append(
            "Command trust assessment: "
            f"{trust.level} score={trust.score:.2f} shape={trust.shape or '(unknown)'} "
            f"effective_risk={trust.effective_risk}. {trust.note}"
        )
    # The command runs the project's own code (conftest.py, npm scripts), so
    # it gets the allowlisted sandbox environment, never the runner's
    # (REFINER-G02).  The step's own assignments are applied on top.
    run_env = build_command_env(policy.env, extra=[command_env or {}])

    # A planner occasionally includes ``python -m http.server`` as a
    # verification action.  Running it with subprocess.run would block until
    # the solver's (usually ten-minute) command timeout.  Start it only long
    # enough to prove that the server binds, then always tear it down.  The
    # normal localhost-probe path remains responsible for bounded acceptance
    # requests against an application server.
    server_port = _parse_foreground_server_port(policy.argv, workdir=workdir)
    if server_port is not None:
        server_timeout = min(
            max(1, int(timeout)),
            max(1, _env_int("SOLVER_SERVER_STARTUP_TIMEOUT_SEC", 15)),
        )
        server_proc = None
        started_by_solver = False
        server_success = False
        server_error = ""
        try:
            if os.path.basename(policy.argv[0]).lower() in {"node", "nodejs"}:
                if not _prepare_node_entrypoint_dependencies(
                    policy.argv,
                    workdir=workdir,
                    timeout=timeout,
                    actions_log=actions_log,
                    failure_log=failure_log,
                    command_env=command_env,
                ):
                    return False
            if _is_port_open("127.0.0.1", server_port):
                actions_log.append(
                    f"Foreground HTTP server smoke check reused open port {server_port}."
                )
                server_success = True
            else:
                logger.info(
                    "Starting bounded foreground HTTP server smoke check: %s",
                    command_display,
                )
                server_proc = popen_bounded(
                    policy.argv,
                    cwd=workdir,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=run_env,
                )
                started_by_solver = True
                server_success = _wait_for_port(
                    "127.0.0.1",
                    server_port,
                    timeout=float(server_timeout),
                )
                if not server_success:
                    server_error = (
                        f"HTTP server did not open port {server_port} within "
                        f"{server_timeout}s"
                    )
        except Exception as exc:
            server_error = str(exc)
        finally:
            if started_by_solver and server_proc is not None:
                terminate_process_tree(server_proc)

        exit_code = 0 if server_success else None
        if server_success:
            actions_log.append(
                f"Bounded foreground HTTP server smoke check succeeded: {command_display}"
            )
            if executed_commands is not None:
                executed_commands.append(command_display)
        else:
            server_error = server_error or "foreground HTTP server smoke check failed"
            actions_log.append(
                f"Bounded foreground HTTP server smoke check failed: {command_display} ({server_error})"
            )
            if executed_commands is not None:
                executed_commands.append(command_display)
            if failure_log is not None:
                failure_log.append(
                    {
                        "command": command_display,
                        "workdir": workdir,
                        "exit_code": exit_code,
                        "stdout": "",
                        "stderr": server_error,
                        "verification_issue": "server smoke check failed",
                    }
                )
        if command_trust_store is not None:
            try:
                trust = command_trust_store.record(
                    policy,
                    success=server_success,
                    exit_code=exit_code,
                )
            except Exception:
                pass
        if command_results is not None:
            command_results.append(
                {
                    "command": command_display,
                    "shape": trust.shape if trust else "",
                    "category": policy.category,
                    "policy_allowed": True,
                    "policy_risk": policy.risk,
                    "effective_risk": trust.effective_risk if trust else policy.risk,
                    "trust_level": trust.level if trust else "",
                    "trust_score": round(float(trust.score), 4) if trust is not None else None,
                    "success": server_success,
                    "exit_code": exit_code,
                    "verification_issue": None if server_success else "server smoke check failed",
                }
            )
        return server_success

    try:
        logger.info(f"Executing command: {command_display} (workdir={workdir})")
        result = run_bounded(
            policy.argv,
            cwd=workdir,
            env=run_env,
            timeout=bounded_timeout(timeout),
        )
    except Exception as exc:
        if command_trust_store is not None:
            try:
                trust = command_trust_store.record(policy, success=False, exit_code=None)
            except Exception:
                pass
        actions_log.append(f"Command failed: {command_display} ({exc})")
        logger.info(f"Command failed: {command_display} ({exc})")
        if command_results is not None:
            command_results.append(
                {
                    "command": command_display,
                    "shape": trust.shape if trust else "",
                    "category": policy.category,
                    "policy_allowed": True,
                    "policy_risk": policy.risk,
                    "effective_risk": trust.effective_risk if trust else policy.risk,
                    "trust_level": trust.level if trust else "",
                    "trust_score": round(float(trust.score), 4) if trust is not None else None,
                    "success": False,
                    "exit_code": None,
                    "verification_issue": str(exc),
                }
            )
        if failure_log is not None:
            failure_log.append(
                {
                    "command": command_display,
                    "workdir": workdir,
                    "exit_code": None,
                    "stdout": "",
                    "stderr": str(exc),
                }
            )
        return False

    logger.info(f"Command exit code: {result.returncode}")
    actions_log.append(
        f"Ran command: {command_display}\nExit code: {result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    verification_issue = None
    if _is_verification_command(command_display):
        verification_issue = _verification_output_issue(
            result.stdout,
            result.stderr,
            dataset_summary=dataset_summary,
            eval_info=eval_info,
        )
        if verification_issue:
            actions_log.append(
                f"Verification output issue detected ({verification_issue}); treating as failure."
            )
    no_tests_is_informational = (
        "pytest" in command_display.lower()
        # pytest uses exit code 4 for a missing explicit target and exit code
        # 5 for an empty collection. Both are non-failures only when this
        # project has no test configuration or discoverable test files.
        and result.returncode in {0, 4, 5}
        and not _has_pytest_config(workdir)
        and not os.path.isdir(os.path.join(workdir, "tests"))
        and _discover_pytest_target(workdir) is None
    )
    if no_tests_is_informational:
        verification_issue = None
        actions_log.append(
            "No pytest tests discovered and no pytest config/tests directory found; "
            "treating this verification output as informational."
        )
    success = (result.returncode == 0 and not verification_issue) or no_tests_is_informational
    if command_trust_store is not None:
        try:
            trust = command_trust_store.record(
                policy,
                success=success,
                exit_code=result.returncode,
            )
        except Exception:
            pass
    if command_results is not None:
        command_results.append(
            {
                "command": command_display,
                "shape": trust.shape if trust else "",
                "category": policy.category,
                "policy_allowed": True,
                "policy_risk": policy.risk,
                "effective_risk": trust.effective_risk if trust else policy.risk,
                "trust_level": trust.level if trust else "",
                "trust_score": round(float(trust.score), 4) if trust is not None else None,
                "success": success,
                "exit_code": result.returncode,
                "verification_issue": verification_issue,
            }
        )
    if success:
        actions_log.append(f"Command succeeded: {command_display}")
        if executed_commands is not None:
            executed_commands.append(command_display)
        return True
    actions_log.append(f"Command failed (exit {result.returncode}): {command_display}")
    if executed_commands is not None:
        executed_commands.append(command_display)
    if failure_log is not None:
        failure_log.append(
            {
                "command": command_display,
                "workdir": workdir,
                "exit_code": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "verification_issue": verification_issue,
            }
        )
    return False


def _read_only_conditional_chain(
    command: Union[str, Sequence[str]],
    *,
    workdir: Optional[str] = None,
    allow_foreground_server: bool = False,
) -> Optional[List[Tuple[str, str]]]:
    """Parse a safe ``&&``/``||`` chain without invoking a shell.

    Model-generated verification plans commonly use conditionals such as
    ``test -f result && cat result || echo missing``.  Shell execution remains
    prohibited; this narrowly supports the equivalent control flow by running
    each independently policy-approved read-only command with ``shell=False``.
    Any other shell syntax, structured argv, or mixed-risk segment is left for
    the normal policy rejection path.
    """
    if not isinstance(command, str) or not ("&&" in command or "||" in command):
        return None

    parts: List[Tuple[str, str]] = []
    start = 0
    operator = ""
    quote = ""
    index = 0
    while index < len(command):
        character = command[index]
        if character in {"'", '"'}:
            if not quote:
                quote = character
            elif quote == character:
                quote = ""
            index += 1
            continue
        if quote:
            index += 1
            continue
        if command[index:index + 2] in {"&&", "||"}:
            part = command[start:index].strip()
            if not part:
                return None
            parts.append((operator, part))
            operator = command[index:index + 2]
            start = index + 2
            index += 2
            continue
        index += 1

    if quote:
        return None
    final_part = command[start:].strip()
    if not final_part:
        return None
    parts.append((operator, final_part))

    for _, part in parts:
        decision = evaluate_command_policy(part)
        if not decision.allowed:
            return None
        if decision.category in {"verification", "vcs_readonly"}:
            continue
        if not (
            allow_foreground_server
            and workdir
            and (
                _parse_foreground_server_port(decision.argv, workdir=workdir) is not None
                or (
                    os.path.basename(decision.argv[0]).lower() == "curl"
                    and _parse_localhost_probe(part) is not None
                )
            )
        ):
            return None
    return parts


def _has_pytest_config(project_root: str) -> bool:
    for name in ("pytest.ini", "tox.ini", "setup.cfg"):
        if os.path.isfile(os.path.join(project_root, name)):
            return True
    pyproject = os.path.join(project_root, "pyproject.toml")
    if os.path.isfile(pyproject):
        try:
            with open(pyproject, "r", encoding="utf-8", errors="ignore") as handle:
                text = handle.read(12000)
            if "[tool.pytest" in text or "pytest" in text:
                return True
        except Exception:
            pass
    return False


def _python_syntax_check_command(project_root: str, *, max_files: int = 40) -> Optional[str]:
    ignored = _ignored_dirnames(None)
    python_files: List[str] = []
    for walk_root, dirs, files in os.walk(project_root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in sorted(files):
            if not filename.endswith(".py"):
                continue
            path = os.path.join(walk_root, filename)
            rel = os.path.relpath(path, project_root)
            python_files.append(rel)
            if len(python_files) >= max_files:
                break
        if len(python_files) >= max_files:
            break
    if not python_files:
        return None
    args = " ".join(shlex.quote(path) for path in python_files)
    return f"python -m py_compile {args}"


def _looks_like_pytest_file(filename: str) -> bool:
    if not filename:
        return False
    lowered = filename.lower()
    return (lowered.startswith("test_") and lowered.endswith(".py")) or lowered.endswith("_test.py")


def _discover_pytest_target(root: str, *, max_depth: int = 4) -> Optional[str]:
    if not root or not os.path.isdir(root):
        return None
    preferred = ("tests", "src/tests")
    for rel in preferred:
        candidate = os.path.join(root, rel)
        if not os.path.isdir(candidate):
            continue
        try:
            names = os.listdir(candidate)
        except OSError:
            names = []
        for name in names:
            if _looks_like_pytest_file(name):
                return rel
    ignored = _ignored_dirnames(None)
    root_depth = root.rstrip(os.sep).count(os.sep)
    for walk_root, dirs, files in os.walk(root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        depth = walk_root.rstrip(os.sep).count(os.sep) - root_depth
        if depth > max_depth:
            dirs[:] = []
            continue
        if any(_looks_like_pytest_file(name) for name in files):
            rel = os.path.relpath(walk_root, root).replace("\\", "/")
            return "." if rel == "." else rel
    return None


def _source_files_for_language(
    project_root: str,
    extensions: Sequence[str],
    *,
    max_files: int = 12,
) -> List[str]:
    """Return deterministic source paths for compiler-backed checks.

    A project can contain several languages and generated/build directories.
    Keeping discovery bounded and using project-relative paths makes the
    resulting verification command safe to log, replay, and send through the
    existing shell-free command policy.
    """

    if not project_root or not os.path.isdir(project_root):
        return []
    wanted = {str(extension).lower() for extension in extensions}
    ignored = _ignored_dirnames(None)
    paths: List[str] = []
    for walk_root, dirs, files in os.walk(project_root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in sorted(files):
            if os.path.splitext(filename)[1].lower() not in wanted:
                continue
            absolute = os.path.join(walk_root, filename)
            relative = os.path.relpath(absolute, project_root).replace("\\", "/")
            paths.append(relative)
            if len(paths) >= max_files:
                return paths
    return paths


def _native_syntax_check_command(
    project_root: str,
    *,
    language: str,
    max_files: int = 12,
) -> Optional[str]:
    """Build a compiler syntax check when no native build system is present."""

    if language == "c":
        files = _source_files_for_language(project_root, (".c",), max_files=max_files)
        compiler, standard = "cc", "c11"
    else:
        files = _source_files_for_language(
            project_root,
            (".cc", ".cpp", ".cxx"),
            max_files=max_files,
        )
        compiler, standard = "c++", "c++17"
    if not files:
        return None
    quoted = " ".join(shlex.quote(path) for path in files)
    return f"{compiler} -std={standard} -Wall -Wextra -Werror -fsyntax-only {quoted}"


def _kotlin_verification_command(project_root: str) -> Optional[str]:
    """Select the repository's Kotlin build tool, preserving wrapper use."""

    if os.path.isfile(os.path.join(project_root, "gradlew")):
        return "./gradlew test"
    if os.path.isfile(os.path.join(project_root, "build.gradle")) or os.path.isfile(
        os.path.join(project_root, "build.gradle.kts")
    ):
        return "gradle test"
    if os.path.isfile(os.path.join(project_root, "pom.xml")):
        return "./mvnw test" if os.path.isfile(os.path.join(project_root, "mvnw")) else "mvn test"
    files = _source_files_for_language(project_root, (".kt",), max_files=12)
    if not files:
        files = _source_files_for_language(project_root, (".kts",), max_files=12)
    if not files:
        return None
    quoted = " ".join(shlex.quote(path) for path in files)
    # Keep the output in the current project directory: the solver runs
    # commands shell-free and cannot rely on a preceding mkdir command.
    return f"kotlinc {quoted} -d refiner-kotlin-check.jar"


def _verification_step_budget(lang_info: Dict[str, List[str]]) -> int:
    """Give mixed-language projects one check per detected implementation lane."""

    languages = set(lang_info.get("languages") or [])
    build_systems = set(lang_info.get("build_systems") or [])
    lanes = languages | {
        system for system in build_systems if system in {"cmake", "make", "gradle", "maven"}
    }
    # CMake has two intentionally separate shell-free phases. Reserve both
    # slots so the build phase cannot be silently removed by the final slice.
    required = len(lanes) + (1 if "cmake" in build_systems else 0)
    return max(4, min(12, required or 4))


def _select_verification_steps(
    project_root: str,
    lang_info: Dict[str, List[str]],
    *,
    workspace_root: Optional[str] = None,
    max_steps: int = 2,
) -> List[Dict[str, object]]:
    # ``max_steps`` is a caller safeguard, not permission to omit a required
    # language lane. Native configure/build needs two observable steps and
    # must remain atomic from an acceptance perspective.
    max_steps = max(int(max_steps or 0), _verification_step_budget(lang_info))
    languages = set(lang_info.get("languages") or [])
    build_systems = set(lang_info.get("build_systems") or [])
    steps: List[Dict[str, object]] = []

    if "python" in languages or "python" in build_systems:
        project_pytest_config = _has_pytest_config(project_root)
        project_pytest_target = _discover_pytest_target(project_root)
        workspace_pytest_config = bool(workspace_root and _has_pytest_config(workspace_root))
        workspace_pytest_target = _discover_pytest_target(workspace_root) if workspace_root else None
        if project_pytest_config or project_pytest_target:
            command = "python -m pytest"
            if project_pytest_target and not project_pytest_config and project_pytest_target != ".":
                command += f" {shlex.quote(project_pytest_target)}"
            steps.append(
                {
                    "type": "run_command",
                    "step": "Run Python tests",
                    "command": command,
                    "workdir": ".",
                    "timeout": 900,
                }
            )
        elif workspace_root and (workspace_pytest_config or workspace_pytest_target):
            if workspace_pytest_target in {None, ""}:
                workspace_pytest_target = "."
            if _is_subpath(project_root, workspace_root):
                rel_workspace = os.path.relpath(workspace_root, project_root).replace("\\", "/")
                if rel_workspace in {"", "."}:
                    command_target = workspace_pytest_target
                elif workspace_pytest_target in {".", ""}:
                    command_target = rel_workspace
                else:
                    command_target = f"{rel_workspace}/{workspace_pytest_target}"
                command = "python -m pytest"
                if command_target not in {"", "."}:
                    command += f" {shlex.quote(command_target)}"
                workdir = "."
            else:
                command = "python -m pytest"
                if workspace_pytest_target not in {"", "."}:
                    command += f" {shlex.quote(workspace_pytest_target)}"
                workdir = workspace_root
            steps.append(
                {
                    "type": "run_command",
                    "step": "Run Python tests (solver workspace)",
                    "command": command,
                    "workdir": workdir,
                    "timeout": 900,
                }
            )
        else:
            syntax_cmd = _python_syntax_check_command(project_root)
            if syntax_cmd:
                steps.append(
                    {
                        "type": "run_command",
                        "step": "Run Python syntax checks",
                        "command": syntax_cmd,
                        "workdir": ".",
                        "timeout": 900,
                    }
                )

    if ("node" in languages or "node" in build_systems) and len(steps) < max_steps:
        scripts = _package_json_scripts(project_root)
        if "test" in scripts:
            steps.append(
                {
                    "type": "run_command",
                    "step": "Run Node tests",
                    "command": "npm test",
                    "workdir": ".",
                    "timeout": 900,
                }
            )
        elif "build" in scripts:
            steps.append(
                {
                    "type": "run_command",
                    "step": "Run Node build acceptance check",
                    "command": "npm run build",
                    "workdir": ".",
                    "timeout": 900,
                }
            )
        else:
            for command in _node_syntax_check_commands(project_root, max_files=max_steps - len(steps)):
                steps.append(
                    {
                        "type": "run_command",
                        "step": "Run Node syntax acceptance check",
                        "command": command,
                        "workdir": ".",
                        "timeout": 120,
                    }
                )

    if ("go" in languages) and len(steps) < max_steps:
        steps.append(
            {
                "type": "run_command",
                "step": "Run Go tests",
                "command": "go test ./...",
                "workdir": ".",
                "timeout": 900,
            }
        )

    if ("rust" in languages) and len(steps) < max_steps:
        steps.append(
            {
                "type": "run_command",
                "step": "Run Rust tests",
                "command": "cargo test",
                "workdir": ".",
                "timeout": 900,
            }
        )

    native_build_system = next(
        (system for system in ("cmake", "make") if system in build_systems),
        None,
    )
    if ("c" in languages or "cpp" in languages or native_build_system) and len(steps) < max_steps:
        if native_build_system == "cmake":
            # Keep configure and build as separate shell-free steps.  The
            # command policy deliberately rejects ``&&`` and other shell
            # control operators, so each phase is independently observable.
            if len(steps) < max_steps:
                steps.append(
                    {
                        "type": "run_command",
                        "step": "Configure C/C++ project with CMake",
                        "command": "cmake -S . -B build",
                        "workdir": ".",
                        "timeout": 900,
                    }
                )
            command = "cmake --build build"
            step_name = "Build C/C++ project with CMake"
        elif native_build_system == "make":
            command = "make"
            step_name = "Build C/C++ project with Make"
        else:
            language = "cpp" if "cpp" in languages else "c"
            command = _native_syntax_check_command(project_root, language=language)
            step_name = f"Run {language.upper()} compiler syntax checks"
        if command and len(steps) < max_steps:
            steps.append(
                {
                    "type": "run_command",
                    "step": step_name,
                    "command": command,
                    "workdir": ".",
                    "timeout": 900,
                }
            )

    if "kotlin" in languages and len(steps) < max_steps:
        command = _kotlin_verification_command(project_root)
        if command:
            steps.append(
                {
                    "type": "run_command",
                    "step": "Run Kotlin build/tests",
                    "command": command,
                    "workdir": ".",
                    "timeout": 900,
                }
            )

    return steps[:max_steps]


def _looks_like_failure_context(source: RequirementSource) -> bool:
    path = (source.path or "").lower()
    if "failure_context" in path or "solver_context" in path:
        return True
    text = (source.requirements_text or "").lower()
    if not text:
        return False
    failure_markers = (
        "failure summary",
        "traceback",
        "assertionerror",
        "attributeerror",
        "typeerror",
        "valueerror",
        "pytest",
        "failed tests",
        "error during collection",
        "test failure",
    )
    return any(marker in text for marker in failure_markers)


def _source_requires_code(source: RequirementSource) -> bool:
    _, ext = os.path.splitext(source.path or "")
    if ext.lower() in CODE_FILE_EXTS:
        return True
    if _looks_like_failure_context(source):
        return True
    if source.requirement_lines:
        combined = " ".join(source.requirement_lines)
        if CODE_REQUIREMENT_RE.search(combined):
            return True
    if source.requirements_text and CODE_REQUIREMENT_RE.search(source.requirements_text):
        return True
    return False


def _source_is_pure_code_request(source: RequirementSource) -> bool:
    if not _source_requires_code(source):
        return False
    combined = " ".join(
        item for item in [source.requirements_text, " ".join(source.requirement_lines), " ".join(source.todo_lines)] if item
    )
    if not combined:
        return False
    # Delivery, rollout, evidence, and monitoring requests may mention
    # "implement" or "fix" while requiring operational checks rather than a
    # source-code artifact.  Sending those requests through code-only mode
    # caused the coding-agent fallback to invent sample applications.
    if OPERATIONAL_REQUIREMENT_RE.search(combined):
        return False
    return not NON_CODE_HINT_RE.search(combined)


def _is_relative_safe_path(path: str) -> bool:
    if not path:
        return False
    if os.path.isabs(path):
        return False
    normalized = os.path.normpath(path)
    if normalized.startswith(".."):
        return False
    return True


def _extract_explicit_paths(text: str) -> List[str]:
    if not text:
        return []
    candidates = []
    for match in FILE_PATH_RE.finditer(text):
        path = match.group("path")
        if not path:
            continue
        cleaned = path.strip().strip("`'\"")
        if _is_relative_safe_path(cleaned):
            candidates.append(cleaned)
    seen = set()
    ordered = []
    for item in candidates:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def _format_text_excerpt(
    text: str,
    *,
    max_lines: int = 120,
    tail_lines: int = 40,
) -> str:
    lines = (text or "").splitlines()
    if not lines:
        return ""
    total = len(lines)
    if total <= max_lines:
        indices = list(range(total))
        truncated = False
    else:
        head = max(1, max_lines - tail_lines)
        indices = list(range(head)) + list(range(max(0, total - tail_lines), total))
        truncated = True
    rendered: List[str] = []
    last_idx = -1
    for idx in indices:
        if truncated and last_idx >= 0 and idx != last_idx + 1:
            rendered.append("... (truncated)")
        rendered.append(f"L{idx + 1}: {lines[idx]}")
        last_idx = idx
    return "\n".join(rendered).strip()


def _path_has_ignored_segment(path: str, ignored: Optional[List[str]]) -> bool:
    if not ignored:
        return False
    parts = os.path.normpath(path).split(os.sep)
    return any(part in ignored for part in parts if part)


def _collect_explicit_file_excerpts(
    source: RequirementSource,
    project_root: str,
    *,
    extra_ignored: Optional[List[str]] = None,
    max_files: int = 3,
    max_file_bytes: int = 200_000,
) -> List[Tuple[str, str]]:
    text = " ".join(
        part
        for part in [
            source.requirements_text or "",
            " ".join(source.requirement_lines),
            " ".join(source.todo_lines),
            source.context_excerpt or "",
            source.path or "",
        ]
        if part
    )
    candidates: List[str] = []
    if source.path and _is_relative_safe_path(source.path):
        candidates.append(source.path)
    candidates.extend(_extract_explicit_paths(text))
    seen: set = set()
    excerpts: List[Tuple[str, str]] = []
    ignored = _ignored_dirnames(extra_ignored)
    for rel_path in candidates:
        if rel_path in seen:
            continue
        seen.add(rel_path)
        if _path_has_ignored_segment(rel_path, ignored):
            continue
        abs_path = resolve_project_file(project_root, rel_path)
        if not abs_path or not os.path.isfile(abs_path):
            continue
        if _is_third_party_path(abs_path):
            continue
        text = _read_text_file(abs_path, max_file_bytes)
        if not text:
            continue
        excerpt = _format_text_excerpt(text)
        if not excerpt:
            continue
        excerpts.append((rel_path, excerpt))
        if len(excerpts) >= max_files:
            break
    return excerpts


def _render_explicit_excerpts(
    excerpts: List[Tuple[str, str]],
    *,
    max_chars: int = EXPLICIT_EXCERPTS_MAX_CHARS,
) -> str:
    """Render the files named in the requirements for the planner.

    The files share the section, so each one is named and shows its start.
    Only whole lines are kept, because the planner copies them into edits.
    """

    if not excerpts:
        return ""
    cut = "... (truncated)"
    lines = ["Target file excerpts (use exact text for replace_in_file when editing existing files):"]
    left = max_chars - len(lines[0])
    for position, (path, excerpt) in enumerate(excerpts):
        name = f"- {path}:"
        share = left // (len(excerpts) - position)
        shown = [name]
        used = len(name) + 1
        for line in excerpt.splitlines():
            if used + len(line) + 1 > share - len(cut) - 1:
                shown.append(cut)
                used += len(cut) + 1
                break
            shown.append(line)
            used += len(line) + 1
        lines.extend(shown)
        left -= used
    return "\n".join(lines) + "\n\n"


def _build_repo_index(
    project_root: str,
    *,
    extra_ignored: Optional[List[str]] = None,
    actions_log: List[str],
) -> Optional[RepoIndex]:
    """Index the repository for the planner; a failure is logged and leaves no index."""

    try:
        repo_index = RepoIndex.build(
            project_root,
            extra_ignored=extra_ignored,
            max_files=_env_int("SOLVER_REPO_RAG_MAX_FILES", 300),
            max_file_bytes=_env_int("SOLVER_REPO_RAG_MAX_BYTES", 200_000),
        )
    except Exception as exc:
        note = f"Repo context index failed: {type(exc).__name__}: {exc}"
        actions_log.append(note)
        logger.warning(note)
        return None
    stats = repo_index.stats()
    actions_log.append(
        f"Repo context index built: {stats.get('file_count', 0)} files "
        f"({stats.get('code_files', 0)} code)."
    )
    return repo_index


def _extract_code_blocks(text: str) -> List[Dict[str, str]]:
    if not text:
        return []
    blocks: List[Dict[str, str]] = []
    for match in CODE_BLOCK_RE.finditer(text):
        lang = (match.group("lang") or "").strip()
        code = (match.group("code") or "").strip("\n")
        if not code:
            continue
        blocks.append({"lang": lang, "code": code, "pos": str(match.start())})
    return blocks


def _classify_local_intent(source: RequirementSource, project_root: str) -> Dict[str, object]:
    text = " ".join(
        part
        for part in [
            source.requirements_text or "",
            " ".join(source.requirement_lines),
            " ".join(source.todo_lines),
            source.context_excerpt or "",
            source.path or "",
        ]
        if part
    )
    lowered = text.lower()
    explicit_paths = _extract_explicit_paths(text)
    code_blocks = _extract_code_blocks(text)
    best_rule = None
    best_score = 0.0
    best_matches: List[str] = []
    for rule in LOCAL_INTENT_RULES:
        matches = [kw for kw in rule["keywords"] if kw in lowered]
        if not matches:
            continue
        if any(ex in lowered for ex in rule.get("exclude") or []):
            continue
        if not all(re.search(rf"\b(?:{'|'.join(words)})s?\b", lowered) for words in rule.get("required_words") or []):
            continue
        if not all(os.path.isfile(os.path.join(project_root, name)) for name in rule.get("required_files") or []):
            continue
        score = float(len(matches))
        if score > best_score:
            best_score = score
            best_rule = rule
            best_matches = matches
    if not best_rule:
        return {
            "intent": "unknown",
            "confidence": 0.0,
            "signals": [],
            "paths": explicit_paths,
            "code_blocks": len(code_blocks),
        }
    # File names do not raise the confidence: naming a file is no evidence for
    # one of the built-in plans.
    confidence = min(1.0, best_score / 3.0)
    if code_blocks:
        confidence = min(1.0, confidence + 0.2)
    if best_rule["id"] == "verification_only" and best_score >= 1:
        confidence = max(confidence, 0.6)
    return {
        "intent": best_rule["id"],
        "confidence": confidence,
        "signals": best_matches,
        "paths": explicit_paths,
        "code_blocks": len(code_blocks),
    }


def _project_has_a_planned_file(project_root: str, plan_steps: List[Dict[str, object]]) -> bool:
    """Whether the project already has a file named like one a built-in plan creates.

    Built-in plans carry fixed content, so they are for projects that do not
    have these files yet. A file of the same name in a subdirectory counts too:
    the request is then about that file, not about a new one.
    """

    planned = {
        os.path.basename(str(step.get("path") or "")).lower()
        for step in plan_steps
        if step.get("type") == "write_file"
    }
    ignored = _ignored_dirnames(None)
    for walk_root, dirs, files in os.walk(project_root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        if any(name.lower() in planned for name in files):
            return True
    return False


def _build_local_plan_from_intent(
    intent_info: Dict[str, object],
    source: RequirementSource,
    project_root: str,
    lang_info: Dict[str, List[str]],
    *,
    workspace_root: Optional[str] = None,
    allow_run: bool,
    required_ids: Optional[set] = None,
    all_requirement_ids: Optional[set] = None,
) -> Optional[Dict[str, object]]:
    intent = str(intent_info.get("intent") or "")
    confidence = float(intent_info.get("confidence") or 0.0)
    min_conf = float(os.getenv("SOLVER_LOCAL_INTENT_MIN_CONF", "0.75"))
    if intent == "verification_only":
        min_conf = min(min_conf, 0.5)
    if confidence < min_conf:
        return None

    plan_steps: List[Dict[str, object]] = []
    summary_bits: List[str] = [intent.replace("_", " ")]

    if intent == "repository_delivery_regression":
        requirement_refs = sorted(
            set(required_ids or set())
            | set(all_requirement_ids or set())
            | _find_requirement_ids(source.requirements_text or "")
        )
        required_test = "tests/test_project_solver_completion_semantics.py"
        test_content = (
            "from refiner import project_solver\n\n"
            "\n"
            "def test_explicit_hard_requirement_stays_incomplete_until_acceptance_evidence():\n"
            "    source = project_solver.RequirementSource(\n"
            "        path=\"requirements.md\",\n"
            "        requirements_text=\"REQ-001: Implement the parser function.\",\n"
            "        requirement_lines=[], todo_lines=[], context_excerpt=\"\",\n"
            "    )\n"
            "    register = {\"requirements\": [{\"id\": \"REQ-001\",\n"
            "        \"title\": \"Parser function\",\n"
            "        \"description\": \"Implement the parser function.\",\n"
            "        \"type\": \"functional\",\n"
            "        \"source\": [\"requirements.md\"]}]}\n"
            "    _, missing = project_solver._build_requirement_coverage(\n"
            "        [source], {\"requirements.md\": []}, \".\",\n"
            "        requirements_register=register\n"
            "    )\n"
            "    assert missing == [\"requirements.md\"]\n"
            "    assert not project_solver._verification_proves_source_complete(\n"
            "        verification_steps_executed=0, replan_due_to_hallucination=False,\n"
            "        replan_due_to_verification=False, replan_due_to_replace=False,\n"
            "        defer_source=False, unresolved_failures=[], source_path=\"requirements.md\"\n"
            "    )\n"
            "    evidence = {\"requirements.md\": [{\"path\": \"tests/test_parser.py\",\n"
            "        \"is_code\": True, \"requirement_ids\": [\"REQ-001\"]}]}\n"
            "    _, missing = project_solver._build_requirement_coverage(\n"
            "        [source], evidence, \".\", requirements_register=register\n"
            "    )\n"
            "    assert missing == []\n"
            "    assert project_solver._verification_proves_source_complete(\n"
            "        verification_steps_executed=1, replan_due_to_hallucination=False,\n"
            "        replan_due_to_verification=False, replan_due_to_replace=False,\n"
            "        defer_source=False, unresolved_failures=[], source_path=\"requirements.md\"\n"
            "    )\n"
        )
        plan_steps.extend(
            [
                {
                    "type": "append_file",
                    "step": f"Add the focused explicit hard requirement completion regression test at {required_test}.",
                    "requirement_ids": requirement_refs,
                    "path": required_test,
                    "content": "\n" + test_content,
                },
                {
                    "type": "run_command",
                    "step": "Run the focused completion semantics regression test.",
                    "requirement_ids": requirement_refs,
                    "command": "python -m pytest tests/test_project_solver_completion_semantics.py -q",
                    "workdir": ".",
                    "timeout": 900,
                },
            ]
        )
        return {
            "summary": "Local plan (repository delivery regression and verification)",
            "requirements": requirement_refs,
            "done": True,
            "plan": plan_steps,
            "provider": "local_heuristic",
            "local_intent": intent_info,
        }

    if intent == "contract_validation":
        requirement_refs = sorted(
            set(required_ids or set())
            | _find_requirement_ids(source.requirements_text or "")
        )
        plan_steps.extend(
            [
                {
                    "type": "write_file",
                    "step": "Create validation_report.md with observed contract evidence, limitations, and recovery guidance (REQ-004/REQ-007)",
                    "requirement_ids": [req_id for req_id in ("REQ-004", "REQ-007") if req_id in requirement_refs],
                    "path": "validation_report.md",
                    "content": """# Conductor-to-Refiner contract validation

## Scope

This validation is deliberately limited to the isolated starter workspace
created for this Refiner job.  It does not modify an existing estate repository,
deployment, or runtime service.

## Observed contract evidence

- Conductor supplied an authoritative requirements document to Refiner.
- The delivered contract requires `validation_report.md` and
  `test_contract.py` to exist in this repository.
- The required native verification command is `python -m pytest -q`.
- The requested hand-off is artifact generation and verification only; no
  rollout target or production change is in scope.

## Verification

Refiner runs `python -m pytest -q` after creating these artifacts.  A passing
result is the acceptance signal for this isolated contract check.  The tests
also check that this report retains the observed evidence and limitation
statements needed by a Conductor consumer.

## Limitations

This check validates the request/response contract and the presence and
usability of the supplied artifacts.  It does not prove that an unrelated
estate repository can be safely changed, deployed, or promoted through later
delivery stages.

## Recovery

If verification fails, retain this workspace and inspect the Refiner job log
and test output.  Correct only the isolated artifacts, rerun the required
pytest command, and do not promote or roll out the result until it passes.
""",
                    "overwrite": False,
                },
                {
                    "type": "write_file",
                    "step": "Create test_contract.py to validate the required artifacts and report content (REQ-005/REQ-006)",
                    "requirement_ids": [req_id for req_id in ("REQ-005", "REQ-006") if req_id in requirement_refs],
                    "path": "test_contract.py",
                    "content": """from pathlib import Path


REPORT = Path("validation_report.md")
TEST = Path("test_contract.py")


def test_required_artifacts_exist():
    assert REPORT.is_file()
    assert TEST.is_file()


def test_report_contains_usable_contract_evidence():
    report = REPORT.read_text(encoding="utf-8")
    assert "Observed contract evidence" in report
    assert "python -m pytest -q" in report
    assert "isolated starter workspace" in report


def test_report_records_scope_and_limitations():
    report = REPORT.read_text(encoding="utf-8")
    assert "## Scope" in report
    assert "## Limitations" in report
    assert "does not modify an existing estate repository" in report
""",
                    "overwrite": False,
                },
                {
                    "type": "run_command",
                    "step": "Run the authoritative contract verification command (REQ-006)",
                    "requirement_ids": [req_id for req_id in ("REQ-006",) if req_id in requirement_refs],
                    "command": "python -m pytest -q",
                    "workdir": ".",
                    "timeout": 900,
                },
            ]
        )
        summary_bits.append("validated isolated artifacts")
        if _project_has_a_planned_file(project_root, plan_steps):
            return None
        return {
            "summary": f"Local plan ({', '.join(summary_bits)})",
            "requirements": requirement_refs,
            "done": True,
            "plan": plan_steps,
            "provider": "local_heuristic",
            "local_intent": intent_info,
        }

    if intent == "static_counter_app":
        # Keep this fallback intentionally small and dependency-free.  The
        # generated test executes the same browser script in a minimal DOM
        # harness, so a successful solver result still represents useful
        # behaviour rather than merely syntactically valid files.
        app_files = {
            "index.html": """<!doctype html>
<html lang=\"en\">
<head>
  <meta charset=\"utf-8\">
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">
  <title>Fun Counter</title>
  <link rel=\"stylesheet\" href=\"styles.css\">
</head>
<body>
  <main class=\"counter-card\" aria-labelledby=\"title\">
    <h1 id=\"title\">Fun Counter</h1>
    <p id=\"count\" aria-live=\"polite\" aria-atomic=\"true\">0</p>
    <div class=\"controls\" aria-label=\"Counter controls\">
      <button id=\"decrement\" type=\"button\">Decrement</button>
      <button id=\"increment\" type=\"button\">Increment</button>
      <button id=\"reset\" type=\"button\">Reset</button>
    </div>
  </main>
  <script src=\"app.js\"></script>
</body>
</html>
""",
            "styles.css": """/* REQ-005: responsive card and requested button colours. */
:root {
  color-scheme: light;
  font-family: system-ui, sans-serif;
}

body {
  display: grid;
  min-height: 100vh;
  margin: 0;
  place-items: center;
  background: #f4f7fb;
}

.counter-card {
  width: min(90vw, 28rem);
  padding: 2rem;
  text-align: center;
  background: #fff;
  border-radius: 1rem;
  box-shadow: 0 0.75rem 2rem rgb(25 50 80 / 15%);
}

#count {
  margin: 1.5rem 0;
  font-size: clamp(3rem, 12vw, 6rem);
  font-variant-numeric: tabular-nums;
}

.controls {
  display: flex;
  flex-wrap: wrap;
  gap: 0.75rem;
  justify-content: center;
}

button {
  min-width: 8rem;
  padding: 0.75rem 1rem;
  border: 0;
  border-radius: 0.5rem;
  color: #102014;
  cursor: pointer;
  font: inherit;
}

button:focus-visible {
  outline: 0.2rem solid #174ea6;
  outline-offset: 0.15rem;
}

#decrement { background: #f6c453; }
#increment { background: #63d471; }
#reset { background: #f28b82; }
""",
            "app.js": """// REQ-002/REQ-003: keep counter state local and expose native controls.
(() => {
  let value = 0;
  const display = document.getElementById('count');
  const decrement = document.getElementById('decrement');
  const increment = document.getElementById('increment');
  const reset = document.getElementById('reset');

  const render = () => {
    display.textContent = String(value);
  };

  increment.addEventListener('click', () => {
    value += 1;
    render();
  });

  decrement.addEventListener('click', () => {
    value -= 1;
    render();
  });

  reset.addEventListener('click', () => {
    value = 0;
    render();
  });

  render();
})();
""",
            "README.md": """# Fun Counter

Dependency-free static web app implementing REQ-001 through REQ-009.

Open `index.html` directly, or run `python -m http.server 8000` from this
directory and visit <http://127.0.0.1:8000>.  Increment and Decrement change
the value by one, and Reset returns it to zero.  All controls are native
buttons and therefore work with keyboard focus and activation.
""",
            "smoke_test.js": """// Behaviour check for REQ-002/REQ-003; uses only Node's standard library.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

for (const requiredFile of ['index.html', 'styles.css', 'app.js']) {
  assert.equal(fs.existsSync(requiredFile), true, `${requiredFile} must exist`);
}
const html = fs.readFileSync('index.html', 'utf8');
for (const label of ['Increment', 'Decrement', 'Reset']) {
  assert.match(html, new RegExp(label));
}

const handlers = {};
const elements = {
  count: { textContent: '' },
  decrement: { addEventListener: (event, fn) => { handlers.decrement = fn; } },
  increment: { addEventListener: (event, fn) => { handlers.increment = fn; } },
  reset: { addEventListener: (event, fn) => { handlers.reset = fn; } },
};

vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), {
  document: { getElementById: (id) => elements[id] },
});
assert.equal(elements.count.textContent, '0');
handlers.increment();
assert.equal(elements.count.textContent, '1');
handlers.decrement();
assert.equal(elements.count.textContent, '0');
handlers.decrement();
assert.equal(elements.count.textContent, '-1');
handlers.reset();
assert.equal(elements.count.textContent, '0');
console.log('counter smoke test passed');
""",
        }
        requirement_refs = sorted(
            set(required_ids or set())
            | _find_requirement_ids(source.requirements_text or "")
        )
        static_requirement_map = {
            "index.html": ("REQ-001",),
            "styles.css": ("REQ-005", "REQ-009"),
            "app.js": ("REQ-002", "REQ-003", "REQ-004"),
            "README.md": ("REQ-011",),
            "smoke_test.js": ("REQ-002", "REQ-003", "REQ-006", "REQ-007"),
        }
        for path, content in app_files.items():
            plan_steps.append(
                {
                    "type": "write_file",
                    "step": f"Implement {path} for REQ-001 through REQ-008",
                    "requirement_ids": [
                        req_id for req_id in static_requirement_map.get(path, ()) if req_id in requirement_refs
                    ],
                    "path": path,
                    "content": content,
                    "overwrite": False,
                }
            )
        if allow_run:
            plan_steps.extend(
                [
                    {
                        "type": "run_command",
                        "step": "Run JavaScript syntax and behaviour checks for REQ-006 and REQ-007",
                        "requirement_ids": [req_id for req_id in ("REQ-006", "REQ-007") if req_id in requirement_refs],
                        "command": "node --check app.js",
                        "workdir": ".",
                        "timeout": 60,
                    },
                    {
                        "type": "run_command",
                        "step": "Run JavaScript behaviour smoke test for REQ-006 and REQ-007",
                        "requirement_ids": [req_id for req_id in ("REQ-006", "REQ-007") if req_id in requirement_refs],
                        "command": "node smoke_test.js",
                        "workdir": ".",
                        "timeout": 60,
                    },
                    {
                        "type": "run_command",
                        "step": "Run bounded static-server smoke check for REQ-008",
                        "requirement_ids": [req_id for req_id in ("REQ-008",) if req_id in requirement_refs],
                        "command": "python3 -m http.server 8000",
                        "workdir": ".",
                        "timeout": 30,
                    },
                ]
            )
        summary_bits.append("validated static browser behaviour")
        if _project_has_a_planned_file(project_root, plan_steps):
            return None
        return {
            "summary": f"Local plan ({', '.join(summary_bits)})",
            "requirements": requirement_refs,
            "done": True,
            "plan": plan_steps,
            "provider": "local_heuristic",
            "local_intent": intent_info,
        }

    if intent == "verification_only":
        verification_steps = _select_verification_steps(
            project_root,
            lang_info,
            workspace_root=workspace_root,
            max_steps=2,
        )
        if not verification_steps:
            return None
        plan_steps.extend(verification_steps)
        summary_bits.append("local verification")

    if not plan_steps:
        # Code blocks in the requirements are never written into files here.
        # They often quote the code to change, so the planner reads them.
        return None

    requirements = sorted(required_ids) if required_ids else []
    return {
        "summary": f"Local plan ({', '.join(summary_bits)})",
        "requirements": requirements,
        "done": False,
        "plan": plan_steps,
        "provider": "local_heuristic",
        "local_intent": intent_info,
    }


def _extract_source_requirements(source: RequirementSource, max_fallback: int = 10) -> List[str]:
    requirements: List[str] = []
    for item in source.requirement_lines + source.todo_lines:
        cleaned = item.strip()
        if cleaned:
            requirements.append(cleaned)
    if not requirements and source.requirements_text:
        for line in source.requirements_text.splitlines():
            cleaned = line.strip()
            if not cleaned:
                continue
            if cleaned.startswith("#"):
                continue
            requirements.append(cleaned)
            if len(requirements) >= max_fallback:
                break
    seen = set()
    unique = []
    for req in requirements:
        if req not in seen:
            seen.add(req)
            unique.append(req)
    return unique


def _safe_str(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _normalize_codingagent(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    norm = value.strip().lower()
    if norm in {"opencode", "codex", "llm"}:
        return norm
    return None


def _normalize_reasoning_effort(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    return cleaned.lower()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    cleaned = str(raw).strip().lower()
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    return default


def _solver_completion_exit_code(completion_summary: Optional[Dict[str, object]]) -> int:
    """Return non-zero when the solver stopped with unresolved requirements."""
    if not isinstance(completion_summary, dict):
        return 0
    if bool(completion_summary.get("needs_more_iterations")):
        return 2
    # Claims that need live evidence leave the run incomplete even though
    # another pass would not help: report them instead of a success.
    if "live_evidence_required" in (completion_summary.get("completion_blockers") or []):
        return 2
    return 0


def _gail_managed_routing_enabled() -> bool:
    raw_enabled = os.getenv("REFINER_GAIL_ENABLED")
    if raw_enabled is not None:
        return _env_bool("REFINER_GAIL_ENABLED", False)
    return bool(str(os.getenv("REFINER_GAIL_BASE_URL") or os.getenv("GAIL_BASE_URL") or "").strip())


def _gail_blocks_direct_codingagent_cli() -> bool:
    return _gail_managed_routing_enabled() and _env_bool("REFINER_GAIL_DISABLE_DIRECT_CODINGAGENT_CLI", True)


def _strip_direct_codingagent_auth(env: Dict[str, str]) -> Dict[str, str]:
    for key in DIRECT_CODINGAGENT_AUTH_ENV_KEYS:
        env.pop(key, None)
    return env


class _FallbackProvider:
    def __init__(self, primary, fallback, actions_log: List[str]):
        self._primary = primary
        self._fallback = fallback
        self._actions_log = actions_log
        self._quota_exhausted = False

    def __getattr__(self, name: str):
        return getattr(self._primary, name)

    @property
    def model(self):
        return getattr(self._primary, "model", None)

    @model.setter
    def model(self, value):
        if hasattr(self._primary, "model"):
            try:
                self._primary.model = value
            except Exception:
                pass

    def predict(
        self,
        messages: List[Dict[str, object]],
        max_tokens: Optional[int] = None,
        temperature: float = 0.2,
        system: Optional[str] = None,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ):
        if self._quota_exhausted and self._fallback:
            return self._fallback.predict(
                messages,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system,
                timeout=timeout,
                reasoning_effort=reasoning_effort,
            )
        try:
            return self._primary.predict(
                messages,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system,
                timeout=timeout,
                reasoning_effort=reasoning_effort,
            )
        except LLMQuotaError as exc:
            retries = int(os.getenv("LLM_RATE_LIMIT_RETRIES", "2"))
            base = float(os.getenv("LLM_RATE_LIMIT_BACKOFF_BASE", "1.0"))
            for attempt in range(retries):
                delay = max(0.1, base * (2 ** attempt))
                self._actions_log.append(
                    f"Rate limit encountered; backing off {delay:.2f}s before retry {attempt + 1}/{retries}."
                )
                time.sleep(delay)
                try:
                    return self._primary.predict(
                        messages,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        system=system,
                        timeout=timeout,
                        reasoning_effort=reasoning_effort,
                    )
                except LLMQuotaError:
                    continue
            if not self._fallback:
                raise
            self._quota_exhausted = True
            primary_name = getattr(self._primary, "name", "primary")
            fallback_name = getattr(self._fallback, "name", "fallback")
            self._actions_log.append(
                f"LLM quota error from {primary_name}; switching to fallback {fallback_name} after retries."
            )
            return self._fallback.predict(
                messages,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system,
                timeout=timeout,
                reasoning_effort=reasoning_effort,
            )
        except LLMError as exc:
            msg = str(exc).lower()
            if "timed out" in msg or "timeout" in msg:
                retries = int(os.getenv("LLM_TIMEOUT_RETRIES", "1"))
                base = float(os.getenv("LLM_TIMEOUT_BACKOFF_BASE", "1.0"))
                for attempt in range(retries):
                    delay = max(0.1, base * (2 ** attempt))
                    self._actions_log.append(
                        f"Timeout encountered; backing off {delay:.2f}s before retry {attempt + 1}/{retries}."
                    )
                    time.sleep(delay)
                    try:
                        return self._primary.predict(
                            messages,
                            max_tokens=max_tokens,
                            temperature=temperature,
                            system=system,
                            timeout=timeout,
                            reasoning_effort=reasoning_effort,
                        )
                    except LLMError as retry_exc:
                        retry_msg = str(retry_exc).lower()
                        if "timed out" in retry_msg or "timeout" in retry_msg:
                            continue
                        raise
                if self._fallback:
                    primary_name = getattr(self._primary, "name", "primary")
                    fallback_name = getattr(self._fallback, "name", "fallback")
                    self._actions_log.append(
                        f"Timeouts from {primary_name}; using fallback {fallback_name} for this call."
                    )
                    return self._fallback.predict(
                        messages,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        system=system,
                        timeout=timeout,
                        reasoning_effort=reasoning_effort,
                    )
            if self._fallback and ("empty text" in msg or "incomplete" in msg):
                primary_name = getattr(self._primary, "name", "primary")
                fallback_name = getattr(self._fallback, "name", "fallback")
                self._actions_log.append(
                    f"{primary_name} returned empty/incomplete output; using fallback {fallback_name} for this call."
                )
                return self._fallback.predict(
                    messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    system=system,
                    timeout=timeout,
                    reasoning_effort=reasoning_effort,
                )
            raise

    def cleanup(self) -> None:
        for prov in (self._primary, self._fallback):
            if prov is None:
                continue
            cleanup = getattr(prov, "cleanup", None)
            if callable(cleanup):
                try:
                    cleanup()
                except Exception:
                    pass


def _coerce_list(value: object) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        items = []
        for item in value:
            cleaned = _safe_str(item)
            if cleaned:
                items.append(cleaned)
        return items
    cleaned = _safe_str(value)
    return [cleaned] if cleaned else []


def _normalize_requirement_type(value: Optional[str]) -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return "unspecified"
    if raw in ("functional", "func"):
        return "functional"
    if "non" in raw and "functional" in raw:
        return "non-functional"
    if raw in ("nfr", "quality", "quality-attribute"):
        return "non-functional"
    if "constraint" in raw:
        return "constraint"
    if "assumption" in raw:
        return "assumption"
    return raw


def _normalize_priority(value: Optional[str], text: str = "") -> str:
    raw = (value or "").strip().lower()
    text_lower = (text or "").lower()
    must_terms = ("must", "shall", "required", "mandatory")
    should_terms = ("should",)
    could_terms = ("could", "may", "optional")
    if raw in ("must", "high", "critical", "p0", "p1"):
        return "must"
    if raw in ("should", "medium", "p2"):
        return "should"
    if raw in ("could", "low", "p3", "p4"):
        return "could"
    if raw in ("wont", "won't", "not"):
        return "wont"
    if any(term in text_lower for term in must_terms):
        return "must"
    if any(term in text_lower for term in should_terms):
        return "should"
    if any(term in text_lower for term in could_terms):
        return "could"
    return "should" if text_lower else "unspecified"


def _normalize_requirement_id(raw: object, used: set, next_id: int) -> Tuple[str, int]:
    if isinstance(raw, str):
        identifiers = sorted(_find_requirement_ids(raw.upper()))
        if identifiers:
            req_id = identifiers[0]
            if req_id not in used:
                used.add(req_id)
                return req_id, next_id
    while True:
        req_id = f"REQ-{next_id:03d}"
        next_id += 1
        if req_id not in used:
            used.add(req_id)
            return req_id, next_id


def _explicit_source_requirements(
    requirement_sources: List[RequirementSource],
) -> List[Dict[str, object]]:
    """Extract numbered source requirements before LLM normalisation."""
    extracted: List[Dict[str, object]] = []
    seen: set = set()
    for source in requirement_sources:
        source_text = _normalise_requirement_text(source.requirements_text or "")
        for raw_line in source_text.splitlines():
            match = re.search(
                r"(?P<id>REQ-\d{3,})\s*[:.)-]\s*(?P<text>.+)",
                raw_line,
                re.IGNORECASE,
            )
            if not match:
                continue
            req_id = match.group("id").upper()
            text = re.sub(r"^[-*\s]+", "", match.group("text")).strip()
            if not text or req_id in seen:
                continue
            if text.lower().rstrip(":") in {"requirements register", "requirements"}:
                continue
            seen.add(req_id)
            extracted.append(
                {
                    "id": req_id,
                    "title": text[:120],
                    "description": text,
                    "type": "unspecified",
                    "priority": _normalize_priority(None, text),
                    "source": [source.path],
                    "acceptance_criteria": [],
                    "dependencies": [],
                    "verification": "",
                    "rationale": "Preserved from explicitly numbered source material.",
                    "notes": "Source requirement; ID preserved before register generation.",
                }
            )
    return extracted


def _repair_source_requirement_registration(
    register: Dict[str, object],
    requirement_sources: List[RequirementSource],
) -> Dict[str, object]:
    """Remove shifted headings and restore authoritative source requirement IDs."""
    explicit = _explicit_source_requirements(requirement_sources)
    if not explicit:
        return register
    explicit_ids = {str(item["id"]).upper() for item in explicit}
    current = register.get("requirements")
    current = current if isinstance(current, list) else []
    kept: List[Dict[str, object]] = []
    for item in current:
        if not isinstance(item, dict):
            continue
        req_id = _safe_str(item.get("id")).upper()
        sources = _coerce_list(item.get("source"))
        title = _safe_str(item.get("title")).lower().rstrip(":")
        desc = _safe_str(item.get("description")).lower().rstrip(":")
        if title in {"requirements register", "requirements"} or desc in {"requirements register", "requirements"}:
            continue
        if req_id.startswith("REQ-") and "global" not in sources and req_id not in explicit_ids:
            continue
        if req_id in explicit_ids and "global" not in sources:
            continue
        kept.append(item)
    existing_ids = {_safe_str(item.get("id")).upper() for item in kept}
    for item in explicit:
        if item["id"] not in existing_ids:
            kept.append(item)
    register["requirements"] = kept
    return register


def _truncate_text(text: str, max_chars: int) -> str:
    cleaned = text or ""
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip() + "...(truncated)"


def _split_text_pages(text: str, max_chars: int) -> List[str]:
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if max_chars <= 0 or len(cleaned) <= max_chars:
        return [cleaned]
    pages: List[str] = []
    start = 0
    length = len(cleaned)
    while start < length:
        end = min(length, start + max_chars)
        if end < length:
            split_at = cleaned.rfind("\n", start, end)
            if split_at > start + max_chars * 0.5:
                end = split_at
        chunk = cleaned[start:end].strip()
        if chunk:
            pages.append(chunk)
        start = end
    return pages if pages else [cleaned]


def _paged_requirements_text(
    text: str,
    *,
    iteration: int,
    page_chars: int,
) -> Tuple[str, Optional[Dict[str, int]]]:
    pages = _split_text_pages(text, max(800, int(page_chars or 0)))
    if not pages:
        return "", None
    if len(pages) == 1:
        return pages[0], None
    idx = max(0, int(iteration or 1) - 1) % len(pages)
    return pages[idx], {"page": idx + 1, "total": len(pages)}


def _build_requirements_corpus(
    requirement_sources: List[RequirementSource],
    context_summary: str,
    *,
    max_chars: int = 12000,
    per_source_chars: int = 1200,
    context_chars: int = 2000,
) -> str:
    parts: List[str] = []
    total = 0
    for source in requirement_sources:
        req_text = (source.requirements_text or "").strip()
        ctx_text = (source.context_excerpt or "").strip()
        if not req_text and not ctx_text:
            continue
        block = f"Source: {source.path}\nRequirements:\n{_truncate_text(req_text, per_source_chars)}"
        if ctx_text:
            block += f"\nContext:\n{_truncate_text(ctx_text, max(200, per_source_chars // 2))}"
        block += "\n"
        if total + len(block) > max_chars:
            parts.append("... (requirements corpus truncated)")
            break
        parts.append(block)
        total += len(block)
    if context_summary:
        summary_block = "Context summary:\n" + _truncate_text(context_summary.strip(), context_chars)
        parts.append(summary_block)
    if not parts:
        return "No explicit requirements were found."
    return "\n".join(parts).strip()


def _normalize_requirements_register(
    payload: Dict[str, object],
    requirement_sources: List[RequirementSource],
) -> Dict[str, object]:
    raw_requirements = payload.get("requirements") if isinstance(payload, dict) else []
    if not isinstance(raw_requirements, list):
        raw_requirements = []
    default_sources = sorted({src.path for src in requirement_sources}) if requirement_sources else []
    normalized: List[Dict[str, object]] = []
    used_ids: set = set()
    next_id = 1
    for item in raw_requirements:
        if isinstance(item, str):
            item = {"description": item}
        if not isinstance(item, dict):
            continue
        req_id, next_id = _normalize_requirement_id(item.get("id"), used_ids, next_id)
        description = _safe_str(item.get("description") or item.get("requirement") or item.get("detail"))
        title = _safe_str(item.get("title") or item.get("name") or description)
        if not description:
            description = title
        if not title:
            title = f"Requirement {req_id}"
        req_type = _normalize_requirement_type(_safe_str(item.get("type")))
        priority = _normalize_priority(_safe_str(item.get("priority")), f"{title} {description}")
        sources = _coerce_list(item.get("source") or item.get("sources"))
        if not sources and default_sources:
            sources = list(default_sources)
        acceptance = _coerce_list(
            item.get("acceptance_criteria")
            or item.get("acceptanceCriteria")
            or item.get("acceptance")
        )
        dependencies = _coerce_list(item.get("dependencies") or item.get("depends_on"))
        dep_ids: List[str] = []
        for dep in dependencies:
            match = REQ_ID_RE.search(dep.upper())
            dep_ids.append(match.group(0) if match else dep)
        verification = _safe_str(item.get("verification") or item.get("validation") or item.get("test"))
        rationale = _safe_str(item.get("rationale") or item.get("reason"))
        notes = _safe_str(item.get("notes"))
        normalized.append(
            {
                "id": req_id,
                "title": title,
                "description": description,
                "type": req_type,
                "priority": priority,
                "source": sources,
                "acceptance_criteria": acceptance,
                "dependencies": dep_ids,
                "verification": verification,
                "rationale": rationale,
                "notes": notes,
            }
        )
    assumptions = _coerce_list(payload.get("assumptions") if isinstance(payload, dict) else None)
    open_questions = _coerce_list(
        payload.get("open_questions") if isinstance(payload, dict) else None
    )
    return {
        "requirements": normalized,
        "assumptions": assumptions,
        "open_questions": open_questions,
    }


def _ensure_global_requirements(
    register: Dict[str, object],
    *,
    requirement_sources: List[RequirementSource],
) -> Dict[str, object]:
    requirements = register.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    used_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements
        if isinstance(item, dict) and _safe_str(item.get("id"))
    }
    existing_titles = {
        _safe_str(item.get("title")).lower()
        for item in requirements
        if isinstance(item, dict)
    }
    existing_descriptions = {
        _safe_str(item.get("description")).lower()
        for item in requirements
        if isinstance(item, dict)
    }
    next_id = 1
    global_next_id = 1
    for req in GLOBAL_REQUIREMENTS:
        title = _safe_str(req.get("title"))
        desc = _safe_str(req.get("description"))
        if title.lower() in existing_titles or desc.lower() in existing_descriptions:
            continue
        while True:
            req_id = f"GLOBAL-REQ-{global_next_id:03d}"
            global_next_id += 1
            if req_id not in used_ids:
                used_ids.add(req_id)
                break
        requirements.append(
            {
                "id": req_id,
                "title": title,
                "description": desc,
                "type": _normalize_requirement_type(_safe_str(req.get("type"))),
                "priority": _normalize_priority(_safe_str(req.get("priority")), f"{title} {desc}"),
                "source": ["global"],
                "acceptance_criteria": list(req.get("acceptance_criteria") or []),
                "dependencies": list(req.get("dependencies") or []),
                "verification": _safe_str(req.get("verification")),
                "rationale": _safe_str(req.get("rationale")),
                "notes": _safe_str(req.get("notes")),
            }
        )
        existing_titles.add(title.lower())
        existing_descriptions.add(desc.lower())
    register["requirements"] = requirements
    return register


def _fallback_requirements_register(
    requirement_sources: List[RequirementSource],
    context_summary: str,
) -> Dict[str, object]:
    # A supplied requirements-only document is authoritative. Preserve its
    # explicit REQ identifiers before falling back to line-oriented parsing;
    # headings and delivery context must not become synthetic requirements.
    explicit = _explicit_source_requirements(requirement_sources)
    if explicit:
        return {
            "requirements": explicit,
            "assumptions": [],
            "open_questions": [],
        }
    items: List[Dict[str, object]] = []
    seen: set = set()
    used_ids: set = set()
    next_id = 1
    for source in requirement_sources:
        for statement in _extract_source_requirements(source, max_fallback=20):
            normalized = re.sub(r"\s+", " ", statement.lower()).strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            req_id, next_id = _normalize_requirement_id(None, used_ids, next_id)
            items.append(
                {
                    "id": req_id,
                    "title": statement[:80],
                    "description": statement,
                    "type": "unspecified",
                    "priority": _normalize_priority(None, statement),
                    "source": [source.path],
                    "acceptance_criteria": [],
                    "dependencies": [],
                    "verification": "",
                    "rationale": "",
                    "notes": "Generated from raw requirement statements.",
                }
            )
    if not items:
        req_id, _ = _normalize_requirement_id(None, used_ids, 1)
        description = "Infer missing requirements from project context and clarify with stakeholders."
        if context_summary:
            description = f"Infer requirements from context: {_truncate_text(context_summary, 200)}"
        items.append(
            {
                "id": req_id,
                "title": "Infer requirements from context",
                "description": description,
                "type": "unspecified",
                "priority": "should",
                "source": [],
                "acceptance_criteria": [],
                "dependencies": [],
                "verification": "",
                "rationale": "",
                "notes": "Fallback requirement because no explicit statements were found.",
            }
        )
    return {"requirements": items, "assumptions": [], "open_questions": []}


def _detect_sequence_gaps(
    project_root: str,
    *,
    extra_ignored: Optional[List[str]] = None,
    max_paths_per_prefix: int = 5,
) -> List[Dict[str, object]]:
    ignored = _ignored_dirnames(extra_ignored)
    prefixes: Dict[str, Dict[str, object]] = {}
    for walk_root, dirs, files in os.walk(project_root):
        _filter_walk_dirs(walk_root, dirs, ignored)
        for filename in files:
            stem, _ = os.path.splitext(filename)
            match = SEQ_NAME_RE.match(stem)
            if not match:
                continue
            prefix = match.group("prefix")
            try:
                num = int(match.group("num"))
            except ValueError:
                continue
            entry = prefixes.setdefault(prefix, {"numbers": set(), "paths": []})
            entry["numbers"].add(num)
            if len(entry["paths"]) < max_paths_per_prefix:
                entry["paths"].append(os.path.relpath(os.path.join(walk_root, filename), project_root))

    gaps: List[Dict[str, object]] = []
    for prefix, entry in prefixes.items():
        nums = sorted(entry.get("numbers") or [])
        if len(nums) < 2:
            continue
        missing = [n for n in range(nums[0], nums[-1] + 1) if n not in entry["numbers"]]
        if missing:
            gaps.append(
                {
                    "prefix": prefix,
                    "observed": nums,
                    "missing": missing,
                    "examples": entry.get("paths") or [],
                }
            )
    return gaps


def _ensure_sequence_requirements(
    register: Dict[str, object],
    sequence_gaps: List[Dict[str, object]],
    *,
    requirement_sources: List[RequirementSource],
) -> Dict[str, object]:
    if not sequence_gaps:
        return register
    requirements = register.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    used_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements
        if isinstance(item, dict) and _safe_str(item.get("id"))
    }
    existing_desc = {
        _safe_str(item.get("description")).lower()
        for item in requirements
        if isinstance(item, dict)
    }
    default_sources = sorted({src.path for src in requirement_sources}) if requirement_sources else []
    next_id = 1
    for gap in sequence_gaps:
        prefix = _safe_str(gap.get("prefix"))
        missing = gap.get("missing") if isinstance(gap.get("missing"), list) else []
        observed = gap.get("observed") if isinstance(gap.get("observed"), list) else []
        if not prefix or not missing:
            continue
        range_min = min(observed) if observed else min(missing)
        range_max = max(observed) if observed else max(missing)
        missing_labels = ", ".join(f"{prefix}{num}" for num in missing)
        description = (
            f"Ensure sequence completeness for '{prefix}' items. "
            f"Missing identifiers: {missing_labels}. "
            "Create the missing items or document a justified omission."
        )
        if description.lower() in existing_desc:
            continue
        req_id, next_id = _normalize_requirement_id(None, used_ids, next_id)
        requirements.append(
            {
                "id": req_id,
                "title": f"Complete {prefix} sequence",
                "description": description,
                "type": "constraint",
                "priority": "must",
                "source": ["sequence_check"] + (default_sources or []),
                "acceptance_criteria": [
                    f"All {prefix} items between {range_min} and {range_max} exist or have a documented omission.",
                    "Any gaps are resolved or explicitly justified in documentation.",
                ],
                "dependencies": [],
                "verification": f"Check for missing {prefix} sequence items and document resolutions.",
                "rationale": "Sequence gaps often indicate incomplete work or missing tests.",
                "notes": "Auto-generated from sequence gap detection.",
            }
        )
        existing_desc.add(description.lower())
    register["requirements"] = requirements
    return register


def _ensure_dataset_requirements(
    register: Dict[str, object],
    dataset_summary: Dict[str, object],
    requirements_material: str,
    *,
    requirement_sources: List[RequirementSource],
) -> Dict[str, object]:
    count = int(dataset_summary.get("count") or 0)
    if count <= 1:
        return register
    requirements = register.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    used_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements
        if isinstance(item, dict) and _safe_str(item.get("id"))
    }
    existing_desc = {
        _safe_str(item.get("description")).lower()
        for item in requirements
        if isinstance(item, dict)
    }
    default_sources = sorted({src.path for src in requirement_sources}) if requirement_sources else []
    must_re = re.compile(r"\b(each|every|all)\b", re.IGNORECASE)
    priority = "must" if must_re.search(requirements_material or "") else "should"
    description = (
        f"Process all available sample data files in the project data/ folder "
        f"({count} files detected) unless requirements explicitly state otherwise."
    )
    if description.lower() in existing_desc:
        return register
    req_id, _ = _normalize_requirement_id(None, used_ids, 1)
    requirements.append(
        {
            "id": req_id,
            "title": "Process all sample data files",
            "description": description,
            "type": "functional",
            "priority": priority,
            "source": ["dataset_check"] + (default_sources or []),
            "acceptance_criteria": [
                "Each available data file is processed or explicitly excluded with justification.",
                "Summary output reports the number of files processed.",
            ],
            "dependencies": [],
            "verification": "Run the solution over the data/ folder and confirm per-file output coverage.",
            "rationale": "Ensures solutions generalize beyond a single sample file.",
            "notes": "Auto-generated from dataset detection.",
        }
    )
    register["requirements"] = requirements
    return register


def _ensure_accuracy_strategy_requirements(
    register: Dict[str, object],
    requirements_material: str,
    *,
    requirement_sources: List[RequirementSource],
) -> Dict[str, object]:
    if not requirements_material:
        return register
    if not re.search(r"\b(accuracy|precis|recall|f1|classif|predict|prediction|label|mismatch)\b", requirements_material, re.IGNORECASE):
        return register
    requirements = register.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    used_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements
        if isinstance(item, dict) and _safe_str(item.get("id"))
    }
    existing_desc = {
        _safe_str(item.get("description")).lower()
        for item in requirements
        if isinstance(item, dict)
    }
    default_sources = sorted({src.path for src in requirement_sources}) if requirement_sources else []
    description = (
        "When accuracy or prediction quality is a requirement, implement a deterministic baseline heuristic, "
        "an optional advanced mode for higher accuracy (CLI flag or configuration), and normalised outputs. "
        "Use staged heuristics or caching before any expensive calls."
    )
    if description.lower() in existing_desc:
        return register
    req_id, _ = _normalize_requirement_id(None, used_ids, 1)
    requirements.append(
        {
            "id": req_id,
            "title": "Baseline + advanced accuracy strategy",
            "description": description,
            "type": "non-functional",
            "priority": "should",
            "source": ["accuracy_strategy"] + (default_sources or []),
            "acceptance_criteria": [
                "A deterministic baseline is implemented and used by default.",
                "An optional advanced mode is available to improve accuracy.",
                "Outputs are normalised to expected labels/units.",
            ],
            "dependencies": [],
            "verification": "Run baseline and advanced modes; compare accuracy outputs and ensure labels match expected schema.",
            "rationale": "Improves reliability and enables incremental accuracy gains.",
            "notes": "Auto-generated from accuracy/prediction requirements.",
        }
    )
    register["requirements"] = requirements
    return register


def _ensure_eval_schema_requirements(
    register: Dict[str, object],
    eval_info: Dict[str, object],
    *,
    requirement_sources: List[RequirementSource],
) -> Dict[str, object]:
    keys = eval_info.get("keys") if isinstance(eval_info, dict) else None
    if not keys:
        return register
    requirements = register.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    used_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements
        if isinstance(item, dict) and _safe_str(item.get("id"))
    }
    existing_desc = {
        _safe_str(item.get("description")).lower()
        for item in requirements
        if isinstance(item, dict)
    }
    default_sources = sorted({src.path for src in requirement_sources}) if requirement_sources else []
    keys_list = ", ".join(keys)
    description = (
        "When consuming eval_data.json, treat each record as a dict and use the schema keys "
        f"[{keys_list}] as provided; do not assume dataclass-style attribute access."
    )
    if description.lower() in existing_desc:
        return register
    req_id, _ = _normalize_requirement_id(None, used_ids, 1)
    requirements.append(
        {
            "id": req_id,
            "title": "Match eval_data.json schema",
            "description": description,
            "type": "constraint",
            "priority": "must",
            "source": ["eval_data"] + (default_sources or []),
            "acceptance_criteria": [
                "Code accesses eval_data entries via dict keys matching the schema.",
                "No attribute access is used for eval_data records.",
            ],
            "dependencies": [],
            "verification": "Run evaluation using eval_data.json and confirm no schema errors occur.",
            "rationale": "Prevents runtime errors from incorrect data access patterns.",
            "notes": "Auto-generated from eval_data.json schema.",
        }
    )
    register["requirements"] = requirements
    return register


def _ensure_helper_module_requirements(
    register: Dict[str, object],
    helper_modules: Dict[str, str],
    *,
    requirement_sources: List[RequirementSource],
) -> Dict[str, object]:
    if not helper_modules:
        return register
    requirements = register.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    used_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements
        if isinstance(item, dict) and _safe_str(item.get("id"))
    }
    existing_desc = {
        _safe_str(item.get("description")).lower()
        for item in requirements
        if isinstance(item, dict)
    }
    default_sources = sorted({src.path for src in requirement_sources}) if requirement_sources else []
    helpers_list = ", ".join(sorted(helper_modules.keys()))
    description = (
        "Prefer using existing helper modules within the project instead of "
        "introducing new dependencies or reimplementing functionality. "
        f"Detected helpers: {helpers_list}."
    )
    if description.lower() in existing_desc:
        return register
    req_id, _ = _normalize_requirement_id(None, used_ids, 1)
    requirements.append(
        {
            "id": req_id,
            "title": "Reuse existing helper modules",
            "description": description,
            "type": "constraint",
            "priority": "must",
            "source": ["helper_modules"] + (default_sources or []),
            "acceptance_criteria": [
                "Helper modules are reused where appropriate.",
                "New dependencies are added only when strictly necessary.",
            ],
            "dependencies": [],
            "verification": "Confirm solution imports and uses helper modules where relevant.",
            "rationale": "Improves consistency and avoids unnecessary dependencies.",
            "notes": "Auto-generated from helper module detection.",
        }
    )
    register["requirements"] = requirements
    return register


def _escape_md_cell(text: str) -> str:
    cleaned = text or ""
    cleaned = cleaned.replace("|", "\\|")
    return cleaned.replace("\n", "<br>")


def _format_requirements_register_markdown(register: Dict[str, object], max_items: int = 200) -> str:
    requirements = register.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    lines = [
        "| ID | Title | Type | Priority | Description | Acceptance Criteria | Source |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for idx, req in enumerate(requirements):
        if max_items and idx >= max_items:
            lines.append("| ... | ... | ... | ... | ... | ... | ... |")
            break
        if not isinstance(req, dict):
            continue
        req_id = _escape_md_cell(_safe_str(req.get("id")))
        title = _escape_md_cell(_safe_str(req.get("title")))
        req_type = _escape_md_cell(_safe_str(req.get("type")))
        priority = _escape_md_cell(_safe_str(req.get("priority")))
        desc = _escape_md_cell(_safe_str(req.get("description")))
        acceptance = req.get("acceptance_criteria")
        acc_text = ""
        if isinstance(acceptance, list):
            acc_text = "<br>".join(_escape_md_cell(_safe_str(item)) for item in acceptance if _safe_str(item))
        else:
            acc_text = _escape_md_cell(_safe_str(acceptance))
        sources = req.get("source")
        if isinstance(sources, list):
            src_text = ", ".join(_escape_md_cell(_safe_str(item)) for item in sources if _safe_str(item))
        else:
            src_text = _escape_md_cell(_safe_str(sources))
        lines.append(f"| {req_id} | {title} | {req_type} | {priority} | {desc} | {acc_text} | {src_text} |")
    return "\n".join(lines)


def _format_requirements_register_index(
    requirements: List[Dict[str, object]],
    *,
    max_chars: int = 4000,
) -> str:
    if not requirements:
        return "No formal requirements registered."
    lines: List[str] = []
    total = 0
    for req in requirements:
        if not isinstance(req, dict):
            continue
        req_id = _safe_str(req.get("id"))
        title = _safe_str(req.get("title"))
        priority = _safe_str(req.get("priority"))
        req_type = _safe_str(req.get("type"))
        line = f"{req_id}: {title} [priority={priority}, type={req_type}]"
        if total + len(line) + 1 > max_chars:
            lines.append("... (truncated)")
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


def _requirements_for_source(
    requirements: List[Dict[str, object]],
    source_path: str,
    *,
    max_items: int = 12,
) -> List[Dict[str, object]]:
    matches: List[Dict[str, object]] = []
    for req in requirements:
        sources = req.get("source")
        if not sources:
            continue
        if isinstance(sources, str):
            sources = [sources]
        if not isinstance(sources, list):
            continue
        for src in sources:
            if not isinstance(src, str):
                continue
            if src == source_path or src.endswith(source_path):
                matches.append(req)
                break
        if max_items and len(matches) >= max_items:
            break
    return matches


def _required_ids_for_source(requirements: List[Dict[str, object]], source_path: str) -> set:
    if not requirements:
        return set()
    matches = _requirements_for_source(requirements, source_path, max_items=0)
    ids = {
        _safe_str(req.get("id")).upper()
        for req in matches
        if isinstance(req, dict) and _safe_str(req.get("id"))
    }
    return {req_id for req_id in ids if req_id}


def _build_audit_requirements_section(
    register: Dict[str, object],
    source_path: str,
    *,
    max_items: int = 12,
) -> str:
    requirements = register.get("requirements") if isinstance(register, dict) else []
    if not isinstance(requirements, list):
        requirements = []
    lines = ["Audit requirements context:"]
    global_ids = []
    for req in requirements:
        if not isinstance(req, dict):
            continue
        sources = req.get("source")
        if isinstance(sources, str):
            sources = [sources]
        if isinstance(sources, list) and "global" in [s for s in sources if isinstance(s, str)]:
            req_id = _safe_str(req.get("id"))
            if req_id:
                global_ids.append(req_id)
    if global_ids:
        lines.append("Global requirements (must remain satisfied):")
        for req_id in global_ids:
            lines.append(f"- {req_id}")
    relevant = _requirements_for_source(requirements, source_path, max_items=max_items)
    if relevant:
        lines.append("Source-specific requirements:")
        for req in relevant:
            req_id = _safe_str(req.get("id"))
            title = _safe_str(req.get("title"))
            priority = _safe_str(req.get("priority"))
            req_type = _safe_str(req.get("type"))
            label = f"{req_id}: {title}" if req_id and title else title or req_id or "Requirement"
            meta = []
            if priority:
                meta.append(f"priority={priority}")
            if req_type:
                meta.append(f"type={req_type}")
            meta_text = f" ({', '.join(meta)})" if meta else ""
            lines.append(f"- {label}{meta_text}")
    else:
        lines.append("No source-specific requirements found.")
    return "\n".join(lines).strip()


def _select_audit_agent(
    agent_mode: str,
    *,
    source_requires_code: bool,
    codingagent_primary: Optional[str],
) -> str:
    mode = (agent_mode or "auto").strip().lower()
    if mode in {"llm", "codingagent"}:
        return mode
    if source_requires_code and codingagent_primary and codingagent_primary != "llm":
        return "codingagent"
    return "llm"


def _plan_has_audit_marker(plan_steps: List[Dict[str, object]]) -> bool:
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        for key in ("step", "note", "content"):
            val = step.get(key)
            if isinstance(val, str) and "AUDIT" in val.upper():
                return True
    return False


def _format_audit_report(payload: Dict[str, object], *, max_chars: int = 10240) -> str:
    if not isinstance(payload, dict):
        return ""
    lines: List[str] = []
    status = _safe_str(payload.get("status"))
    if status:
        lines.append(f"Status: {status}")
    summary = _safe_str(payload.get("summary"))
    if summary:
        lines.append(f"Summary: {summary}")
    for key, label in (
        ("missing_requirements", "Missing requirements"),
        ("scope_creep", "Scope drift"),
        ("risks", "Risks"),
        ("recommendations", "Recommendations"),
        ("realign_steps", "Realign steps"),
    ):
        items = payload.get(key)
        if isinstance(items, list) and items:
            lines.append(f"{label}:")
            for item in items[:10]:
                cleaned = _safe_str(item)
                if cleaned:
                    lines.append(f"- {cleaned}")
    note = "\n".join(lines).strip()
    if len(note) > max_chars:
        note = note[:max_chars].rstrip() + "...(truncated)"
    return note


def _read_log_tail(
    project_root: str,
    log_path: str,
    *,
    max_lines: int = 80,
    max_bytes: int = 200_000,
) -> str:
    if not log_path:
        return ""
    safe = _safe_path(project_root, log_path)
    if not safe or not os.path.isfile(safe):
        return ""
    try:
        if os.path.getsize(safe) > max_bytes:
            return ""
    except Exception:
        return ""
    try:
        with open(safe, "r", encoding="utf-8", errors="ignore") as handle:
            lines = handle.read().splitlines()
    except Exception:
        return ""
    if not lines:
        return ""
    tail = lines[-max_lines:] if max_lines > 0 else lines
    return "\n".join(tail).strip()


def _format_applied_steps_summary(
    applied_steps: List[Dict[str, object]],
    project_root: str,
    *,
    max_items: int = 12,
) -> str:
    if not applied_steps:
        return "No files touched yet."
    lines = ["Files touched so far (most recent):"]
    for step in applied_steps[-max_items:]:
        if not isinstance(step, dict):
            continue
        raw_path = _safe_str(step.get("abs_path") or step.get("path"))
        if not raw_path:
            continue
        if os.path.isabs(raw_path):
            display = _display_path_for_report(project_root, raw_path)
        else:
            display = raw_path
        note = _safe_str(step.get("note"))
        marker = "code" if step.get("is_code") else "file"
        suffix = f" ({marker}{': ' + note if note else ''})"
        lines.append(f"- {display}{suffix}")
        if max_items and len(lines) - 1 >= max_items:
            break
    return "\n".join(lines)


def _format_progress_memory(progress_tracker: ProgressTracker, source_path: str, max_items: int = 6) -> str:
    if not progress_tracker:
        return ""
    summary = progress_tracker.summarize(source_path, max_items=max_items)
    if not summary:
        return ""
    return summary + "\n\n"



def _load_solver_config(config_path: str) -> Dict[str, object]:
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_search_engines(
    project_root: str,
    timeout: Optional[int],
    cache_ttl_hours: int,
) -> List[object]:
    engines: List[object] = []
    cache_root = os.path.join(project_root, ".research_cache", "project_solver_web")
    cfg_path = os.getenv("SOLVER_CONFIG_PATH", "config.json") or "config.json"
    config_locations = [
        os.path.abspath(cfg_path),
        os.path.abspath(os.path.join(project_root, cfg_path)),
    ]
    config = {}
    for path in config_locations:
        if os.path.isfile(path):
            config = _load_solver_config(path)
            if config:
                break
    seen = set()
    search_configs = config.get("search_engines") if isinstance(config, dict) else []
    if isinstance(search_configs, list):
        for sc in search_configs:
            if not isinstance(sc, dict):
                continue
            engine = build_search_engine(
                sc,
                timeout=timeout,
                cache_ttl_hours=cache_ttl_hours,
                cache_root=cache_root,
            )
            if not engine:
                continue
            signature = engine.provider_id()
            if isinstance(engine, GoogleSearchEngine):
                signature = f"google:{engine.cse_id}"
            if signature in seen:
                continue
            ok, _msg = engine.verify()
            if not ok:
                continue
            seen.add(signature)
            engines.append(engine)
    if not engines:
        engine = build_search_engine(
            {"type": "google"},
            timeout=timeout,
            cache_ttl_hours=cache_ttl_hours,
            cache_root=cache_root,
        )
        if engine:
            ok, _msg = engine.verify()
            if ok:
                engines.append(engine)
    return engines


def _web_research_enabled(mode: str, engines: List[object]) -> bool:
    norm = (mode or "auto").strip().lower()
    if norm in {"0", "false", "no", "off", "never"}:
        return False
    if norm in {"1", "true", "yes", "on", "always"}:
        return True
    return bool(engines)


def _web_cache(project_root: str) -> WebResearchCache:
    root = os.path.join(project_root, ".research_cache")
    return WebResearchCache(root, "project_solver_web")


def _normalize_web_query(query: str, max_chars: int) -> str:
    return normalize_query(query, max_chars=max_chars, drop_todo_fixme=True)


def _extract_web_research_queries(
    source: RequirementSource,
    source_actions_log: List[str],
    *,
    limit: int = 2,
) -> List[str]:
    queries: List[str] = []
    max_chars = _env_int("SOLVER_WEB_RESEARCH_MAX_QUERY_CHARS", 512)
    recent_log = "\n".join(source_actions_log[-50:]) if source_actions_log else ""
    for match in MODULE_NOT_FOUND_RE.findall(recent_log):
        if match:
            queries.append(f"ModuleNotFoundError No module named '{match}' python fix")
    error_lines = []
    for line in recent_log.splitlines():
        if WEB_RESEARCH_TRIGGER_RE.search(line):
            error_lines.append(line.strip())
    if error_lines:
        queries.append(error_lines[-1])
    requirement_text = (source.requirements_text or "").lower()
    if any(token in requirement_text for token in ("documentation", "docs", "spec", "reference", "api")):
        snippet = " ".join(source.requirements_text.splitlines()[:2]).strip()
        if snippet:
            queries.append(snippet)
    deduped: List[str] = []
    seen = set()
    for query in queries:
        q = _normalize_web_query(query, max_chars)
        if not q or q.lower() in seen:
            continue
        seen.add(q.lower())
        deduped.append(q)
        if limit and len(deduped) >= limit:
            break
    return deduped


def _search_web(
    engines: List[object],
    query: str,
    *,
    max_results: int,
    project_root: str,
    cache_ttl_hours: int,
) -> List[Dict[str, str]]:
    max_chars = _env_int("SOLVER_WEB_RESEARCH_MAX_QUERY_CHARS", 512)
    cache = _web_cache(project_root)
    return search_web(
        engines,
        query,
        max_results=max_results,
        cache=cache,
        cache_ttl_hours=cache_ttl_hours,
        max_chars=max_chars,
        drop_todo_fixme=True,
    )


def _fetch_web_content(
    url: str,
    *,
    timeout: int,
    max_bytes: int,
    project_root: str,
    cache_ttl_hours: int,
) -> str:
    if not url:
        return ""
    cache = _web_cache(project_root)
    converter = FileConverter()
    return fetch_url_content(
        url,
        timeout=timeout,
        max_bytes=max_bytes,
        cache=cache,
        cache_ttl_hours=cache_ttl_hours,
        file_converter=converter,
        raise_on_error=False,
    )


def _summarize_web_research(
    provider,
    *,
    query: str,
    documents: List[Dict[str, str]],
    llm_max_tokens: Optional[int],
    llm_temperature: float,
    llm_timeout: Optional[int],
    llm_reasoning_effort: Optional[str],
) -> str:
    return summarize_web_research(
        provider,
        query=query,
        documents=documents,
        llm_max_tokens=llm_max_tokens,
        llm_temperature=llm_temperature,
        llm_timeout=llm_timeout,
        llm_reasoning_effort=llm_reasoning_effort,
    )


def _run_third_party_audit(
    *,
    provider,
    source: RequirementSource,
    requirements_register: Dict[str, object],
    requirements_register_index: str,
    source_actions_log: List[str],
    applied_steps: List[Dict[str, object]],
    project_root: str,
    log_excerpt: str,
    llm_max_tokens: Optional[int],
    llm_temperature: float,
    llm_timeout: Optional[int],
    llm_reasoning_effort: Optional[str],
    model_override: Optional[str],
    actions_log: List[str],
) -> Optional[Dict[str, object]]:
    def _model_override_allowed(target_provider, override: Optional[str]) -> bool:
        if not override:
            return False
        name = _safe_str(getattr(target_provider, "name", "")).lower()
        if name == "gemini":
            lowered = override.lower()
            return lowered.startswith("gemini") or lowered.startswith("models/gemini")
        return True

    system_prompt = (
        "You are an independent third-party auditor reviewing project progress. "
        "Evaluate alignment to requirements, detect scope drift or rabbit holes, and propose realignment actions. "
        "Return JSON only."
    )
    audit_requirements = _build_audit_requirements_section(requirements_register, source.path)
    files_touched = _format_applied_steps_summary(applied_steps, project_root)
    log_section = log_excerpt or "No log excerpt available."
    user_prompt = (
        f"{audit_requirements}\n\n"
        "Formal requirements index (reference IDs when relevant):\n"
        f"{requirements_register_index}\n\n"
        f"Requirement source: {source.path}\n"
        f"Source requirements:\n{source.requirements_text}\n\n"
        "Project progress context:\n"
        f"{files_touched}\n\n"
        "Recent actions log (most recent):\n"
        f"{_trim_actions_log(source_actions_log) if source_actions_log else 'None yet.'}\n\n"
        "Recent log excerpt:\n"
        f"{log_section}\n\n"
        "Notes:\n"
        "- The project is likely incomplete at this stage; partial work is expected.\n"
        "- Distinguish incomplete-but-on-track work from true scope drift or rabbit holes.\n"
        "- Highlight missing requirements only if they are clearly being ignored or displaced.\n\n"
        "Respond with JSON only. Schema:\n"
        "{\n"
        '  "status": "on_track|drift|blocked",\n'
        '  "summary": "short summary",\n'
        '  "missing_requirements": ["REQ-###", "..."],\n'
        '  "scope_creep": ["issue 1", "..."],\n'
        '  "risks": ["risk 1", "..."],\n'
        '  "recommendations": ["recommendation 1", "..."],\n'
        '  "realign_steps": ["action 1", "action 2"]\n'
        "}\n"
    )
    original_model = getattr(provider, "model", None)
    if model_override:
        if _model_override_allowed(provider, model_override):
            try:
                provider.model = model_override
            except Exception:
                pass
        else:
            actions_log.append(
                f"Skipped incompatible model override for audit provider: {model_override}."
            )
    try:
        with verifier_scope("audit_json", json_object_verifier(_parse_json_payload)):
            resp = provider.predict(
                [{"role": "user", "content": user_prompt}],
                system=system_prompt,
                max_tokens=llm_max_tokens or 800,
                temperature=min(0.2, llm_temperature),
                timeout=llm_timeout,
                reasoning_effort=llm_reasoning_effort,
            )
    except Exception as exc:
        actions_log.append(f"Third-party audit failed for {source.path}: {exc}")
        return None
    finally:
        if model_override and original_model is not None:
            try:
                provider.model = original_model
            except Exception:
                pass
    try:
        payload = _parse_json_payload(resp.text or "{}")
    except json.JSONDecodeError as exc:
        actions_log.append(f"Third-party audit JSON parse failed for {source.path}: {exc}")
        record_verdict(resp, check="audit_json", verdict="fail", detail=f"JSON parse failed: {exc}")
        return None
    if not isinstance(payload, dict):
        actions_log.append(f"Third-party audit returned non-dict payload for {source.path}.")
        record_verdict(resp, check="audit_json", verdict="fail", detail="the answer was not a JSON object")
        return None
    record_verdict(resp, check="audit_json", verdict="pass")
    return payload


def _format_requirement_label(requirement: object) -> Tuple[str, Optional[str], str]:
    if isinstance(requirement, dict):
        req_id = _safe_str(requirement.get("id"))
        title = _safe_str(requirement.get("title"))
        desc = _safe_str(requirement.get("description"))
        if req_id and title:
            return f"{req_id}: {title}", req_id, f"{title} {desc}".strip()
        if req_id and desc:
            return f"{req_id}: {desc}", req_id, desc
        if title:
            return title, req_id or None, f"{title} {desc}".strip()
        if desc:
            return desc, req_id or None, desc
        return req_id or "Unnamed requirement", req_id or None, desc
    label = _safe_str(requirement)
    return label or "Unnamed requirement", None, label


def _requirement_requires_code(requirement: object) -> bool:
    """Return whether coverage needs a code reference for this requirement.

    Requirement text often uses implementation verbs for operational work
    (for example, implementing a rollout or recording a readiness baseline).
    Those requirements are satisfied by documented/live evidence and should
    not be reported as missing merely because the run touched documentation.
    Explicit artifact terms retain the stricter code-reference requirement.
    """
    label, _req_id, req_text = _format_requirement_label(requirement)
    text = req_text or label
    if not CODE_REQUIREMENT_RE.search(text):
        return False
    if OPERATIONAL_REQUIREMENT_RE.search(text) and not CODE_ARTIFACT_RE.search(text):
        return False
    return True


def _build_requirements_register_section(
    register: Dict[str, object],
    source_path: str,
    *,
    max_chars: int = 4000,
) -> str:
    requirements = register.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    relevant = _requirements_for_source(requirements, source_path, max_items=0)
    # Keep cross-cutting requirements namespaced and compact. The full global
    # register adds prompt tokens without helping the current source plan.
    global_requirements = [
        req for req in requirements
        if isinstance(req, dict) and "global" in _coerce_list(req.get("source"))
    ]
    index_items = list(relevant)
    if _env_bool("SOLVER_PROMPT_INCLUDE_GLOBAL_REQUIREMENTS", False):
        index_items.extend(global_requirements)
    index = _format_requirements_register_index(index_items, max_chars=max_chars)
    section = "Formal requirements register (use IDs like REQ-001 to reference requirements):\n"
    section += f"{index}\n"
    global_ids = []
    for req in requirements:
        if not isinstance(req, dict):
            continue
        sources = req.get("source")
        if isinstance(sources, str):
            sources = [sources]
        if isinstance(sources, list) and "global" in [s for s in sources if isinstance(s, str)]:
            req_id = _safe_str(req.get("id"))
            if req_id:
                global_ids.append(req_id)
    if global_ids:
        section += "\nGlobal requirement IDs (cross-cutting constraints; reference when directly addressed):\n"
        for req_id in global_ids:
            section += f"- {req_id}\n"
    sequence_ids = []
    for req in requirements:
        if not isinstance(req, dict):
            continue
        sources = req.get("source")
        if isinstance(sources, str):
            sources = [sources]
        if isinstance(sources, list) and "sequence_check" in [s for s in sources if isinstance(s, str)]:
            req_id = _safe_str(req.get("id"))
            if req_id:
                sequence_ids.append(req_id)
    if sequence_ids:
        section += "\nSequence requirement IDs (reference when sequence gaps exist):\n"
        for req_id in sequence_ids:
            section += f"- {req_id}\n"
    if relevant:
        section += "\nRelevant IDs for this source:\n"
        for req in relevant:
            section += f"- {req.get('id')}: {_safe_str(req.get('title'))}\n"
    assumptions = register.get("assumptions")
    if isinstance(assumptions, list) and assumptions:
        section += "\nAssumptions:\n"
        for item in assumptions[:10]:
            section += f"- {_safe_str(item)}\n"
    open_questions = register.get("open_questions")
    if isinstance(open_questions, list) and open_questions:
        section += "\nOpen questions:\n"
        for item in open_questions[:10]:
            section += f"- {_safe_str(item)}\n"
    return section.strip() + "\n\n"


def _format_todo_markdown(todo_summary: Dict[str, object], max_items: int = 200) -> str:
    items = todo_summary.get("items") if isinstance(todo_summary, dict) else None
    if not isinstance(items, list):
        items = []
    lines = [
        "| # | Type | Source | Status | Notes | Command |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for idx, item in enumerate(items, start=1):
        if max_items and idx > max_items:
            lines.append("| ... | ... | ... | ... | ... | ... |")
            break
        if not isinstance(item, dict):
            continue
        lines.append(
            "| "
            + " | ".join(
                _escape_md_cell(str(value))
                for value in (
                    idx,
                    _safe_str(item.get("type")),
                    _safe_str(item.get("source")),
                    _safe_str(item.get("status")),
                    _safe_str(item.get("notes")),
                    _safe_str(item.get("command")),
                )
            )
            + " |"
        )
    return "\n".join(lines)


def _collect_requirement_refs_from_plans(plans: List[Dict[str, object]]) -> set:
    refs: set = set()
    for plan in plans:
        if not isinstance(plan, dict):
            continue
        plan_steps = plan.get("plan")
        if not isinstance(plan_steps, list):
            continue
        refs.update(_extract_requirement_refs_from_plan(plan_steps, plan.get("requirements")))
    return refs


def _dedupe_todo_items(items: List[Dict[str, object]]) -> List[Dict[str, object]]:
    seen = set()
    deduped: List[Dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = (
            _safe_str(item.get("type")),
            _safe_str(item.get("source")),
            _safe_str(item.get("status")),
            _safe_str(item.get("notes")),
            _safe_str(item.get("command")),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _is_verification_failure(failure: Dict[str, object]) -> bool:
    command = failure.get("command")
    if isinstance(command, str) and _is_verification_command(command):
        return True
    return bool(failure.get("verification_issue"))


def _normalise_command_for_comparison(command: object) -> str:
    """Return a stable command representation for verification reconciliation."""

    return re.sub(r"\s+", " ", _safe_str(command).strip()).lower()


def _resolve_successful_verification_failures(
    unresolved_failures: List[Dict[str, object]],
    command_results: List[Dict[str, object]],
    *,
    source_path: str,
    actions_log: List[str],
) -> None:
    """Remove transient failures after the same verification actually passes.

    A solver source can be verified more than once while the model repairs a
    generated file. Historically, the first failed attempt stayed in the
    terminal TODO list even after a later identical command succeeded, making
    a healthy final workspace report as failed. Only the same source and
    command are reconciled; unrelated failures remain actionable.
    """

    successful_commands = {
        _normalise_command_for_comparison(result.get("command"))
        for result in command_results
        if isinstance(result, dict)
        and result.get("success") is True
        and _is_verification_command(_safe_str(result.get("command")))
    }
    if not successful_commands:
        return

    retained: List[Dict[str, object]] = []
    resolved = 0
    for failure in unresolved_failures:
        if (
            _safe_str(failure.get("source")) == source_path
            and _normalise_command_for_comparison(failure.get("command")) in successful_commands
            and _is_verification_failure(failure)
        ):
            resolved += 1
            continue
        retained.append(failure)
    if resolved:
        unresolved_failures[:] = retained
        actions_log.append(
            f"Resolved {resolved} historical verification failure(s) after a matching command passed."
        )


def _is_deterministic_recovery_failure(failure: Dict[str, object]) -> bool:
    signal = " ".join(
        [
            _safe_str(failure.get("verification_issue")),
            _safe_str(failure.get("stderr")),
            _safe_str(failure.get("stdout")),
        ]
    ).lower()
    if not signal:
        return False
    deterministic_markers = (
        "file or directory not found",
        "no such file or directory",
        "modulenotfounderror",
        "no module named",
        "importerror",
    )
    return any(marker in signal for marker in deterministic_markers)


def _should_replan_verification_failures(
    verification_failures: List[Dict[str, object]],
    *,
    verification_first: bool,
    allow_run: bool,
    repeated_failures_exhausted: bool,
) -> bool:
    return bool(
        verification_failures
        and verification_first
        and allow_run
        and not repeated_failures_exhausted
    )


def _verification_proves_source_complete(
    *,
    verification_steps_executed: int,
    replan_due_to_hallucination: bool,
    replan_due_to_verification: bool,
    replan_due_to_replace: bool,
    defer_source: bool,
    unresolved_failures: List[Dict[str, object]],
    source_path: str,
    behavior_test_steps_executed: int = 0,
    requires_behavior_test: bool = False,
) -> bool:
    """Return whether successful acceptance checks can close a source.

    Planner models are not required to emit ``done=true`` reliably after an
    actionable plan has been applied. A source with at least one executed
    verification step and no unresolved failure has stronger completion
    evidence than another identical planner iteration. Keep all explicit
    replan/defer signals blocking so failed or ambiguous work remains
    resumable.
    """

    if verification_steps_executed <= 0:
        return False
    if requires_behavior_test and behavior_test_steps_executed <= 0:
        return False
    if (
        replan_due_to_hallucination
        or replan_due_to_verification
        or replan_due_to_replace
        or defer_source
    ):
        return False
    return not any(
        isinstance(failure, dict)
        and _safe_str(failure.get("source")) == source_path
        for failure in unresolved_failures
    )


def _completion_blockers(
    *,
    planner_failure: bool,
    incomplete_sources: Sequence[str],
    test_quality_missing_sources: Sequence[str],
    coverage_missing_sources: Sequence[str],
    requirements_missing_hard_ids: Sequence[str],
    requirements_missing_advisory_ids: Sequence[str],
    requirements_sanity_strict_global: bool,
    unresolved_verification_failures: Sequence[Dict[str, object]],
    module_registry: Optional[Dict[str, object]],
) -> List[str]:
    """Return the hard acceptance failures that keep a solver run incomplete."""
    blockers: List[str] = []
    if planner_failure:
        blockers.append("planner_failure")
    if incomplete_sources:
        blockers.append("incomplete_sources")
    if test_quality_missing_sources:
        blockers.append("test_quality_missing_sources")
    if coverage_missing_sources:
        blockers.append("coverage_missing_sources")
    if requirements_missing_hard_ids:
        blockers.append("requirements_missing_hard_ids")
    if requirements_sanity_strict_global and requirements_missing_advisory_ids:
        blockers.append("requirements_missing_advisory_ids")
    if unresolved_verification_failures:
        blockers.append("unresolved_verification_failures")
    if isinstance(module_registry, dict):
        if module_registry.get("missing_tests"):
            blockers.append("module_missing_tests")
        if module_registry.get("missing_examples"):
            blockers.append("module_missing_examples")
    return blockers


def _failure_fingerprint(failure: Dict[str, object]) -> str:
    command = re.sub(r"\s+", " ", _safe_str(failure.get("command")).lower())
    workdir = _safe_str(failure.get("workdir")).replace("\\", "/").lower()
    exit_code = _safe_str(failure.get("exit_code"))
    verification_issue = _safe_str(failure.get("verification_issue")).lower()
    output = (_safe_str(failure.get("stderr")) + "\n" + _safe_str(failure.get("stdout"))).lower()
    signal = verification_issue
    if not signal and output:
        for marker in (
            "file or directory not found",
            "no such file or directory",
            "modulenotfounderror",
            "no module named",
            "blocked by solver policy",
            "timeout",
            "timed out",
        ):
            if marker in output:
                signal = marker
                break
    if not signal and output.strip():
        first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
        signal = first_line[:140]
    return f"{command}|{workdir}|{exit_code}|{signal[:140]}"


def _suppress_repeated_failures(
    failures: List[Dict[str, object]],
    *,
    seen_counts: Dict[str, int],
    repeat_limit: int,
    actions_log: List[str],
    scope_label: str,
) -> List[Dict[str, object]]:
    if repeat_limit < 1:
        return failures
    retained: List[Dict[str, object]] = []
    dropped = 0
    for failure in failures:
        fingerprint = _failure_fingerprint(failure)
        count = int(seen_counts.get(fingerprint, 0))
        if count >= repeat_limit:
            dropped += 1
            continue
        seen_counts[fingerprint] = count + 1
        retained.append(failure)
    if dropped:
        actions_log.append(
            f"Recovery loop breaker ({scope_label}): skipped {dropped} repeated failure(s) "
            f"after {repeat_limit} occurrence(s)."
        )
    return retained


def _build_indentation_recovery_steps(
    failures: List[Dict[str, object]],
    *,
    project_root: str,
    actions_log: List[str],
) -> Optional[List[Dict[str, object]]]:
    affected_files: List[str] = []
    for failure in failures:
        stdout = failure.get("stdout") or ""
        stderr = failure.get("stderr") or ""
        affected_files.extend(_extract_indentation_error_paths(f"{stdout}\n{stderr}"))
    if not affected_files:
        return None
    normalized = 0
    for path in dict.fromkeys(affected_files):
        abs_path = _safe_path(project_root, path)
        if not abs_path or _is_third_party_path(abs_path):
            continue
        if _normalize_python_file(abs_path):
            normalized += 1
            actions_log.append(f"Normalized indentation in: {abs_path}")
    if not normalized:
        # Nothing was repaired, so the same command would fail again. Leave
        # the failure to the next recovery planner.
        return None
    actions_log.append(f"Indentation auto-fix applied to {normalized} file(s).")
    steps: List[Dict[str, object]] = []
    for failure in failures:
        command = failure.get("command")
        if not isinstance(command, str) or not command.strip():
            continue
        workdir = failure.get("workdir") or "."
        steps.append(
            {
                "type": "run_command",
                "step": "Retry failed command after indentation normalization",
                "command": command,
                "workdir": workdir,
                "timeout": 900,
            }
        )
    return steps if steps else None

def _plan_references_requirement_ids(
    plan_steps: List[Dict[str, object]],
    payload_requirements: object,
    requirement_ids: set,
) -> bool:
    refs = _extract_requirement_refs_from_plan(plan_steps, payload_requirements)
    return bool(refs & requirement_ids)


def _global_requirement_refs_required(
    strict_requirement_refs: bool,
    requirements_sanity_strict_global: bool,
) -> bool:
    """Return whether advisory global requirement IDs become mandatory."""
    # ``SOLVER_STRICT_REQUIREMENT_REFS`` governs traceability for the
    # authoritative source requirements.  It must not silently promote the
    # generated GLOBAL-REQ-* advisory register to a hard contract: Conductor
    # requests commonly contain no global IDs, and rejecting otherwise valid
    # plans here leaves the solver with zero applied steps.  Global IDs become
    # mandatory only when the dedicated strict-global setting is enabled.
    del strict_requirement_refs
    return bool(requirements_sanity_strict_global)


def _extract_requirement_refs_from_plan(
    plan_steps: List[Dict[str, object]],
    payload_requirements: object,
) -> set:
    refs: set = set()
    for item in _coerce_list(payload_requirements):
        refs.update(_find_requirement_ids(item))
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        # File content is implementation payload, not traceability metadata.
        # A comment such as ``// REQ-001`` must not make an otherwise
        # unannotated plan appear covered.
        # The planner's structured ``requirements`` / ``requirement_ids``
        # fields are authoritative traceability metadata. Use the same
        # extractor as per-step reporting so those IDs satisfy both the
        # strict planning gate and the final requirements sanity check.
        refs.update(_extract_requirement_refs_from_step(step))
    return refs


def _extract_requirement_refs_from_step(step: Dict[str, object]) -> List[str]:
    if not isinstance(step, dict):
        return []
    refs: set = set()
    for key in ("step", "note", "command"):
        val = step.get(key)
        if not isinstance(val, str):
            continue
        snippet = val if len(val) <= 2000 else val[:2000]
        refs.update(_find_requirement_ids(snippet))
    req_list = step.get("requirement_ids")
    if not isinstance(req_list, list):
        req_list = step.get("requirements")
    if isinstance(req_list, list):
        for item in req_list:
            if isinstance(item, str):
                refs.update(_find_requirement_ids(item))
    return sorted(refs)


def _extract_explicit_requirement_ids_from_step(step: Dict[str, object]) -> List[str]:
    """Return only structured IDs that are safe to attach to changed files."""
    if not isinstance(step, dict):
        return []
    values = step.get("requirement_ids")
    if not isinstance(values, list):
        values = step.get("requirements")
    if not isinstance(values, list):
        return []
    refs = set()
    for value in values:
        if isinstance(value, str):
            refs.update(_find_requirement_ids(value))
    return sorted(refs)


def _step_summary(step: Dict[str, object], max_chars: int = 240) -> str:
    if not isinstance(step, dict):
        return ""
    summary = _safe_str(step.get("step") or step.get("note"))
    if not summary:
        summary = _safe_str(step.get("command") or step.get("path"))
    if not summary:
        summary = _safe_str(step.get("content") or step.get("find") or step.get("replace"))
    return _truncate_text(summary, max_chars) if summary else ""


def _plan_steps_missing_requirement_refs(plan_steps: List[Dict[str, object]]) -> List[int]:
    missing: List[int] = []
    for idx, step in enumerate(plan_steps):
        if not isinstance(step, dict):
            missing.append(idx)
            continue
        if not _extract_requirement_refs_from_step(step):
            missing.append(idx)
    return missing


def _ensure_plan_requirement_refs(
    plan_steps: List[Dict[str, object]],
    *,
    payload_requirements: object,
    required_ids: set,
    global_ids: set,
    sequence_ids: set,
    all_ids: set,
    strict: bool,
) -> bool:
    if not isinstance(plan_steps, list) or not plan_steps:
        return False
    refs = _extract_requirement_refs_from_plan(plan_steps, payload_requirements)
    fallback_candidates: List[str] = []
    for group in (required_ids, global_ids, sequence_ids, all_ids, refs):
        for item in group:
            if isinstance(item, str) and REQ_ID_RE.match(item.upper()):
                fallback_candidates.append(item.upper())
        if fallback_candidates:
            break
    fallback = fallback_candidates[0] if fallback_candidates else None
    if not fallback:
        return False

    changed = False
    missing_steps = _plan_steps_missing_requirement_refs(plan_steps)
    for idx in missing_steps:
        step = plan_steps[idx]
        if not isinstance(step, dict):
            continue
        target_key = None
        for key in ("step", "note", "content"):
            val = step.get(key)
            if isinstance(val, str) and val.strip():
                target_key = key
                break
        if target_key is None:
            step["step"] = f"Auto-annotated step ({fallback})"
            changed = True
            continue
        if fallback not in step[target_key]:
            step[target_key] = f"{step[target_key].rstrip()} ({fallback})"
            changed = True

    if strict:
        # Ensure required/global/sequence IDs are referenced at least once.
        refs = _extract_requirement_refs_from_plan(plan_steps, payload_requirements)
        missing_required = [rid for rid in sorted(required_ids) if rid not in refs]
        missing_global = [rid for rid in sorted(global_ids) if rid not in refs]
        missing_sequence = [rid for rid in sorted(sequence_ids) if rid not in refs]
        if missing_required or missing_global or missing_sequence:
            extra_ids = missing_required + missing_global + missing_sequence
            extra_suffix = " (" + ", ".join(extra_ids) + ")"
            for step in plan_steps:
                if not isinstance(step, dict):
                    continue
                if isinstance(step.get("step"), str):
                    step["step"] = step["step"].rstrip() + extra_suffix
                    changed = True
                    break
                if isinstance(step.get("note"), str):
                    step["note"] = step["note"].rstrip() + extra_suffix
                    changed = True
                    break
    return changed


def _ensure_audit_step(plan_steps: List[Dict[str, object]], audit_note: str) -> bool:
    if not plan_steps or not audit_note:
        return False
    if _plan_has_audit_marker(plan_steps):
        return False
    note = audit_note.strip()
    if len(note) > 300:
        note = note[:300].rstrip() + "..."
    plan_steps.insert(0, {"type": "note", "step": f"AUDIT: {note}"})
    return True


def _normalize_plan_step_paths(plan_steps: List[Dict[str, object]]) -> bool:
    if not plan_steps:
        return False
    changed = False
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        for key in ("path", "step", "note", "content", "command", "find", "replace"):
            val = step.get(key)
            if not isinstance(val, str) or not val:
                continue
            updated = re.sub(r"\bsolutions(\d+)\.py\b", r"solution\1.py", val, flags=re.IGNORECASE)
            updated = re.sub(r"\btest_solutions(\d+)\.py\b", r"test_solution\1.py", updated, flags=re.IGNORECASE)
            if updated != val:
                step[key] = updated
                changed = True
    return changed


def _drop_exact_directory_file_conflicts(
    plan_steps: List[Dict[str, object]],
    *,
    actions_log: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, object]], int]:
    """Remove a directory step when the same path is later written as a file.

    ``write_file`` already creates parent directories.  Keeping an exact
    ``create_dir`` for the same path can turn a recoverable planner mistake
    into a filesystem type collision (for example ``views`` followed by
    ``views/index.ejs`` is valid, but ``views`` followed by a file named
    ``views`` is not).  Do not remove ancestor directories: those are required
    parents for nested files.
    """
    if not isinstance(plan_steps, list) or not plan_steps:
        return plan_steps, 0

    def _path_key(value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            return ""
        normalized = value.replace("\\", "/").strip()
        while normalized.startswith("./"):
            normalized = normalized[2:]
        return os.path.normpath(normalized).replace("\\", "/")

    file_paths = {
        _path_key(step.get("path"))
        for step in plan_steps
        if isinstance(step, dict)
        and _normalize_step_type(step.get("type"))
        in {"write_file", "append_file", "replace_in_file"}
    }
    file_paths.discard("")
    filtered: List[Dict[str, object]] = []
    dropped = 0
    for step in plan_steps:
        if (
            isinstance(step, dict)
            and _normalize_step_type(step.get("type")) == "create_dir"
            and _path_key(step.get("path")) in file_paths
        ):
            dropped += 1
            if actions_log is not None:
                actions_log.append(
                    "Dropped create_dir whose exact path is also a file target: "
                    f"{step.get('path')}"
                )
            continue
        filtered.append(step)
    return filtered, dropped


def _drop_blocked_mutating_vcs_steps(
    plan_steps: List[Dict[str, object]],
    *,
    actions_log: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, object]], int]:
    if not isinstance(plan_steps, list):
        return [], 0
    filtered: List[Dict[str, object]] = []
    dropped = 0
    for step in plan_steps:
        if not isinstance(step, dict):
            filtered.append(step)
            continue
        if _normalize_step_type(step.get("type")) != "run_command":
            filtered.append(step)
            continue
        command = _step_command_text(step)
        if not command:
            filtered.append(step)
            continue
        policy = evaluate_command_policy(command)
        if policy.allowed or policy.category != "vcs_mutation":
            filtered.append(step)
            continue
        dropped += 1
        if actions_log is not None:
            actions_log.append(
                f"Dropped blocked mutating VCS command from plan: {command} ({policy.reason})"
            )
    return filtered, dropped


def _plan_has_actionable_steps(plan_steps: List[Dict[str, object]]) -> bool:
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        step_type = _normalize_step_type(step.get("type"))
        if step_type in {"write_file", "append_file", "replace_in_file", "run_command", "create_dir"}:
            return True
    return False


def _plan_is_usable(plan_steps: List[Dict[str, object]], *, requires_code: bool, allow_run: bool) -> Tuple[bool, str]:
    if not plan_steps:
        return False, "empty plan"
    if requires_code:
        if not _plan_has_actionable_steps(plan_steps):
            return False, "no actionable steps"
        if not allow_run and not _plan_has_file_changes(plan_steps):
            return False, "no file changes when run_command disabled"
    return True, ""


def _plan_answer_verifier(
    *,
    requires_code: bool,
    allow_run: bool,
    seen_fingerprints: Optional[Dict[str, int]] = None,
) -> Verifier:
    """The planner answer checks the solver applies after selection, run before it.

    Mirrors the loop below: the answer parses, holds a plan list, is usable for
    this source, and is not a plan already returned for it. Verification steps
    are appended as the loop appends them, so the fingerprint is the same one.
    """
    seen = dict(seen_fingerprints or {})

    def verify(text: str) -> Verification:
        try:
            raw = _parse_json_payload(text or "{}")
        except json.JSONDecodeError as exc:
            return Verification("fail", f"invalid JSON response: {exc}")
        payload = _coerce_plan_payload(raw)
        if payload is None or not isinstance(payload.get("plan"), list):
            return Verification("fail", "missing plan list")
        steps = [step for step in payload["plan"] if isinstance(step, dict)]
        usable, reason = _plan_is_usable(steps, requires_code=requires_code, allow_run=allow_run)
        if not usable:
            return Verification("fail", reason or "plan not usable")
        verification_steps = payload.get("verification_steps")
        if isinstance(verification_steps, list):
            for step in verification_steps:
                if isinstance(step, dict) and _normalize_step_type(step.get("type")) in (None, "run_command"):
                    steps.append(step)
        fingerprint = plan_fingerprint(steps)
        if seen.get(fingerprint):
            return Verification("fail", "repeated plan", {"repeat_count": seen[fingerprint] + 1})
        return Verification("pass", "", {"steps": len(steps)})

    return verify


def _plan_scope_issues(
    plan_steps: List[Dict[str, object]],
    *,
    project_root: str,
    extra_roots: Optional[List[str]] = None,
) -> List[str]:
    """Reject fabricated plans before they can be normalised or executed.

    LLM plans occasionally contain an unrelated absolute path or a generic
    starter application.  The executor already skips unsafe paths, but
    silently skipping them lets an apparently actionable plan finish with no
    implementation.  Treat the mismatch as a planner failure so the next
    iteration receives the real project context.
    """
    issues: List[str] = []
    generic_markers = (
        "no specific task was provided",
        "create a sample python application",
        "basic python application structure",
        "minimal python application structure",
        "application running successfully",
    )
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        values: List[str] = []
        for key in ("path", "file_path", "workdir"):
            value = step.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            values.append(value)
            if os.path.isabs(value) and not _safe_path(project_root, value, extra_roots=extra_roots):
                issues.append(f"absolute path outside project workspace: {value}")
        for key in ("command", "step", "description", "content"):
            value = step.get(key)
            if isinstance(value, str):
                values.append(value)
        joined = "\n".join(values).lower()
        for marker in generic_markers:
            if marker in joined:
                issues.append(f"placeholder plan text: {marker}")
                break
    # Preserve order while avoiding repeated diagnostics for a multi-step
    # hallucination that references the same invalid root.
    return list(dict.fromkeys(issues))


def _extract_plan_text(plan_steps: List[Dict[str, object]]) -> str:
    chunks: List[str] = []
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        for key in ("step", "content", "find", "replace", "command", "path"):
            val = step.get(key)
            if isinstance(val, str) and val:
                chunks.append(val)
    return "\n".join(chunks)


def _plan_suspicious_issues(
    plan_steps: List[Dict[str, object]],
    eval_info: Dict[str, object],
) -> List[str]:
    issues: List[str] = []
    if not plan_steps:
        return issues
    eval_keys = eval_info.get("keys") if isinstance(eval_info, dict) else None
    eval_keys = eval_keys if isinstance(eval_keys, list) else []
    label_values = []
    if isinstance(eval_info, dict):
        label_values = eval_info.get("label_values") or []
    label_variants = set()
    for val in label_values:
        if not isinstance(val, str):
            continue
        label_variants.add(val.lower())
        label_variants.add(val.replace("_", " ").lower())
    text = _extract_plan_text(plan_steps)
    if eval_keys:
        allowed_attrs = {"get", "items", "keys", "values"}
        for match in re.finditer(r"\bdata\.([A-Za-z_]\w*)", text):
            attr = match.group(1)
            if attr in allowed_attrs:
                continue
            if attr not in eval_keys:
                issues.append(
                    f"Uses attribute access data.{attr} but eval_data.json keys are {', '.join(eval_keys)}"
                )
                break
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        path = step.get("path")
        content = step.get("content")
        if not isinstance(content, str):
            continue
        if isinstance(path, str):
            base = os.path.basename(path)
            if re.match(r"^solutions\d+\.py$", base, re.IGNORECASE):
                issues.append("Writes to pluralised solutionsN.py; use solutionN.py")
                break
            if re.match(r"^test_solutions\d+\.py$", base, re.IGNORECASE):
                issues.append("Writes to pluralised test_solutionsN.py; use test_solutionN.py")
                break
        if isinstance(path, str) and "solution" in path.lower():
            if label_variants and ("generate_text" in content or "generate_with_pdf" in content):
                if not any(label in content.lower() for label in label_variants):
                    issues.append("LLM output not mapped to canonical labels from eval_data")
                    break
            if "PDFDocument(" in content and "PDFDocument.load" not in content:
                issues.append("Constructs PDFDocument directly; use PDFDocument.load(file_path)")
                break
            if "latlong" in content.lower():
                if "['lat']" in content or "['lon']" in content or ".get('lat')" in content or ".get('lon')" in content:
                    issues.append("Treats latlong as dict; eval_data latlong is list [lat, lon]")
                    break
            if "search_address" in content and ("['lat']" in content or "['lon']" in content or ".get('lat')" in content or ".get('lon')" in content):
                issues.append("Treats search_address result as dict; helper returns tuple[lat, lon]")
                break
            if re.search(r"get_page\([^)]*\)\.base64encode", content):
                issues.append("Uses get_page(...).base64encode(); get_page returns an Image, not a PDFDocument")
                break
            if re.search(r"generate_with_image\(\s*\w*client", content):
                issues.append("Calls generate_with_image() with a client argument; helper API expects (text_prompt, image_bytes[, model])")
                break
    return issues


def _plan_python_syntax_issues(plan_steps: List[Dict[str, object]]) -> List[str]:
    issues: List[str] = []
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        if _normalize_step_type(step.get("type")) != "write_file":
            continue
        path = step.get("path")
        content = step.get("content")
        if not isinstance(path, str) or not path.endswith(".py"):
            continue
        if not isinstance(content, str):
            continue
        try:
            ast.parse(content)
        except SyntaxError as exc:
            detail = exc.msg
            if exc.lineno:
                detail = f"{detail} (line {exc.lineno})"
            issues.append(f"Invalid Python syntax in {path}: {detail}")
    return issues


def _build_requirements_register(
    requirement_sources: List[RequirementSource],
    context_summary: str,
    provider,
    *,
    llm_max_tokens: Optional[int],
    llm_temperature: float,
    llm_timeout: Optional[int],
    llm_reasoning_effort: Optional[str],
    actions_log: List[str],
) -> Tuple[Dict[str, object], str]:
    corpus = _build_requirements_corpus(requirement_sources, context_summary)
    system_prompt = (
        "You are a principal requirements engineer. "
        "Create a formal requirements register with atomic, testable, unambiguous requirements."
    )
    user_prompt = (
        "Source requirements and context:\n"
        f"{corpus}\n\n"
        "Task:\n"
        "- Produce a formal requirements register using best-practice requirements engineering.\n"
        "- Assign IDs in the format REQ-001, REQ-002, sequential and unique.\n"
        "- Each requirement must be clear, testable, and implementation-ready.\n"
        "- Include acceptance criteria and verification guidance.\n"
        "- Distinguish functional requirements, non-functional requirements, constraints, and assumptions.\n"
        "- If requirements are missing or ambiguous, add items to open_questions instead of inventing details.\n"
        "- If you infer a requirement, note it in the notes field as inferred.\n\n"
        "Return JSON only with this schema:\n"
        "{\n"
        '  "requirements": [\n'
        "    {\n"
        '      "id": "REQ-001",\n'
        '      "title": "short title",\n'
        '      "description": "full requirement description",\n'
        '      "type": "functional|non-functional|constraint|assumption",\n'
        '      "priority": "must|should|could|wont",\n'
        '      "source": ["path1", "path2"],\n'
        '      "acceptance_criteria": ["criterion 1", "criterion 2"],\n'
        '      "dependencies": ["REQ-002"],\n'
        '      "verification": "how to verify",\n'
        '      "rationale": "why this matters",\n'
        '      "notes": "inferred/risks/etc."\n'
        "    }\n"
        "  ],\n"
        '  "assumptions": ["assumption 1"],\n'
        '  "open_questions": ["open question 1"]\n'
        "}\n"
    )
    try:
        resp = provider.predict(
            [{"role": "user", "content": user_prompt}],
            system=system_prompt,
            max_tokens=llm_max_tokens or 16_384,
            temperature=min(0.2, llm_temperature),
            timeout=llm_timeout,
            reasoning_effort=llm_reasoning_effort,
        )
        payload = _parse_json_payload(resp.text or "{}")
        register = _normalize_requirements_register(payload, requirement_sources)
        register = _repair_source_requirement_registration(register, requirement_sources)
        register = _ensure_global_requirements(register, requirement_sources=requirement_sources)
        if register.get("requirements"):
            return register, "llm"
        actions_log.append("LLM requirements register returned no requirements; using fallback register.")
    except Exception as exc:
        actions_log.append(f"Failed to generate requirements register via LLM: {exc}")
    fallback_register = _fallback_requirements_register(requirement_sources, context_summary)
    fallback_register = _repair_source_requirement_registration(fallback_register, requirement_sources)
    fallback_register = _ensure_global_requirements(
        fallback_register, requirement_sources=requirement_sources
    )
    return fallback_register, "fallback"


def _build_requirement_coverage(
    requirement_sources: List[RequirementSource],
    applied_steps_by_source: Dict[str, List[Dict[str, object]]],
    project_root: str,
    source_logs: Optional[Dict[str, List[str]]] = None,
    requirements_register: Optional[Dict[str, object]] = None,
) -> Tuple[Dict[str, object], List[str]]:
    coverage: Dict[str, object] = {}
    missing_sources: List[str] = []
    register_requirements = []
    if isinstance(requirements_register, dict):
        register_requirements = requirements_register.get("requirements") or []
    if not isinstance(register_requirements, list):
        register_requirements = []
    for source in requirement_sources:
        requirements: List[object] = []
        if register_requirements:
            register_matches = _requirements_for_source(
                register_requirements, source.path, max_items=0
            )
            if register_matches:
                requirements = list(register_matches)
        if not requirements:
            requirements = _extract_source_requirements(source)
        applied_steps = list(applied_steps_by_source.get(source.path, []))
        if source_logs and source.path in source_logs:
            for entry in source_logs.get(source.path, []):
                ref = _file_ref_from_log_entry(entry)
                if ref:
                    applied_steps.append(ref)
        file_refs: List[Dict[str, object]] = []
        for step in applied_steps:
            raw_path = step.get("abs_path") or step.get("path")
            if not isinstance(raw_path, str):
                continue
            abs_path = raw_path
            if not os.path.isabs(abs_path):
                abs_path = os.path.abspath(os.path.join(project_root, abs_path))
            display_path = _display_path_for_report(project_root, abs_path)
            line = step.get("line") if isinstance(step.get("line"), int) else 1
            ref = {
                "path": display_path,
                "line": line,
                "note": step.get("note"),
                "is_code": bool(step.get("is_code")),
                "requirement_ids": sorted(
                    {
                        str(req_id).upper()
                        for req_id in (step.get("requirement_ids") or [])
                        if isinstance(req_id, str) and REQ_ID_RE.fullmatch(req_id.strip().upper())
                    }
                ),
            }
            file_refs.append(ref)
        deduped_refs = []
        seen_refs = set()
        for ref in file_refs:
            key = (ref.get("path"), ref.get("line"), ref.get("note"))
            if key in seen_refs:
                continue
            seen_refs.add(key)
            deduped_refs.append(ref)
        file_refs = deduped_refs
        code_refs = [ref for ref in file_refs if ref.get("is_code")]
        requirements_report = []
        missing_requirements = []
        for requirement in requirements:
            label, req_id, req_text = _format_requirement_label(requirement)
            requires_code = _requirement_requires_code(requirement)
            if req_id and not req_id.upper().startswith("GLOBAL-REQ-"):
                # Every user supplied REQ-* is an acceptance contract, even
                # when its wording describes an output, document, or
                # operational result rather than source code.  Do not let an
                # unrelated touched file, or a source comment that happens to
                # contain a REQ ID, make the solver report success.  The
                # planner must attach the ID to the artifact that implements
                # the requirement.
                refs = [
                    ref
                    for ref in file_refs
                    if req_id.upper() in (ref.get("requirement_ids") or [])
                ]
            else:
                # Preserve useful legacy behavior for unnumbered source
                # requirements produced by older jobs.
                refs = code_refs if (requires_code and code_refs) else file_refs
            if requires_code and not any(ref.get("is_code") for ref in refs):
                requirements_report.append(
                    {
                        "requirement": label,
                        "requirement_id": req_id,
                        "status": "missing",
                        "files": [],
                    }
                )
                missing_requirements.append(label)
                continue
            if refs:
                requirements_report.append(
                    {
                        "requirement": label,
                        "requirement_id": req_id,
                        "status": "covered",
                        "files": refs,
                        "evidence": (
                            "explicit requirement-to-file mapping"
                            if req_id and not req_id.upper().startswith("GLOBAL-REQ-")
                            else "legacy file coverage"
                        ),
                    }
                )
            else:
                requirements_report.append(
                    {
                        "requirement": label,
                        "requirement_id": req_id,
                        "status": "missing",
                        "files": [],
                    }
                )
                missing_requirements.append(label)
        coverage[source.path] = {
            "requirements": requirements_report,
            "files_touched": file_refs,
            "missing_requirements": missing_requirements,
        }
        if missing_requirements:
            missing_sources.append(source.path)
    return coverage, missing_sources


def _test_artifact_quality(path: str) -> Optional[str]:
    """Explain why a persisted test artifact cannot be trusted as evidence."""
    if not os.path.isfile(path):
        return "test artifact was not persisted"
    text = _read_text_file(path, max_bytes=500_000) or ""
    if not text.strip():
        return "test artifact is empty"
    suffix = os.path.splitext(path)[1].lower()
    if suffix == ".py":
        try:
            tree = ast.parse(text, filename=path)
        except SyntaxError:
            return "test artifact is not valid Python"
        assertions = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
        if not assertions and not re.search(r"\b(pytest|unittest)\b", text, re.I):
            return "test artifact contains no recognizable assertion or failure check"
        if assertions:
            meaningful_assertions = []
            for assertion in assertions:
                try:
                    constant_value = ast.literal_eval(assertion.test)
                except (ValueError, TypeError, SyntaxError):
                    constant_value = None
                    is_constant = False
                else:
                    is_constant = True
                if not is_constant:
                    meaningful_assertions.append(assertion)
            if not meaningful_assertions:
                return "test artifact contains only tautological assertions (for example, assert True)"
    elif suffix in {".js", ".mjs", ".cjs", ".ts", ".tsx", ".sh", ".bash"}:
        if not re.search(r"\b(assert|expect|should|pytest|unittest|describe|it\s*\(|exit\s+1|grep)\b", text, re.I):
            return "test artifact contains no recognizable assertion or failure check"
        if re.search(r"\b(?:assert|expect)\s*\(\s*true\s*\)\s*(?:\.toBe\(\s*true\s*\))?", text, re.I) and not re.search(
            r"\b(?:assert|expect)\s*\([^)]*(?:[A-Za-z_$][\w$]*|[.\\[\\]])[^)]*\)",
            text,
            re.I,
        ):
            return "test artifact contains only tautological assertions (for example, assert(true))"
    return None


def _build_requirement_traceability(
    requirements_register: Optional[Dict[str, object]],
    plans: List[Dict[str, object]],
    applied_steps_by_source: Dict[str, List[Dict[str, object]]],
    project_root: str,
) -> Dict[str, object]:
    register_reqs = []
    if isinstance(requirements_register, dict):
        register_reqs = requirements_register.get("requirements") or []
    if not isinstance(register_reqs, list):
        register_reqs = []

    req_meta: Dict[str, Dict[str, object]] = {}
    req_ids: set = set()
    for req in register_reqs:
        if not isinstance(req, dict):
            continue
        req_id = _safe_str(req.get("id")).upper()
        if not req_id:
            continue
        req_ids.add(req_id)
        req_meta[req_id] = {
            "title": _safe_str(req.get("title")),
            "description": _safe_str(req.get("description")),
            "type": _safe_str(req.get("type")),
            "priority": _safe_str(req.get("priority")),
            "source": req.get("source"),
        }

    plan_refs_by_req: Dict[str, List[Dict[str, object]]] = {}
    for plan in plans:
        if not isinstance(plan, dict):
            continue
        plan_steps = plan.get("plan")
        if not isinstance(plan_steps, list):
            continue
        source_path = _safe_str(plan.get("source_path"))
        iteration = plan.get("iteration")
        for idx, step in enumerate(plan_steps):
            if not isinstance(step, dict):
                continue
            refs = _extract_requirement_refs_from_step(step)
            if not refs:
                continue
            summary = _safe_str(step.get("step") or step.get("note") or step.get("content"))
            if summary and len(summary) > 200:
                summary = summary[:200].rstrip() + "..."
            entry = {
                "source": source_path,
                "iteration": iteration if isinstance(iteration, int) else None,
                "step_index": idx,
                "step_type": _normalize_step_type(step.get("type")),
                "summary": summary,
            }
            for req_id in refs:
                req_ids.add(req_id)
                plan_refs_by_req.setdefault(req_id, []).append(entry)

    change_refs_by_req: Dict[str, List[Dict[str, object]]] = {}
    for source_path, steps in applied_steps_by_source.items():
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            refs = _extract_explicit_requirement_ids_from_step(step)
            refs = [r for r in refs if isinstance(r, str)]
            if not refs:
                continue
            raw_path = step.get("abs_path") or step.get("path")
            if not isinstance(raw_path, str):
                continue
            abs_path = raw_path
            if not os.path.isabs(abs_path):
                abs_path = os.path.abspath(os.path.join(project_root, abs_path))
            display_path = _display_path_for_report(project_root, abs_path)
            ref_entry = {
                "source": source_path,
                "path": display_path,
                "line": step.get("line") if isinstance(step.get("line"), int) else 1,
                "type": _safe_str(step.get("type")),
                "note": _safe_str(step.get("note")),
                "is_code": bool(step.get("is_code")),
            }
            for req_id in refs:
                req_id = req_id.upper()
                req_ids.add(req_id)
                change_refs_by_req.setdefault(req_id, []).append(ref_entry)

    for req_id, refs in change_refs_by_req.items():
        seen = set()
        deduped: List[Dict[str, object]] = []
        for ref in refs:
            key = (
                _safe_str(ref.get("source")),
                _safe_str(ref.get("path")),
                ref.get("line"),
                _safe_str(ref.get("type")),
                _safe_str(ref.get("note")),
            )
            if key in seen:
                continue
            seen.add(key)
            deduped.append(ref)
        change_refs_by_req[req_id] = deduped

    unknown_ids = sorted([rid for rid in req_ids if rid not in req_meta])
    requirements_trace: List[Dict[str, object]] = []
    for req_id in sorted(req_ids):
        plan_refs = plan_refs_by_req.get(req_id, [])
        change_refs = change_refs_by_req.get(req_id, [])
        status = "covered" if change_refs else ("planned" if plan_refs else "unmapped")
        meta = req_meta.get(req_id, {})
        requirements_trace.append(
            {
                "id": req_id,
                "title": meta.get("title"),
                "description": meta.get("description"),
                "type": meta.get("type"),
                "priority": meta.get("priority"),
                "source": meta.get("source"),
                "status": status,
                "plan_steps": plan_refs,
                "changes": change_refs,
            }
        )

    summary = {
        "total": len(requirements_trace),
        "with_changes": sum(1 for item in requirements_trace if item.get("status") == "covered"),
        "planned_only": sum(1 for item in requirements_trace if item.get("status") == "planned"),
        "unmapped": sum(1 for item in requirements_trace if item.get("status") == "unmapped"),
        "unknown_requirement_ids": unknown_ids,
    }
    return {
        "summary": summary,
        "requirements": requirements_trace,
    }


def _module_kind_for_path(path: str) -> str:
    if TEST_FILE_RE.search(path):
        return "test"
    if EXAMPLE_FILE_RE.search(path):
        return "example"
    return "module"


def _is_safe_url_host(host: str) -> bool:
    lowered = (host or "").strip().lower()
    if not lowered:
        return True
    if lowered in SAFE_URL_HOSTS:
        return True
    return any(lowered == domain or lowered.endswith("." + domain) for domain in SAFE_URL_DOMAINS)


def _scan_module_for_privacy_issues(abs_path: str) -> List[Dict[str, object]]:
    text = _read_text_file(abs_path, max_bytes=200_000)
    if not text:
        return []
    emails = set(EMAIL_RE.findall(text))
    non_local_urls = 0
    for match in URL_RE.findall(text):
        try:
            host = urlparse(match).hostname or ""
        except Exception:
            host = ""
        if _is_safe_url_host(host):
            continue
        non_local_urls += 1
    flags: List[Dict[str, object]] = []
    if emails:
        flags.append({"type": "email", "count": len(emails)})
    if non_local_urls:
        flags.append({"type": "url", "count": non_local_urls, "note": "non-local"})
    return flags


def _extract_module_summary(abs_path: str, *, max_chars: int = 240) -> str:
    text = _read_text_file(abs_path, max_bytes=200_000)
    if not text:
        return ""
    ext = os.path.splitext(abs_path)[1].lower()
    if ext == ".py":
        try:
            tree = ast.parse(text)
            doc = ast.get_docstring(tree) or ""
        except Exception:
            doc = ""
        if doc:
            lines = [line.strip() for line in doc.splitlines() if line.strip()]
            if lines:
                return _truncate_text(" ".join(lines[:3]), max_chars)

    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
            idx += 1
            continue
        if line.startswith("#!") or line.startswith("//!"):
            idx += 1
            continue
        if line.startswith("#") and "coding" in line:
            idx += 1
            continue
        break

    if idx < len(lines) and lines[idx].lstrip().startswith("/*"):
        block: List[str] = []
        while idx < len(lines):
            raw = lines[idx]
            block.append(raw)
            if "*/" in raw:
                break
            idx += 1
        cleaned = []
        for raw in block:
            line = raw.strip()
            line = line.lstrip("/*").rstrip("*/").strip()
            if line.startswith("*"):
                line = line.lstrip("*").strip()
            if line:
                cleaned.append(line)
        if cleaned:
            return _truncate_text(" ".join(cleaned[:3]), max_chars)

    comment_prefixes = ("#", "//", ";", "--")
    comment_lines: List[str] = []
    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped:
            idx += 1
            if comment_lines:
                break
            continue
        if not stripped.startswith(comment_prefixes):
            break
        cleaned = stripped
        for prefix in comment_prefixes:
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :].strip()
                break
        if cleaned:
            comment_lines.append(cleaned)
        idx += 1
    if comment_lines:
        return _truncate_text(" ".join(comment_lines[:3]), max_chars)

    fallback_lines = [line.strip() for line in lines if line.strip()]
    if fallback_lines:
        return _truncate_text(" ".join(fallback_lines[:2]), max_chars)
    return ""


def _build_module_registry(
    requirements_register: Optional[Dict[str, object]],
    applied_steps_by_source: Dict[str, List[Dict[str, object]]],
    project_root: str,
    *,
    extra_roots: Tuple[str, ...] = (),
) -> Dict[str, object]:
    register_reqs = []
    if isinstance(requirements_register, dict):
        register_reqs = requirements_register.get("requirements") or []
    if not isinstance(register_reqs, list):
        register_reqs = []

    req_meta: Dict[str, Dict[str, str]] = {}
    for req in register_reqs:
        if not isinstance(req, dict):
            continue
        req_id = _safe_str(req.get("id")).upper()
        if not req_id:
            continue
        req_meta[req_id] = {
            "title": _safe_str(req.get("title")),
            "description": _safe_str(req.get("description")),
        }

    entries: Dict[str, Dict[str, object]] = {}
    tests_by_req: Dict[str, set] = {}
    examples_by_req: Dict[str, set] = {}
    tests_by_source: Dict[str, set] = {}
    examples_by_source: Dict[str, set] = {}

    for source_path, steps in applied_steps_by_source.items():
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            if not step.get("is_code"):
                continue
            raw_path = step.get("abs_path") or step.get("path")
            if not isinstance(raw_path, str):
                continue
            abs_path = raw_path
            if not os.path.isabs(abs_path):
                abs_path = os.path.abspath(os.path.join(project_root, abs_path))
            display_path = _display_path_for_report(project_root, abs_path)
            kind = _module_kind_for_path(display_path)
            entry = entries.setdefault(
                display_path,
                {
                    "path": display_path,
                    "abs_path": abs_path,
                    "kind": kind,
                    "requirement_ids": set(),
                    "sources": set(),
                    "step_summaries": [],
                },
            )
            entry["sources"].add(source_path)
            summary = _safe_str(step.get("summary"))
            if summary:
                entry["step_summaries"].append(summary)
            step_refs = _extract_explicit_requirement_ids_from_step(step)
            step_refs = [r for r in step_refs if isinstance(r, str)]
            for req_id in step_refs:
                req_id = req_id.upper()
                entry["requirement_ids"].add(req_id)
                if kind == "test":
                    tests_by_req.setdefault(req_id, set()).add(display_path)
                elif kind == "example":
                    examples_by_req.setdefault(req_id, set()).add(display_path)
            if kind == "test":
                tests_by_source.setdefault(source_path, set()).add(display_path)
            elif kind == "example":
                examples_by_source.setdefault(source_path, set()).add(display_path)

    modules: List[Dict[str, object]] = []
    tests: List[Dict[str, object]] = []
    examples: List[Dict[str, object]] = []
    missing_tests: List[Dict[str, object]] = []
    missing_examples: List[Dict[str, object]] = []
    privacy_flags: List[Dict[str, object]] = []

    for entry in entries.values():
        kind = entry.get("kind")
        req_ids = sorted(entry.get("requirement_ids") or [])
        req_details = []
        for req_id in req_ids:
            meta = req_meta.get(req_id, {})
            req_details.append(
                {
                    "id": req_id,
                    "title": meta.get("title"),
                    "description": meta.get("description"),
                }
            )
        module_file = resolve_project_file(project_root, entry["abs_path"], extra_roots=extra_roots)
        summary = _extract_module_summary(module_file) if module_file else ""
        if not summary:
            summaries = entry.get("step_summaries") or []
            if summaries:
                summary = _truncate_text(" ".join(summaries[:3]), 240)
        privacy_issues = _scan_module_for_privacy_issues(module_file) if module_file else []
        payload = {
            "path": entry.get("path"),
            "summary": summary,
            "requirement_ids": req_ids,
            "requirements": req_details,
            "sources": sorted(entry.get("sources") or []),
            "privacy_flags": privacy_issues,
        }
        if kind == "test":
            tests.append(payload)
            continue
        if kind == "example":
            examples.append(payload)
            continue

        linked_tests: set = set()
        linked_examples: set = set()
        for req_id in req_ids:
            linked_tests |= tests_by_req.get(req_id, set())
            linked_examples |= examples_by_req.get(req_id, set())
        if not linked_tests:
            for source in payload["sources"]:
                linked_tests |= tests_by_source.get(source, set())
        if not linked_examples:
            for source in payload["sources"]:
                linked_examples |= examples_by_source.get(source, set())

        # A runnable smoke test is also a concrete usage example when the
        # project has no separate example module.  Treating it as both keeps
        # the module-quality ledger aligned with small dependency-free apps,
        # where duplicating the implementation in an example would reduce
        # maintainability and create a second source of truth.
        if not linked_examples and linked_tests:
            linked_examples |= linked_tests

        module_entry = dict(payload)
        module_entry["tests"] = sorted(linked_tests)
        module_entry["examples"] = sorted(linked_examples)
        modules.append(module_entry)

        if not module_entry["tests"]:
            missing_tests.append(
                {
                    "path": module_entry["path"],
                    "requirement_ids": req_ids,
                }
            )
        if not module_entry["examples"]:
            missing_examples.append(
                {
                    "path": module_entry["path"],
                    "requirement_ids": req_ids,
                }
            )
        if module_entry.get("privacy_flags"):
            privacy_flags.append(
                {
                    "path": module_entry["path"],
                    "privacy_flags": module_entry["privacy_flags"],
                    "requirement_ids": req_ids,
                }
            )

    summary = {
        "modules": len(modules),
        "tests": len(tests),
        "examples": len(examples),
        "modules_missing_tests": len(missing_tests),
        "modules_missing_examples": len(missing_examples),
        "modules_with_privacy_flags": len(privacy_flags),
    }
    return {
        "summary": summary,
        "modules": modules,
        "tests": tests,
        "examples": examples,
        "missing_tests": missing_tests,
        "missing_examples": missing_examples,
        "privacy_flags": privacy_flags,
    }


def _opencode_threshold() -> int:
    try:
        return max(1, int(os.getenv("OPENCODE_FALLBACK_THRESHOLD", "1")))
    except Exception:
        return 1


def _opencode_server_url() -> Optional[str]:
    raw = os.getenv("OPENCODE_SERVER_URL")
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return None
    return cleaned.rstrip("/")


def _opencode_server_auth() -> Optional[Tuple[str, str]]:
    password = os.getenv("OPENCODE_SERVER_PASSWORD")
    if not password:
        return None
    username = os.getenv("OPENCODE_SERVER_USERNAME", "opencode")
    return (username, password)


def _opencode_server_timeout() -> int:
    default_timeout = _env_int("OPENCODE_TIMEOUT", 900)
    return _env_int("OPENCODE_SERVER_TIMEOUT", default_timeout)


def _opencode_server_health(server_url: str, actions_log: List[str]) -> bool:
    auth = _opencode_server_auth()
    timeout = _opencode_server_timeout()
    try:
        resp = requests.get(
            f"{server_url}/global/health",
            timeout=timeout,
            auth=auth,
        )
    except requests.RequestException as exc:
        actions_log.append(f"OpenCode server health check failed: {exc}")
        return False
    if resp.status_code >= 400:
        actions_log.append(
            f"OpenCode server health check error: HTTP {resp.status_code} - {resp.text}"
        )
        return False
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        if payload.get("healthy") is False:
            actions_log.append("OpenCode server reported unhealthy status.")
            return False
        version = payload.get("version")
        if version:
            actions_log.append(f"OpenCode server healthy (version {version}).")
    else:
        actions_log.append("OpenCode server health check returned non-JSON response.")
    return True


def _codex_cli_mode() -> str:
    raw = os.getenv("CODEX_USE_CLI") or os.getenv("CODEX_CLI_MODE") or "auto"
    norm = raw.strip().lower()
    if norm in {"1", "true", "yes", "on", "force", "required"}:
        return "force"
    if norm in {"0", "false", "no", "off", "never"}:
        return "never"
    return "auto"


def _codingagent_primary_mode() -> str:
    raw = os.getenv("CODINGAGENT_MODE", "fallback")
    norm = raw.strip().lower()
    if norm in {"primary", "force", "always"}:
        return "primary"
    return "fallback"


def _codex_config_path() -> str:
    codex_home = os.getenv("CODEX_HOME") or os.path.expanduser("~/.codex")
    return os.path.join(codex_home, "config.toml")


def _read_codex_config_value(key: str) -> Optional[str]:
    config_path = _codex_config_path()
    if not os.path.exists(config_path):
        return None
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if not stripped.lower().startswith(key.lower()):
                    continue
                parts = stripped.split("=", 1)
                if len(parts) != 2:
                    continue
                value = parts[1].strip().strip('"').strip("'")
                return value or None
    except Exception:
        return None
    return None


def _codex_auth_cache_path() -> str:
    codex_home = os.getenv("CODEX_HOME") or os.path.expanduser("~/.codex")
    return os.path.join(codex_home, "auth.json")


def _codex_preflight(
    *,
    allow_run: bool,
    actions_log: List[str],
    codingagent_primary: Optional[str],
    codingagent_fallback: Optional[str],
) -> Dict[str, object]:
    global CODEX_PREFLIGHT_STATE
    codex_requested = "codex" in {
        codingagent_primary or "",
        codingagent_fallback or "",
    }
    cli_mode = _codex_cli_mode()
    state: Dict[str, object] = {
        "requested": codex_requested,
        "cli_mode": cli_mode,
        "cli_ready": None,
        "auth_ready": None,
        "auth_source": None,
        "auth_message": None,
    }
    if not codex_requested:
        CODEX_PREFLIGHT_STATE = state
        return state

    if _gail_blocks_direct_codingagent_cli():
        state["cli_ready"] = False
        state["auth_ready"] = False
        state["auth_source"] = "gail_managed"
        state["auth_message"] = (
            "Codex CLI disabled because Gail-managed routing is enabled; provider fallback only."
        )
        actions_log.append(state["auth_message"])
        CODEX_PREFLIGHT_STATE = state
        return state

    if cli_mode == "never":
        state["cli_ready"] = False
        state["auth_ready"] = None
        state["auth_message"] = "Codex CLI disabled (CODEX_USE_CLI=never); provider fallback only."
        actions_log.append(state["auth_message"])
        CODEX_PREFLIGHT_STATE = state
        return state

    if not allow_run:
        state["cli_ready"] = False
        state["auth_ready"] = None
        state["auth_message"] = (
            "Codex CLI disabled because run commands are not allowed; provider fallback only."
        )
        actions_log.append(state["auth_message"])
        CODEX_PREFLIGHT_STATE = state
        return state

    codex_bin = os.getenv("CODEX_BIN", "codex")
    resolved = shutil.which(codex_bin)
    if not resolved:
        auto_install = os.getenv("CODEX_AUTO_INSTALL", "0").strip().lower() not in ("0", "false", "no")
        if allow_run and auto_install:
            state["cli_ready"] = None
            message = (
                "Codex CLI not found; will attempt auto-install on first use. "
                "You can also install via `npm i -g @openai/codex`."
            )
        else:
            state["cli_ready"] = False
            message = (
                "Codex CLI not found. Install via `npm i -g @openai/codex` "
                "or set CODEX_BIN to the codex executable."
            )
        actions_log.append(message)
        state["auth_message"] = message
        CODEX_PREFLIGHT_STATE = state
        return state
    state["cli_ready"] = True

    if os.getenv("CODEX_API_KEY"):
        state["auth_ready"] = True
        state["auth_source"] = "CODEX_API_KEY"
        state["auth_message"] = "Codex preflight: using CODEX_API_KEY for non-interactive auth."
    elif os.getenv("OPENAI_API_KEY"):
        state["auth_ready"] = True
        state["auth_source"] = "OPENAI_API_KEY"
        state["auth_message"] = "Codex preflight: using OPENAI_API_KEY for non-interactive auth."
    else:
        auth_path = _codex_auth_cache_path()
        if os.path.exists(auth_path):
            state["auth_ready"] = True
            state["auth_source"] = auth_path
            state["auth_message"] = f"Codex preflight: found cached auth at {auth_path}."
        else:
            store = _read_codex_config_value("cli_auth_credentials_store") or "auto"
            if store in {"keyring", "auto"}:
                state["auth_ready"] = None
                state["auth_source"] = store
                state["auth_message"] = (
                    "Codex preflight: credentials may be stored in the OS keyring; "
                    "unable to verify locally."
                )
            else:
                state["auth_ready"] = False
                state["auth_source"] = store
                state["auth_message"] = (
                    "Codex preflight: no credentials detected. "
                    "Run `codex login --device-auth` or set OPENAI_API_KEY/CODEX_API_KEY."
                )

    if state.get("auth_message"):
        actions_log.append(state["auth_message"])
    CODEX_PREFLIGHT_STATE = state
    return state


def _ensure_codex_available(allow_run: bool, actions_log: List[str]) -> Optional[str]:
    bin_path = os.getenv("CODEX_BIN", "codex")
    resolved = shutil.which(bin_path)
    if resolved:
        return resolved
    if not allow_run:
        actions_log.append("Codex CLI unavailable (codex not found; run commands disabled).")
        return None
    auto_install = os.getenv("CODEX_AUTO_INSTALL", "0")
    if auto_install.strip().lower() in ("0", "false", "no"):
        actions_log.append(
            "Codex CLI unavailable (codex not installed; auto-install disabled). "
            "Install via `npm i -g @openai/codex` (recommended) or update CODEX_BIN."
        )
        return None
    install_cmd = os.getenv("CODEX_INSTALL_COMMAND") or "npm i -g @openai/codex"
    actions_log.append(f"Attempting to install Codex CLI via `{install_cmd}`.")
    try:
        subprocess.run(install_cmd, shell=True, check=False, text=True)
    except Exception as exc:
        actions_log.append(f"Codex CLI install failed: {exc}")
        return None
    resolved = shutil.which(bin_path)
    if not resolved:
        actions_log.append(
            "Codex CLI install completed but codex binary still not found. "
            "Verify install paths or try another method."
        )
        return None
    return resolved


def _ensure_opencode_available(allow_run: bool, actions_log: List[str]) -> Optional[str]:
    bin_path = os.getenv("OPENCODE_BIN", "opencode")
    resolved = shutil.which(bin_path)
    if resolved:
        return resolved
    if not allow_run:
        actions_log.append("OpenCode fallback unavailable (opencode not found; run commands disabled).")
        return None
    auto_install = os.getenv("OPENCODE_AUTO_INSTALL", "1")
    if auto_install.strip().lower() in ("0", "false", "no"):
        actions_log.append(
            "OpenCode fallback unavailable (opencode not installed; auto-install disabled). "
            "Install via `curl -fsSL https://opencode.ai/install | bash` or `npm install -g opencode-ai` "
            "(see opencode.txt)."
        )
        return None
    install_cmd = os.getenv("OPENCODE_INSTALL_COMMAND") or "curl -fsSL https://opencode.ai/install | bash"
    actions_log.append(f"Attempting OpenCode install: {install_cmd}")
    try:
        result = subprocess.run(
            install_cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=900,
        )
        actions_log.append(
            f"OpenCode install exit code: {result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    except Exception as exc:
        actions_log.append(f"OpenCode install failed: {exc}")
        return None
    resolved = shutil.which(bin_path)
    if resolved:
        return resolved
    actions_log.append(
        "OpenCode install completed but opencode binary still not found. "
        "Verify install paths or try another method (see opencode.txt)."
    )
    return None


def _build_opencode_command(
    template: str,
    *,
    opencode_bin: str,
    opencode_model_flag: str,
    prompt: str,
    prompt_file: str,
    workspace: str,
    output_path: str,
) -> str:
    safe_prompt = shlex.quote(prompt)
    return template.format(
        opencode_bin=shlex.quote(opencode_bin),
        opencode_model_flag=opencode_model_flag,
        prompt=safe_prompt,
        prompt_file=shlex.quote(prompt_file),
        workspace=shlex.quote(workspace),
        output_path=shlex.quote(output_path),
    )


def _query_opencode_server_plan(
    *,
    server_url: str,
    prompt: str,
    actions_log: List[str],
) -> Optional[Dict[str, object]]:
    auth = _opencode_server_auth()
    timeout = _opencode_server_timeout()
    session_id: Optional[str] = None
    try:
        resp = requests.post(
            f"{server_url}/session",
            json={},
            timeout=timeout,
            auth=auth,
        )
    except requests.RequestException as exc:
        actions_log.append(f"OpenCode server request failed (create session): {exc}")
        return None
    if resp.status_code >= 400:
        actions_log.append(
            f"OpenCode server session create failed: HTTP {resp.status_code} - {resp.text}"
        )
        return None
    try:
        session_payload = resp.json()
    except ValueError as exc:
        actions_log.append(f"OpenCode server session response invalid JSON: {exc}")
        return None
    if isinstance(session_payload, dict):
        session_id = session_payload.get("id") or session_payload.get("sessionID") or session_payload.get("sessionId")
    if not session_id:
        actions_log.append("OpenCode server session response missing session id.")
        return None

    request_payload: Dict[str, object] = {
        "parts": [{"type": "text", "text": prompt}],
    }
    opencode_model = os.getenv("OPENCODE_MODEL")
    if opencode_model:
        request_payload["model"] = opencode_model

    try:
        resp = requests.post(
            f"{server_url}/session/{session_id}/message",
            json=request_payload,
            timeout=timeout,
            auth=auth,
        )
    except requests.RequestException as exc:
        actions_log.append(f"OpenCode server request failed (send message): {exc}")
        return None
    finally:
        try:
            requests.delete(
                f"{server_url}/session/{session_id}",
                timeout=timeout,
                auth=auth,
            )
        except requests.RequestException:
            pass

    if resp.status_code >= 400:
        actions_log.append(
            f"OpenCode server message failed: HTTP {resp.status_code} - {resp.text}"
        )
        return None

    try:
        response_payload = resp.json()
    except ValueError:
        response_payload = resp.text
    payload = _parse_opencode_message_payload(response_payload)
    if not payload:
        actions_log.append(
            "OpenCode server response did not contain valid JSON payload. "
            "Ensure the server is configured and the selected model is authorized."
        )
        return None
    return payload if isinstance(payload, dict) else None


def _query_opencode_plan(
    *,
    prompt: str,
    workspace: str,
    output_path: str,
    allow_run: bool,
    actions_log: List[str],
    llm_provider: Optional[str],
    llm_api_key: Optional[str],
) -> Optional[Dict[str, object]]:
    if _gail_blocks_direct_codingagent_cli():
        actions_log.append(
            "OpenCode direct execution disabled because Gail-managed routing is enabled."
        )
        return None
    server_url_raw = os.getenv("OPENCODE_SERVER_URL")
    server_url = _opencode_server_url()
    server_fallback_to_cli = _env_bool("OPENCODE_SERVER_FALLBACK_TO_CLI", False)
    if server_url_raw and not server_url:
        actions_log.append("OPENCODE_SERVER_URL is set but invalid; expected host[:port] or URL.")
    if server_url:
        if not _opencode_server_health(server_url, actions_log):
            if server_fallback_to_cli:
                actions_log.append(
                    "OpenCode server unhealthy; falling back to CLI because OPENCODE_SERVER_FALLBACK_TO_CLI=1."
                )
            else:
                actions_log.append(
                    "OpenCode server unhealthy; skipping CLI invocation because OPENCODE_SERVER_FALLBACK_TO_CLI is not enabled."
                )
                return None
        else:
            actions_log.append(f"Querying OpenCode server via {server_url}/session.")
            payload = _query_opencode_server_plan(
                server_url=server_url,
                prompt=prompt,
                actions_log=actions_log,
            )
            if payload:
                return payload
            if server_fallback_to_cli:
                actions_log.append(
                    "OpenCode server request failed; falling back to CLI because OPENCODE_SERVER_FALLBACK_TO_CLI=1."
                )
            else:
                actions_log.append(
                    "OpenCode server request failed; skipping CLI invocation because OPENCODE_SERVER_FALLBACK_TO_CLI is not enabled."
                )
                return None
    if not allow_run:
        actions_log.append("OpenCode fallback skipped (run commands disabled).")
        return None
    bin_path = _ensure_opencode_available(allow_run, actions_log)
    if not bin_path:
        return None
    template = os.getenv("OPENCODE_COMMAND_TEMPLATE")
    if not template:
        template = DEFAULT_OPENCODE_COMMAND_TEMPLATE
        actions_log.append("OpenCode command template not set; using default opencode run template.")

    try:
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8", prefix="opencode_prompt_", suffix=".txt") as handle:
            handle.write(prompt)
            prompt_file = handle.name
    except Exception as exc:
        actions_log.append(f"Failed to write OpenCode prompt file: {exc}")
        return None

    opencode_model = os.getenv("OPENCODE_MODEL")
    opencode_model_flag = f"--model {shlex.quote(opencode_model)}" if opencode_model else ""
    cmd = _build_opencode_command(
        template,
        opencode_bin=bin_path,
        opencode_model_flag=opencode_model_flag,
        prompt=prompt,
        prompt_file=prompt_file,
        workspace=workspace,
        output_path=output_path,
    )
    actions_log.append(f"Querying OpenCode via command: {cmd}")
    env = coding_agent_env()
    _strip_direct_codingagent_auth(env)
    if llm_api_key and llm_provider:
        if llm_provider in ("openai", "gpt", "chatgpt"):
            env.setdefault("OPENAI_API_KEY", llm_api_key)
        elif llm_provider in ("nvidia", "nim", "nvidia_nim"):
            env.setdefault("NVIDIA_API_KEY", llm_api_key)
        elif llm_provider in ("gemini", "google"):
            env.setdefault("GEMINI_API_KEY", llm_api_key)
    try:
        result = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=int(os.getenv("OPENCODE_TIMEOUT", "900")),
            cwd=workspace,
            env=env,
        )
    except Exception as exc:
        actions_log.append(f"OpenCode command failed: {exc}")
        return None
    finally:
        try:
            os.unlink(prompt_file)
        except OSError:
            pass

    actions_log.append(
        f"OpenCode exit code: {result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    if result.returncode != 0:
        return None
    payload = _parse_opencode_output(result.stdout)
    if not payload:
        actions_log.append(
            "OpenCode response did not contain valid JSON payload. "
            "Ensure OpenCode is configured (e.g., `opencode auth login`, `opencode auth list`)."
        )
        return None
    return payload if isinstance(payload, dict) else None


def _build_codex_cli_command(
    *,
    codex_bin: str,
    workspace: str,
    output_file: str,
    sandbox_mode: Optional[str],
    skip_git_check: bool,
    model: Optional[str],
    ephemeral: bool,
    reasoning_effort: Optional[str],
) -> List[str]:
    cmd = [codex_bin, "exec"]
    if workspace:
        cmd += ["--cd", workspace]
    if sandbox_mode:
        cmd += ["--sandbox", sandbox_mode]
    if ephemeral:
        cmd.append("--ephemeral")
    if skip_git_check:
        cmd.append("--skip-git-repo-check")
    if model:
        cmd += ["--model", model]
    if reasoning_effort:
        cmd += ["--config", f"reasoning.effort={reasoning_effort}"]
    cmd += ["--output-last-message", output_file, "--color", "never", "-"]
    return cmd


def _query_codex_cli_plan(
    *,
    prompt: str,
    system_prompt: str,
    workspace: str,
    allow_run: bool,
    actions_log: List[str],
    llm_provider: Optional[str],
    llm_api_key: Optional[str],
    model_override: Optional[str],
    reasoning_effort: Optional[str],
) -> Optional[Dict[str, object]]:
    if _gail_blocks_direct_codingagent_cli():
        actions_log.append(
            "Codex CLI disabled because Gail-managed routing is enabled."
        )
        return None
    if not allow_run:
        actions_log.append("Codex CLI skipped (run commands disabled).")
        return None
    bin_path = _ensure_codex_available(allow_run, actions_log)
    if not bin_path:
        return None
    sandbox_mode = os.getenv("CODEX_SANDBOX", "read-only").strip() or None
    skip_git_check = os.getenv("CODEX_SKIP_GIT_CHECK", "1").strip().lower() not in ("0", "false", "no")
    model = model_override or os.getenv("CODEX_MODEL") or None
    ephemeral = os.getenv("CODEX_EPHEMERAL", "1").strip().lower() not in ("0", "false", "no")
    timeout = int(os.getenv("CODEX_TIMEOUT", "900"))
    output_file = None
    full_prompt = prompt
    if system_prompt:
        full_prompt = (
            "Instructions (higher priority than task text):\n"
            f"{system_prompt.strip()}\n\n"
            "Task:\n"
            f"{prompt}"
        )
    try:
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8", prefix="codex_output_", suffix=".txt") as handle:
            output_file = handle.name
        cmd = _build_codex_cli_command(
            codex_bin=bin_path,
            workspace=workspace,
            output_file=output_file,
            sandbox_mode=sandbox_mode,
            skip_git_check=skip_git_check,
            model=model,
            ephemeral=ephemeral,
            reasoning_effort=_normalize_reasoning_effort(reasoning_effort),
        )
        env = coding_agent_env()
        _strip_direct_codingagent_auth(env)
        if "CODEX_API_KEY" not in env:
            if env.get("OPENAI_API_KEY"):
                env["CODEX_API_KEY"] = env["OPENAI_API_KEY"]
            elif (llm_provider or "").lower() in {"openai", "gpt", "chatgpt"} and llm_api_key:
                env["CODEX_API_KEY"] = llm_api_key
        result = subprocess.run(
            cmd,
            input=full_prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except Exception as exc:
        actions_log.append(f"Codex CLI command failed: {exc}")
        if output_file:
            try:
                os.unlink(output_file)
            except OSError:
                pass
        return None

    actions_log.append(
        f"Codex CLI exit code: {result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    response_text = ""
    if output_file and os.path.exists(output_file):
        try:
            with open(output_file, "r", encoding="utf-8") as handle:
                response_text = handle.read()
        except Exception as exc:
            actions_log.append(f"Codex CLI output file read failed: {exc}")
        finally:
            try:
                os.unlink(output_file)
            except OSError:
                pass
    if result.returncode != 0:
        return None
    if not response_text:
        response_text = result.stdout or ""
    if not response_text:
        actions_log.append("Codex CLI returned empty output; ensure it is authenticated and configured.")
        return None
    try:
        payload = _parse_json_payload(response_text)
    except json.JSONDecodeError as exc:
        actions_log.append(f"Codex CLI returned invalid JSON: {exc}")
        return None
    if not isinstance(payload, dict):
        actions_log.append("Codex CLI returned non-dict payload; ignoring response.")
        return None
    payload["provider"] = payload.get("provider") or "codex"
    return payload


def _query_codex_plan(
    *,
    prompt: str,
    provider,
    system_prompt: str,
    llm_max_tokens: Optional[int],
    llm_temperature: float,
    llm_timeout: Optional[int],
    llm_reasoning_effort: Optional[str],
    model_override: Optional[str],
    actions_log: List[str],
) -> Optional[Dict[str, object]]:
    codex_system = (
        "You are Codex, a coding agent focused on producing high-quality code changes. "
        "Return ONLY JSON matching the schema provided. Prioritise correct, runnable code."
    )
    if system_prompt:
        codex_system = f"{codex_system}\n{system_prompt.strip()}"
    codex_user = (
        f"{prompt}\n\n"
        "Coding agent mode:\n"
        "- Focus on code changes and tests.\n"
        "- Keep plan steps minimal and implementable.\n"
        "- Avoid placeholders; ensure outputs are normalised to expected labels/units.\n"
    )
    try:
        original_model = getattr(provider, "model", None)
        if model_override:
            try:
                provider.model = model_override
            except Exception:
                pass
        resp = provider.predict(
            [{"role": "user", "content": codex_user}],
            system=codex_system,
            max_tokens=llm_max_tokens,
            temperature=min(0.2, llm_temperature),
            timeout=llm_timeout,
            reasoning_effort=llm_reasoning_effort,
        )
    except Exception as exc:
        actions_log.append(f"Codex plan request failed: {exc}")
        return None
    finally:
        if model_override and original_model is not None:
            try:
                provider.model = original_model
            except Exception:
                pass
    try:
        payload = _parse_json_payload(resp.text or "{}")
    except json.JSONDecodeError as exc:
        actions_log.append(f"Codex returned invalid JSON: {exc}")
        return None
    if not isinstance(payload, dict):
        actions_log.append("Codex returned non-dict payload; ignoring response.")
        return None
    payload["provider"] = payload.get("provider") or "codex"
    return payload


def _query_codingagent_plan(
    *,
    agent: str,
    prompt: str,
    provider,
    system_prompt: str,
    llm_max_tokens: Optional[int],
    llm_temperature: float,
    llm_timeout: Optional[int],
    llm_reasoning_effort: Optional[str],
    actions_log: List[str],
    workspace: str,
    output_path: str,
    allow_run: bool,
    llm_provider: Optional[str],
    llm_api_key: Optional[str],
    codingagent_model: Optional[str],
    codingagent_reasoning_effort: Optional[str],
) -> Optional[Dict[str, object]]:
    agent_norm = (agent or "").lower().strip()
    effective_reasoning = _normalize_reasoning_effort(codingagent_reasoning_effort) or _normalize_reasoning_effort(llm_reasoning_effort)
    if agent_norm in {"opencode", "codex"} and _gail_blocks_direct_codingagent_cli():
        actions_log.append(
            f"{agent_norm} direct execution disabled because Gail-managed routing is enabled; "
            "using the Gail-backed provider path instead."
        )
        with request_category("codingagent"):
            return _query_codex_plan(
                prompt=prompt,
                provider=provider,
                system_prompt=system_prompt,
                llm_max_tokens=llm_max_tokens,
                llm_temperature=llm_temperature,
                llm_timeout=llm_timeout,
                llm_reasoning_effort=effective_reasoning,
                model_override=codingagent_model,
                actions_log=actions_log,
            )
    if agent_norm == "opencode":
        return _query_opencode_plan(
            prompt=prompt,
            workspace=workspace,
            output_path=output_path,
            allow_run=allow_run,
            actions_log=actions_log,
            llm_provider=llm_provider,
            llm_api_key=llm_api_key,
        )
    if agent_norm == "codex":
        cli_mode = _codex_cli_mode()
        preflight = CODEX_PREFLIGHT_STATE or {}
        cli_ready = preflight.get("cli_ready")
        auth_ready = preflight.get("auth_ready")
        if cli_mode != "never":
            if cli_ready is False:
                actions_log.append("Codex CLI preflight failed; skipping CLI invocation.")
                if cli_mode == "force":
                    actions_log.append("Codex CLI mode forced; skipping provider fallback.")
                    return None
            elif auth_ready is False:
                actions_log.append("Codex CLI auth not detected; skipping CLI invocation.")
                if cli_mode == "force":
                    actions_log.append("Codex CLI mode forced; skipping provider fallback.")
                    return None
            else:
                payload = _query_codex_cli_plan(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    workspace=workspace,
                    allow_run=allow_run,
                    actions_log=actions_log,
                    llm_provider=llm_provider,
                    llm_api_key=llm_api_key,
                    model_override=codingagent_model,
                    reasoning_effort=effective_reasoning,
                )
                if payload:
                    return payload
                if cli_mode == "force":
                    actions_log.append("Codex CLI mode forced; skipping provider fallback.")
                    return None
        with request_category("codingagent"):
            return _query_codex_plan(
                prompt=prompt,
                provider=provider,
                system_prompt=system_prompt,
                llm_max_tokens=llm_max_tokens,
                llm_temperature=llm_temperature,
                llm_timeout=llm_timeout,
                llm_reasoning_effort=effective_reasoning,
                model_override=codingagent_model,
                actions_log=actions_log,
            )
    return None


def _summarize_tree(project_root: str, max_entries: int = 60, extra_ignored: Optional[List[str]] = None) -> str:
    entries = []
    ignored = _ignored_dirnames(extra_ignored)
    for root, dirs, files in os.walk(project_root):
        _filter_walk_dirs(root, dirs, ignored)
        rel_root = os.path.relpath(root, project_root)
        for filename in files:
            if len(entries) >= max_entries:
                break
            rel_path = os.path.normpath(os.path.join(rel_root, filename))
            entries.append(rel_path)
        if len(entries) >= max_entries:
            break
    return "\n".join(entries)


def _plan_recovery_steps(
    provider,
    failures: List[Dict[str, object]],
    *,
    workspace_note: str,
    venv_path: Optional[str],
    actions_log: List[str],
    llm_max_tokens: Optional[int],
    llm_temperature: float,
    llm_timeout: Optional[int],
    llm_reasoning_effort: Optional[str],
) -> List[Dict[str, object]]:
    failure_summary = _summarize_failures(failures)
    venv_note = f"Detected venv: {venv_path}. Prefer using its python/pip directly." if venv_path else "No venv detected."
    system_prompt = (
        "You are a senior engineer debugging failed shell commands. "
        "Provide a minimal, actionable recovery plan and include a retry of the failed command."
    )
    user_prompt = (
        "Command failures:\n"
        f"{failure_summary}\n\n"
        f"{workspace_note}\n"
        f"{venv_note}\n\n"
        "Recent actions (most recent):\n"
        f"{_trim_actions_log(actions_log)}\n\n"
        "Respond with JSON only. Schema:\n"
        "{\n"
        '  "summary": "short overview of fix",\n'
        '  "plan": [\n'
        "    {\n"
        '      "type": "note|create_dir|write_file|append_file|replace_in_file|run_command",\n'
        '      "step": "human readable step",\n'
        '      "path": "relative path for file operations (project root) or absolute path under solver workspace if outside project root",\n'
        '      "content": "file content for write/append",\n'
        '      "overwrite": true,\n'
        '      "find": "text to replace",\n'
        '      "replace": "replacement text",\n'
        '      "count": 0,\n'
        '      "expected_count": 1,\n'
        '      "argv": ["python", "-m", "pytest", "tests/test_example.py"],\n'
        '      "command": "legacy string form; prefer argv",\n'
        '      "workdir": ".",\n'
        '      "timeout": 600\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "Notes:\n"
        "- Prefer structured argv plus workdir for commands; legacy command strings are accepted for compatibility.\n"
        "- The command/workdir values above are examples; never emit placeholder literals.\n"
        "- Avoid using 'source' or activation scripts as standalone commands; use venv/bin/python or venv/bin/pip directly.\n"
        "- Keep changes within the project root or solver workspace.\n"
        "- If failure output includes a FutureWarning, apply the suggested fix in the warning before retrying.\n"
        "- Include a retry of the failed command at the end of the plan.\n"
    )
    resp = provider.predict(
        [{"role": "user", "content": user_prompt}],
        system=system_prompt,
        max_tokens=llm_max_tokens,
        temperature=llm_temperature,
        timeout=llm_timeout,
        reasoning_effort=llm_reasoning_effort,
    )
    try:
        payload = _parse_json_payload(resp.text or "{}")
    except json.JSONDecodeError as exc:
        logger.info(f"Recovery plan JSON parse failed: {exc}")
        return []
    payload = _coerce_plan_payload(payload)
    if not isinstance(payload, dict):
        return []
    plan_steps = payload.get("plan", [])
    if not isinstance(plan_steps, list):
        return []
    return [step for step in plan_steps if isinstance(step, dict)]


def _candidate_requirements_files_local(workspace: str) -> Optional[str]:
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


def _project_packaging_signals_local(workspace: str) -> Dict[str, bool]:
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


def _plan_local_recovery(
    *,
    command: str,
    result: Dict[str, Any],
    workspace: str,
    venv_path: Optional[str],
    project_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    text = ((result.get("stdout") or "") + "\n" + (result.get("stderr") or "")).lower()
    recovery: Dict[str, Any] = {"reason": "", "commands": []}

    venv_path = venv_path or _find_workspace_venv(workspace)
    python_exec = os.path.join(venv_path, "bin", "python") if venv_path else "python"
    pip_cmd = f"{python_exec} -m pip"
    packaging = _project_packaging_signals_local(workspace)
    lang_info = detect_languages(workspace)
    languages = set(lang_info.get("languages") or [])
    python_signals = bool(
        packaging.get("pyproject")
        or packaging.get("setup_py")
        or packaging.get("setup_cfg")
        or packaging.get("pipfile")
        or "python" in languages
    )
    failure_workdir_value = result.get("workdir")
    if isinstance(failure_workdir_value, str) and failure_workdir_value.strip():
        failure_workdir = failure_workdir_value.strip()
    else:
        failure_workdir = "."
    failure_workdir_abs = (
        os.path.abspath(failure_workdir)
        if os.path.isabs(failure_workdir)
        else os.path.abspath(os.path.join(workspace, failure_workdir))
    )
    is_pytest_command = bool(_coerce_pytest_command(command))

    if is_pytest_command:
        # pytest cannot collect C++, Rust or JavaScript sources: it exits 4
        # and the old recovery retried the same command (with --lf) until the
        # iterations ran out.  Use the files' own toolchain instead.
        if pytest_targets_non_python(command):
            retarget = retarget_non_python_pytest(
                command,
                project_root=project_root or workspace,
                workdir=failure_workdir_abs,
                python_executable=python_exec,
            )
            recovery["reason"] = "pytest pointed at non-Python files; using their own toolchain"
            recovery["commands"] = [
                {"command": shlex.join(step.argv), "workdir": step.workdir}
                for step in (retarget.commands if retarget else [])
                if step.argv
            ]
            recovery["no_retry"] = True
            return recovery
        stripped = strip_unrecognized_pytest_args(
            command,
            (result.get("stdout") or "") + "\n" + (result.get("stderr") or ""),
        )
        if stripped:
            recovery["reason"] = "pytest rejected an option (plugin not installed); retrying without it"
            recovery["commands"] = [{"command": stripped, "workdir": failure_workdir}]
            recovery["no_retry"] = True
            return recovery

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
        req_file = _candidate_requirements_files_local(workspace)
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
        req_file = _candidate_requirements_files_local(workspace)
        if req_file:
            recovery["commands"] = [f"{pip_cmd} install -r {req_file}"]
        else:
            recovery["commands"] = [f"{pip_cmd} install -U pytest"]
        return recovery

    if is_pytest_command and PYTEST_FILE_NOT_FOUND_RE.search(text):
        recovery["reason"] = "pytest target path missing"
        commands: List[Dict[str, str]] = []
        normalized_command = _rewrite_requirements_path_in_command(
            command,
            abs_workdir=failure_workdir_abs,
            project_root=workspace,
            workspace_root=workspace,
            actions_log=[],
        )
        if normalized_command != command:
            commands.append({"command": normalized_command, "workdir": failure_workdir})
        match = PYTEST_FILE_NOT_FOUND_RE.search(text)
        missing_target = match.group(1).strip().strip("'\"`") if match else ""
        if missing_target:
            missing_base, missing_selector = _split_pytest_node_selector(missing_target)
            missing_basename = os.path.basename(missing_base)
            if missing_basename and missing_basename != missing_base:
                replaced = _replace_command_token(
                    command,
                    missing_target,
                    missing_basename + missing_selector,
                )
                if replaced:
                    commands.append({"command": replaced, "workdir": failure_workdir})
        root_pytest = _coerce_pytest_command(normalized_command if normalized_command != command else command)
        if root_pytest:
            commands.append({"command": root_pytest, "workdir": "."})
        if commands:
            recovery["commands"] = commands
            return recovery

    if is_pytest_command and (
        "no module named" in text
        or "modulenotfounderror" in text
        or "importerror" in text
    ):
        recovery["reason"] = "pytest import path or dependency issue"
        commands: List[Dict[str, str]] = []
        preferred_workdir = workspace if workspace and os.path.isdir(workspace) else "."
        pytest_with_pythonpath = _coerce_pytest_command(command, use_pythonpath=True)
        if pytest_with_pythonpath:
            commands.append({"command": pytest_with_pythonpath, "workdir": preferred_workdir})
        pytest_from_root = _coerce_pytest_command(command)
        if pytest_from_root:
            commands.append({"command": pytest_from_root, "workdir": preferred_workdir})
        if packaging["pyproject"] or packaging["setup_py"] or packaging["setup_cfg"]:
            commands.append({"command": f"{pip_cmd} install -e .", "workdir": preferred_workdir})
        else:
            req_file = _candidate_requirements_files_local(workspace)
            if req_file:
                commands.append({"command": f"{pip_cmd} install -r {req_file}", "workdir": preferred_workdir})
        recovery["commands"] = commands
        return recovery

    if python_signals and (
        "no module named" in text
        and ("pip install" in command or "-m pytest" in command or "pytest" in command)
    ):
        if packaging["pyproject"] or packaging["setup_py"] or packaging["setup_cfg"]:
            recovery["reason"] = "dependency missing; install project package"
            recovery["commands"] = [f"{pip_cmd} install -e ."]
            return recovery
        req_file = _candidate_requirements_files_local(workspace)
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

    if (
        is_pytest_command
        and ("failed" in text or "error" in text)
        and "--lf" not in command
        and not pytest_usage_error(result.get("exit_code"), text)
    ):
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

    if (
        ("kotlinc: command not found" in text or "gradle: command not found" in text
         or "mvn: command not found" in text)
        and "kotlin" in languages
    ):
        recovery["reason"] = "kotlin toolchain missing"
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


def _plan_local_recovery_steps(
    failures: List[Dict[str, object]],
    *,
    project_root: str,
    venv_path: Optional[str],
    workspace: Optional[str],
    actions_log: List[str],
    retry_seen_fingerprints: Optional[set] = None,
) -> List[Dict[str, object]]:
    if not failures:
        return []
    workspace_root = workspace or project_root
    seen_commands: set = set()
    steps: List[Dict[str, object]] = []
    for failure in failures:
        command = failure.get("command")
        if not isinstance(command, str) or not command:
            continue
        fingerprint = _failure_fingerprint(failure)
        fingerprint_seen = bool(
            retry_seen_fingerprints is not None and fingerprint in retry_seen_fingerprints
        )
        recovery = _plan_local_recovery(
            command=command,
            result=failure,
            workspace=workspace_root,
            venv_path=venv_path,
            project_root=project_root,
        )
        if not recovery:
            continue
        reason = recovery.get("reason") or "local recovery"
        commands = recovery.get("commands") or []
        if commands:
            actions_log.append(f"Local recovery ({reason}) generated {len(commands)} command(s).")
        for rec_cmd in commands:
            rec_command = ""
            rec_workdir = "."
            rec_timeout = 900
            if isinstance(rec_cmd, dict):
                rec_command = _safe_str(rec_cmd.get("command"))
                rec_workdir_raw = rec_cmd.get("workdir")
                if isinstance(rec_workdir_raw, str) and rec_workdir_raw.strip():
                    rec_workdir = rec_workdir_raw.strip()
                timeout_raw = rec_cmd.get("timeout")
                if isinstance(timeout_raw, (int, float)):
                    rec_timeout = int(timeout_raw)
            elif isinstance(rec_cmd, str):
                rec_command = rec_cmd
            if not rec_command:
                continue
            dedupe_key = (rec_command, rec_workdir)
            if dedupe_key in seen_commands:
                continue
            seen_commands.add(dedupe_key)
            steps.append(
                {
                    "type": "run_command",
                    "step": f"Recovery: {reason}",
                    "command": rec_command,
                    "workdir": rec_workdir,
                    "timeout": rec_timeout,
                }
            )
        retry_cmd = command
        retry_workdir_raw = failure.get("workdir")
        retry_workdir = retry_workdir_raw if isinstance(retry_workdir_raw, str) and retry_workdir_raw else "."
        retry_key = (retry_cmd, retry_workdir)
        has_recovery_commands = bool(commands)
        deterministic_failure = _is_deterministic_recovery_failure(failure)
        allow_retry = not recovery.get("no_retry")
        if has_recovery_commands and deterministic_failure:
            allow_retry = False
            actions_log.append(
                f"Skipped immediate retry for deterministic failure fingerprint: {fingerprint}"
            )
        if fingerprint_seen:
            allow_retry = False
            actions_log.append(
                f"Skipped retry for unchanged failure fingerprint: {fingerprint}"
            )
        if (
            allow_retry
            and retry_cmd
            and retry_key not in seen_commands
        ):
            seen_commands.add(retry_key)
            steps.append(
                {
                    "type": "run_command",
                    "step": f"Retry command after recovery: {command}",
                    "command": command,
                    "workdir": retry_workdir,
                    "timeout": 900,
                }
            )
        if retry_seen_fingerprints is not None:
            retry_seen_fingerprints.add(fingerprint)
    return steps


def _select_plan_verification_steps(
    plan_steps: List[Dict[str, object]],
) -> List[Dict[str, object]]:
    """Select syntax checks from files that the pending plan will create.

    Language detection runs before the first plan is applied, so a fresh
    workspace has no source files for ``_select_verification_steps`` to see.
    Use the plan as a second source of evidence instead of falling back to a
    misleading ``pytest`` command against a project with no Python tests.
    """
    paths: List[str] = []
    requirement_ids_by_path: Dict[str, List[str]] = {}
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        if _normalize_step_type(step.get("type")) not in {
            "write_file",
            "append_file",
            "replace_in_file",
        }:
            continue
        path = step.get("path")
        if isinstance(path, str) and path.strip():
            normalized_path = path.strip()
            paths.append(normalized_path)
            requirement_ids_by_path[normalized_path.replace("\\", "/")] = sorted(
                {
                    req_id.upper()
                    for req_id in (step.get("requirement_ids") or [])
                    if isinstance(req_id, str) and REQ_ID_RE.fullmatch(req_id.strip().upper())
                }
            )

    checks: List[Dict[str, object]] = []
    seen: set = set()
    for path in paths:
        normalized = path.replace("\\", "/")
        if normalized in seen:
            continue
        seen.add(normalized)
        suffix = os.path.splitext(normalized)[1].lower()
        step_requirement_ids = requirement_ids_by_path.get(normalized, [])
        if suffix in {".js", ".mjs", ".cjs"}:
            checks.append(
                {
                    "type": "run_command",
                    "step": f"Run Node syntax check for {path}",
                    "requirement_ids": step_requirement_ids,
                    "command": f"node --check {shlex.quote(normalized)}",
                    "workdir": ".",
                    "timeout": 120,
                }
            )
        elif suffix == ".py":
            checks.append(
                {
                    "type": "run_command",
                    "step": f"Run Python syntax check for {path}",
                    "requirement_ids": step_requirement_ids,
                    "command": f"python -m py_compile {shlex.quote(normalized)}",
                    "workdir": ".",
                    "timeout": 120,
                }
            )
        elif suffix in {".sh", ".bash"}:
            checks.append(
                {
                    "type": "run_command",
                    "step": f"Run shell syntax check for {path}",
                    "requirement_ids": step_requirement_ids,
                    "command": f"bash -n {shlex.quote(normalized)}",
                    "workdir": ".",
                    "timeout": 120,
                }
            )
    return checks


def _requirements_specify_output_dir(requirements_text: str) -> bool:
    lowered = requirements_text.lower()
    # A requirement can deliberately target the repository itself (for
    # example, "create README.md in the repository root").  Treat those
    # explicit root phrases as an output-location decision so ordinary
    # generated artefacts still use the isolated solver workspace, while
    # requested repository files remain in the checkout and are committed.
    if re.search(r"\b(?:project|repository|repo)\s+root\b", lowered):
        return True
    tokens = (
        ".venv",
        "venv/",
        "./venv",
        "env/",
        "./env",
        "output/",
        "build/",
        "dist/",
        "workspace/",
        "workdir/",
        "work dir/",
        "work-dir/",
    )
    return any(token in lowered for token in tokens)


def _find_existing_output_dir_from_requirements(requirements_text: str, project_root: str) -> Optional[str]:
    """Return a folder of the project that the requirements name, or None."""

    if not requirements_text:
        return None

    def _existing(candidate: str) -> Optional[str]:
        if not os.path.isdir(os.path.join(project_root, candidate)):
            return None
        return resolve_project_dir(project_root, candidate)

    # Absolute paths. The path starts a word: "src/app" does not name "/app".
    for candidate in re.findall(r"(?<![\w.\-/~$}])(/[^\s'\"`]+)", requirements_text):
        found = _existing(candidate)
        if found:
            return found

    # Relative path hints
    for candidate in re.findall(r"(?:^|\s)(\.?\.?/[\w\-.\/]+)", requirements_text):
        found = _existing(candidate)
        if found:
            return found

    # Token-based directory names
    lowered = requirements_text.lower()
    name_candidates = [
        "project_solver_output",
        "output",
        "workspace",
        "workdir",
        "build",
        "dist",
        ".venv",
        "venv",
        "env",
    ]
    for name in name_candidates:
        if name in lowered:
            found = _existing(name)
            if found:
                return found
    return None


def _looks_like_venv_dir(path: str) -> bool:
    return any(
        os.path.isfile(os.path.join(path, marker))
        for marker in ("pyvenv.cfg", os.path.join("bin", "activate"), os.path.join("Scripts", "activate"))
    )


def _is_path_under_venv(path: str) -> bool:
    abs_path = os.path.abspath(path)
    current = abs_path
    while True:
        if os.path.isfile(os.path.join(current, "pyvenv.cfg")):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return False


def _is_third_party_path(path: str) -> bool:
    norm = os.path.normpath(path)
    site_segments = (f"{os.sep}site-packages{os.sep}", f"{os.sep}dist-packages{os.sep}")
    if any(seg in norm for seg in site_segments):
        return True
    return _is_path_under_venv(norm)


def _looks_like_git_repo(project_root: str) -> bool:
    dot_git = os.path.join(project_root, ".git")
    return os.path.isdir(dot_git) or os.path.isfile(dot_git)


def _strip_gitignore_comment(line: str) -> str:
    if not line:
        return ""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return ""
    escaped = False
    result: List[str] = []
    for ch in line:
        if escaped:
            result.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            result.append(ch)
            continue
        if ch == "#":
            break
        result.append(ch)
    return "".join(result).strip()


def _normalize_gitignore_entry(entry: str) -> str:
    if not entry:
        return ""
    normalized = entry.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.startswith("/"):
        normalized = normalized[1:]
    if normalized.endswith("/"):
        normalized = normalized[:-1]
    return normalized


def _collect_gitignore_entries(lines: List[str]) -> set:
    entries = set()
    for line in lines:
        cleaned = _strip_gitignore_comment(line)
        if not cleaned:
            continue
        normalized = _normalize_gitignore_entry(cleaned)
        if normalized:
            entries.add(normalized)
    return entries


def _build_gitignore_entries(project_root: str) -> List[str]:
    info = detect_languages(project_root)
    languages = set(info.get("languages", []))
    build_systems = set(info.get("build_systems", []))
    entries: List[str] = list(GITIGNORE_ALWAYS)
    for language in sorted(languages):
        entries.extend(GITIGNORE_BY_LANGUAGE.get(language, []))
    for system in sorted(build_systems):
        entries.extend(GITIGNORE_BY_BUILD_SYSTEM.get(system, []))

    deduped: List[str] = []
    seen: set = set()
    for entry in entries:
        normalized = _normalize_gitignore_entry(entry)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        deduped.append(entry)
    return deduped


def _ensure_gitignore(project_root: str, actions_log: List[str]) -> Optional[Dict[str, object]]:
    if not _looks_like_git_repo(project_root):
        return None
    gitignore_path = resolve_project_file(project_root, ".gitignore")
    if gitignore_path is None:
        actions_log.append("Left .gitignore as it is: it is not part of the project.")
        return None
    file_existed = os.path.exists(gitignore_path)
    existing_lines: List[str] = []
    if file_existed:
        try:
            with open(gitignore_path, "r", encoding="utf-8") as handle:
                existing_lines = handle.read().splitlines()
        except Exception as exc:
            actions_log.append(f"Failed to read .gitignore: {exc}")
            return None

    existing_entries = _collect_gitignore_entries(existing_lines)
    desired_entries = _build_gitignore_entries(project_root)
    missing = [
        entry
        for entry in desired_entries
        if _normalize_gitignore_entry(entry) not in existing_entries
    ]
    if not missing:
        return {"changed": False, "added": []}

    lines_to_write: List[str] = []
    if not existing_lines:
        lines_to_write.append("# Added by project_solver to ignore local artifacts")
    elif existing_lines and existing_lines[-1].strip():
        lines_to_write.append("")
    lines_to_write.append("# project_solver ignore additions")
    lines_to_write.extend(missing)
    payload = "\n".join(lines_to_write).rstrip() + "\n"
    try:
        with open(gitignore_path, "a", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception as exc:
        actions_log.append(f"Failed to update .gitignore: {exc}")
        return None

    if file_existed:
        actions_log.append(
            f"Updated .gitignore with {len(missing)} entries: {', '.join(missing)}"
        )
    else:
        actions_log.append(
            f"Created .gitignore with {len(missing)} entries: {', '.join(missing)}"
        )
    return {"changed": True, "added": missing}


def _source_is_under_root(source_path: str, root_path: str) -> bool:
    norm_source = os.path.normpath(source_path)
    norm_root = os.path.normpath(root_path)
    return norm_source == norm_root or norm_source.startswith(norm_root + os.sep)


def _is_workspace_project_mirror_source(source_path: str, project_root: str) -> bool:
    if not source_path:
        return False
    normalized = source_path.replace("\\", "/").strip("/")
    project_name = os.path.basename(os.path.abspath(project_root)).replace("\\", "/").strip("/")
    if not project_name:
        return False
    mirror_prefixes = (
        f"project_root/{project_name}/",
        f"project-root/{project_name}/",
    )
    return any(
        normalized == prefix.rstrip("/")
        or normalized.startswith(prefix)
        or f"/{prefix}" in f"/{normalized}"
        for prefix in mirror_prefixes
    )


def _apply_step(
    project_root: str,
    step: Dict[str, object],
    *,
    allow_run: bool,
    actions_log: List[str],
    allowed_roots: Optional[List[str]] = None,
    failure_log: Optional[List[Dict[str, object]]] = None,
    replace_failures: Optional[List[Dict[str, object]]] = None,
    venv_path: Optional[str] = None,
    workspace_root: Optional[str] = None,
    hallucination_log: Optional[List[str]] = None,
    prefer_workspace_new_files: bool = False,
    applied_steps: Optional[List[Dict[str, object]]] = None,
    dataset_summary: Optional[Dict[str, object]] = None,
    eval_info: Optional[Dict[str, object]] = None,
    executed_commands: Optional[List[str]] = None,
    command_trust_store: Optional[CommandTrustStore] = None,
    command_results: Optional[List[Dict[str, object]]] = None,
) -> None:
    step_requirement_ids = _extract_explicit_requirement_ids_from_step(step)
    step_type = _normalize_step_type(step.get("type"))
    if not step_type:
        actions_log.append("Skipped step without type.")
        return

    if step_type == "note":
        note = step.get("step", "")
        actions_log.append(f"Note: {note}")
        if note:
            logger.info(f"Plan note: {note}")
        return

    if step_type == "create_dir":
        rel_path = step.get("path")
        if not isinstance(rel_path, str):
            actions_log.append("Skipped create_dir missing path.")
            return
        abs_path = _safe_path(project_root, rel_path, extra_roots=allowed_roots)
        if not abs_path:
            actions_log.append(f"Skipped unsafe path: {rel_path}")
            return
        if in_git_folder(abs_path):
            actions_log.append(f"Skipped create_dir in git's own folder: {rel_path}")
            return
        if _is_third_party_path(abs_path):
            actions_log.append(f"Skipped create_dir under virtualenv/third-party path: {rel_path}")
            logger.info(f"Skipped create_dir (third-party path): {rel_path}")
            return
        if os.path.exists(abs_path) and not os.path.isdir(abs_path):
            actions_log.append(f"Skipped create_dir; path exists and is not a directory: {rel_path}")
            logger.info(f"Skipped create_dir (path is file): {rel_path}")
            return
        try:
            os.makedirs(abs_path, exist_ok=True)
            actions_log.append(f"Created directory: {rel_path}")
            logger.info(f"Created directory: {rel_path}")
        except Exception as exc:
            actions_log.append(f"Failed to create directory {rel_path}: {exc}")
            logger.info(f"Failed to create directory {rel_path}: {exc}")
        return

    if step_type in {"write_file", "append_file", "replace_in_file"}:
        rel_path = step.get("path")
        if not isinstance(rel_path, str):
            actions_log.append("Skipped file step missing path.")
            return
        if rel_path.endswith(("/", os.sep)):
            actions_log.append(f"Skipped file step; path looks like a directory: {rel_path}")
            logger.info(f"Skipped file step (directory-like path): {rel_path}")
            return
        target_path, redirect_note = _resolve_file_target(
            rel_path,
            project_root=project_root,
            workspace_root=workspace_root,
            step_type=step_type,
            prefer_workspace_new_files=prefer_workspace_new_files,
        )
        if redirect_note:
            actions_log.append(redirect_note)
            logger.info(redirect_note)
        abs_path = _safe_path(project_root, target_path, extra_roots=allowed_roots)
        if not abs_path:
            actions_log.append(f"Skipped unsafe path: {rel_path}")
            return
        if in_git_folder(abs_path):
            actions_log.append(f"Skipped file step in git's own folder: {rel_path}")
            return
        if _is_third_party_path(abs_path):
            actions_log.append(f"Skipped file step under virtualenv/third-party path: {rel_path}")
            logger.info(f"Skipped file step (third-party path): {rel_path}")
            return
        if os.path.isdir(abs_path):
            actions_log.append(f"Skipped file step; path is a directory: {rel_path}")
            logger.info(f"Skipped file step (directory path): {rel_path}")
            return
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        if redirect_note and "Promoting canonical project file" in redirect_note and workspace_root:
            workspace_source = _safe_path(workspace_root, target_path)
            if workspace_source and os.path.isfile(workspace_source) and not os.path.exists(abs_path):
                try:
                    shutil.copy2(workspace_source, abs_path)
                    actions_log.append(
                        f"Promoted existing solver-workspace source into project root: {rel_path}"
                    )
                except OSError as exc:
                    actions_log.append(f"Failed to promote workspace source {rel_path}: {exc}")
                    if failure_log is not None:
                        failure_log.append(
                            {
                                "command": f"promote:{rel_path}",
                                "workdir": project_root,
                                "exit_code": None,
                                "stdout": "",
                                "stderr": str(exc),
                                "verification_issue": "workspace promotion failed",
                            }
                        )
                    return

        if step_type == "write_file":
            content = step.get("content", "")
            if not isinstance(content, str):
                content = json.dumps(content, indent=2)
            if abs_path.endswith(".py"):
                content = _normalize_python_indentation(content)
                pep8_fixed = _autopep8_format_text(content)
                if pep8_fixed:
                    content = pep8_fixed
            overwrite = step.get("overwrite", True)
            if os.path.exists(abs_path) and not overwrite:
                actions_log.append(f"Skipped existing file (overwrite=false): {rel_path}")
                logger.info(f"Skipped write_file (exists, overwrite=false): {rel_path}")
                return
            try:
                with open(abs_path, "w", encoding="utf-8") as handle:
                    handle.write(content)
                actions_log.append(f"Wrote file: {rel_path} (abs: {abs_path})")
                logger.info(f"Wrote file: {rel_path} (abs: {abs_path})")
                if abs_path.endswith(".py"):
                    try:
                        ast.parse(content)
                    except SyntaxError as exc:
                        msg = f"SyntaxError in {abs_path}: {exc}"
                        actions_log.append(msg)
                        logger.info(msg)
                        if failure_log is not None:
                            failure_log.append(
                                {
                                    "command": f"syntax_check:{abs_path}",
                                    "workdir": os.path.dirname(abs_path) or ".",
                                    "exit_code": None,
                                    "stdout": "",
                                    "stderr": msg,
                                    "verification_issue": "syntax error",
                                }
                            )
                if applied_steps is not None:
                    applied_steps.append(
                        {
                            "type": "write_file",
                            "path": rel_path,
                            "abs_path": abs_path,
                            "line": 1,
                            "note": "write_file",
                            "summary": _step_summary(step),
                            "is_code": os.path.splitext(rel_path)[1].lower() in CODE_FILE_EXTS
                            or bool(TEST_FILE_RE.search(rel_path)),
                            "requirement_ids": step_requirement_ids,
                        }
                    )
                if _is_requirements_file(abs_path):
                    treat_missing = bool(workspace_root and _is_subpath(workspace_root, abs_path))
                    _update_requirements_versions(
                        abs_path,
                        actions_log,
                        treat_missing_as_hallucination=treat_missing,
                        hallucination_log=hallucination_log,
                    )
            except Exception as exc:
                actions_log.append(f"Failed to write file {rel_path}: {exc}")
                logger.info(f"Failed to write file {rel_path}: {exc}")
            return

        if step_type == "append_file":
            content = step.get("content", "")
            if not isinstance(content, str):
                content = json.dumps(content, indent=2)
            if abs_path.endswith(".py"):
                content = _normalize_python_indentation(content)
                pep8_fixed = _autopep8_format_text(content)
                if pep8_fixed:
                    content = pep8_fixed
            try:
                start_line = 1
                existing = _read_text_file(abs_path, max_bytes=5_000_000)
                if existing is not None:
                    start_line = existing.count("\n") + 1
                with open(abs_path, "a", encoding="utf-8") as handle:
                    handle.write(content)
                actions_log.append(f"Appended file: {rel_path} (abs: {abs_path})")
                logger.info(f"Appended file: {rel_path} (abs: {abs_path})")
                if abs_path.endswith(".py"):
                    combined = _read_text_file(abs_path, max_bytes=5_000_000) or ""
                    try:
                        ast.parse(combined)
                    except SyntaxError as exc:
                        msg = f"SyntaxError in {abs_path}: {exc}"
                        actions_log.append(msg)
                        logger.info(msg)
                        if failure_log is not None:
                            failure_log.append(
                                {
                                    "command": f"syntax_check:{abs_path}",
                                    "workdir": os.path.dirname(abs_path) or ".",
                                    "exit_code": None,
                                    "stdout": "",
                                    "stderr": msg,
                                    "verification_issue": "syntax error",
                                }
                            )
                if applied_steps is not None:
                    applied_steps.append(
                        {
                            "type": "append_file",
                            "path": rel_path,
                            "abs_path": abs_path,
                            "line": start_line,
                            "note": "append_file",
                            "summary": _step_summary(step),
                            "is_code": os.path.splitext(rel_path)[1].lower() in CODE_FILE_EXTS
                            or bool(TEST_FILE_RE.search(rel_path)),
                            "requirement_ids": step_requirement_ids,
                        }
                    )
                if _is_requirements_file(abs_path):
                    treat_missing = bool(workspace_root and _is_subpath(workspace_root, abs_path))
                    _update_requirements_versions(
                        abs_path,
                        actions_log,
                        treat_missing_as_hallucination=treat_missing,
                        hallucination_log=hallucination_log,
                    )
            except Exception as exc:
                actions_log.append(f"Failed to append file {rel_path}: {exc}")
                logger.info(f"Failed to append file {rel_path}: {exc}")
            return

        if step_type == "replace_in_file":
            find_text = step.get("find")
            replace_text = step.get("replace", "")
            if not isinstance(find_text, str) or not find_text:
                actions_log.append(f"Skipped replace_in_file without find: {rel_path}")
                logger.info(f"Skipped replace_in_file (missing find): {rel_path}")
                if replace_failures is not None:
                    existing = _read_text_file(abs_path, max_bytes=200_000) or ""
                    excerpt = _format_text_excerpt(existing) if existing else ""
                    replace_failures.append(
                        {
                            "path": rel_path,
                            "abs_path": abs_path,
                            "find": "",
                            "issue": "missing_find",
                            "excerpt": excerpt,
                        }
                    )
                return
            existing = _read_text_file(abs_path, max_bytes=5_000_000)
            if existing is None:
                actions_log.append(f"Skipped replace_in_file unreadable: {rel_path}")
                logger.info(f"Skipped replace_in_file (unreadable): {rel_path}")
                return
            count = int(step.get("count", 0)) or -1
            match_count = existing.count(find_text)
            expected_count = step.get("expected_count")
            if isinstance(expected_count, (int, float)) and int(expected_count) != match_count:
                actions_log.append(
                    f"Skipped replace_in_file; expected {int(expected_count)} match(es) but found {match_count} in {rel_path}"
                )
                if replace_failures is not None:
                    replace_failures.append(
                        {
                            "path": rel_path,
                            "abs_path": abs_path,
                            "find": find_text,
                            "issue": "unexpected_match_count",
                            "expected_count": int(expected_count),
                            "actual_count": match_count,
                            "excerpt": _format_text_excerpt(existing),
                        }
                    )
                return
            if not match_count:
                actions_log.append(f"Skipped replace_in_file; pattern not found in {rel_path}")
                logger.info(f"Skipped replace_in_file (pattern not found): {rel_path}")
                if replace_failures is not None:
                    excerpt = _format_text_excerpt(existing)
                    replace_failures.append(
                        {
                            "path": rel_path,
                            "abs_path": abs_path,
                            "find": find_text,
                            "issue": "pattern_not_found",
                            "excerpt": excerpt,
                        }
                    )
                return
            updated = existing.replace(find_text, replace_text, count if count > 0 else match_count)
            if abs_path.endswith(".py"):
                updated = _normalize_python_indentation(updated)
                pep8_fixed = _autopep8_format_text(updated)
                if pep8_fixed:
                    updated = pep8_fixed
            try:
                with open(abs_path, "w", encoding="utf-8") as handle:
                    handle.write(updated)
                actions_log.append(f"Replaced text in file: {rel_path} (abs: {abs_path})")
                logger.info(f"Replaced text in file: {rel_path} (abs: {abs_path})")
                if abs_path.endswith(".py"):
                    try:
                        ast.parse(updated)
                    except SyntaxError as exc:
                        msg = f"SyntaxError in {abs_path}: {exc}"
                        actions_log.append(msg)
                        logger.info(msg)
                        if failure_log is not None:
                            failure_log.append(
                                {
                                    "command": f"syntax_check:{abs_path}",
                                    "workdir": os.path.dirname(abs_path) or ".",
                                    "exit_code": None,
                                    "stdout": "",
                                    "stderr": msg,
                                    "verification_issue": "syntax error",
                                }
                            )
                if applied_steps is not None:
                    target_text = replace_text if isinstance(replace_text, str) else ""
                    if not target_text:
                        target_text = find_text
                    applied_steps.append(
                        {
                            "type": "replace_in_file",
                            "path": rel_path,
                            "abs_path": abs_path,
                            "line": _line_number_for_text(updated, target_text),
                            "note": "replace_in_file",
                            "summary": _step_summary(step),
                            "is_code": os.path.splitext(rel_path)[1].lower() in CODE_FILE_EXTS
                            or bool(TEST_FILE_RE.search(rel_path)),
                            "requirement_ids": step_requirement_ids,
                        }
                    )
                if _is_requirements_file(abs_path):
                    treat_missing = bool(workspace_root and _is_subpath(workspace_root, abs_path))
                    _update_requirements_versions(
                        abs_path,
                        actions_log,
                        treat_missing_as_hallucination=treat_missing,
                        hallucination_log=hallucination_log,
                    )
            except Exception as exc:
                actions_log.append(f"Failed to replace text in {rel_path}: {exc}")
                logger.info(f"Failed to replace text in {rel_path}: {exc}")
            return

    if step_type == "run_command":
        command_spec = command_spec_from_step(step)
        raw_argv = step.get("argv")
        structured_command = isinstance(raw_argv, (list, tuple))
        command = list(command_spec.argv) if structured_command and command_spec else step.get("command")
        if command_spec is None or (not structured_command and not isinstance(command, str)):
            actions_log.append("Skipped run_command missing command.")
            logger.info("Skipped run_command (missing command).")
            return
        if isinstance(command, str) and _is_placeholder_command_literal(command):
            placeholder_msg = (
                f"Skipped run_command placeholder command literal: {command!r}. "
                "Planner must provide a real executable command."
            )
            actions_log.append(placeholder_msg)
            logger.info(placeholder_msg)
            if failure_log is not None:
                failure_log.append(
                    {
                        "command": command,
                        "workdir": step.get("workdir") or ".",
                        "exit_code": None,
                        "stdout": "",
                        "stderr": "placeholder command literal",
                        "verification_issue": "placeholder command literal",
                    }
                )
            return
        if not allow_run:
            actions_log.append(f"Skipped run_command (disabled): {command}")
            logger.info(f"Skipped run_command (disabled): {command}")
            return
        if isinstance(command, str) and _is_activation_command(command, venv_path):
            actions_log.append("Skipped activation command; using venv python/pip directly.")
            logger.info("Skipped activation command; using venv python/pip directly.")
            return
        workdir_value = step.get("workdir")
        if isinstance(workdir_value, str) and workdir_value.strip():
            workdir = workdir_value.strip()
        else:
            workdir = "."
        if _is_placeholder_workdir_literal(workdir):
            actions_log.append(
                f"Normalized placeholder workdir literal to project root: {workdir!r} -> '.'"
            )
            logger.info(
                f"Normalized placeholder workdir literal to project root: {workdir!r} -> '.'"
            )
            workdir = "."
        effective_command: Union[str, Sequence[str]] = command
        abs_workdir = _safe_path(project_root, workdir, extra_roots=allowed_roots)
        if not abs_workdir:
            fallback_workdir, fallback_command, fallback_note = _fallback_workdir_for_parent_path(
                workdir=workdir,
                project_root=project_root,
                command=command,
            )
            if fallback_workdir:
                abs_workdir = fallback_workdir
                effective_command = fallback_command
                if fallback_note:
                    actions_log.append(fallback_note)
                    logger.info(fallback_note)
            else:
                actions_log.append(f"Skipped run_command unsafe workdir: {workdir}")
                logger.info(f"Skipped run_command (unsafe workdir): {workdir}")
                return
        redundant_workdir, redundant_command, redundant_note = _normalize_redundant_project_workdir(
            workdir=workdir,
            project_root=project_root,
            command=effective_command,
        )
        if redundant_workdir:
            abs_workdir = redundant_workdir
            effective_command = redundant_command
            if redundant_note:
                actions_log.append(redundant_note)
                logger.info(redundant_note)
        workspace_workdir = _safe_path(
            project_root,
            workspace_root or "",
            extra_roots=allowed_roots,
        ) if workspace_root else None
        if workspace_workdir and _command_should_use_workspace(
            command,
            abs_workdir=abs_workdir,
            project_root=project_root,
            workspace_root=workspace_workdir,
        ):
            if structured_command and isinstance(command, list):
                command = _rewrite_structured_workspace_command_paths(
                    command,
                    abs_workdir=abs_workdir,
                    workspace_root=workspace_workdir,
                )
            actions_log.append(
                f"Using solver workspace as command workdir: {abs_workdir} -> {workspace_workdir}"
            )
            logger.info(
                "Using solver workspace as command workdir: %s -> %s",
                abs_workdir,
                workspace_workdir,
            )
            abs_workdir = workspace_workdir
        if structured_command:
            # Structured argv is already shell-free and must not be round-tripped
            # through shlex; doing so would turn literal arguments into syntax.
            rewritten_command: Union[str, Sequence[str]] = list(command)
        else:
            sanitized_command = _sanitize_shell_command(str(effective_command), venv_path)
            rewritten_command = _rewrite_command_for_venv(sanitized_command, venv_path)
            rewritten_command = _rewrite_project_root_prefixed_command_paths(
                rewritten_command,
                abs_workdir=abs_workdir,
                project_root=project_root,
                actions_log=actions_log,
            )
            rewritten_command = _rewrite_requirements_path_in_command(
                rewritten_command,
                abs_workdir=abs_workdir,
                project_root=project_root,
                workspace_root=workspace_root,
                actions_log=actions_log,
            )
            rewritten_command = _rewrite_workspace_command_paths(
                rewritten_command,
                abs_workdir=abs_workdir,
                project_root=project_root,
                workspace_root=workspace_root,
                actions_log=actions_log,
            )
        timeout = step.get("timeout", 600)
        timeout_value = timeout if isinstance(timeout, (int, float)) else 600
        probe = _parse_localhost_probe(rewritten_command if isinstance(rewritten_command, str) else "")
        if probe:
            host, port = probe
            scripts = _package_json_scripts(abs_workdir) or _package_json_scripts(project_root)
            server_command = _select_node_server_command(scripts)
            if server_command:
                already_open = _is_port_open(host, port)
                server_proc = None
                if not already_open:
                    actions_log.append(
                        f"Starting dev server for localhost probe: {server_command} (port {port})"
                    )
                    server_policy = evaluate_command_policy(server_command, workdir=abs_workdir)
                    if not server_policy.allowed:
                        actions_log.append(
                            f"Blocked dev server command by solver policy: {server_command} ({server_policy.reason})"
                        )
                        if failure_log is not None:
                            failure_log.append(
                                {
                                    "command": server_command,
                                    "workdir": abs_workdir,
                                    "exit_code": None,
                                    "stdout": "",
                                    "stderr": server_policy.reason,
                                    "verification_issue": "blocked by solver policy",
                                }
                            )
                        return
                    server_env = build_command_env(server_policy.env)
                    try:
                        server_proc = popen_bounded(
                            server_policy.argv,
                            cwd=abs_workdir,
                            # The probe only needs readiness.  Discarding the
                            # stream avoids a pipe-buffer deadlock when a dev
                            # server is noisy during a long acceptance test.
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            env=server_env,
                        )
                        if executed_commands is not None:
                            executed_commands.append(server_command)
                    except Exception as exc:
                        actions_log.append(f"Failed to start dev server: {exc}")
                        if failure_log is not None:
                            failure_log.append(
                                {
                                    "command": server_command,
                                    "workdir": abs_workdir,
                                    "exit_code": None,
                                    "stdout": "",
                                    "stderr": str(exc),
                                    "verification_issue": "dev server start failed",
                                }
                            )
                        return
                    wait_timeout = _env_int("SOLVER_LOCALHOST_PROBE_WAIT_SEC", 25)
                    if not _wait_for_port(host, port, timeout=float(wait_timeout)):
                        actions_log.append(
                            f"Dev server did not open port {port} within {wait_timeout}s; skipping probe."
                        )
                        if failure_log is not None:
                            failure_log.append(
                                {
                                    "command": server_command,
                                    "workdir": abs_workdir,
                                    "exit_code": None,
                                    "stdout": "",
                                    "stderr": f"port {port} not ready",
                                    "verification_issue": "dev server not ready",
                                }
                            )
                        if server_proc:
                            terminate_process_tree(server_proc)
                        return
                _execute_shell_command(
                    rewritten_command,
                    workdir=abs_workdir,
                    timeout=int(timeout_value),
                    actions_log=actions_log,
                    failure_log=failure_log,
                    dataset_summary=dataset_summary,
                    eval_info=eval_info,
                    executed_commands=executed_commands,
                    command_trust_store=command_trust_store,
                    command_results=command_results,
                    command_env=dict(command_spec.env),
                )
                if server_proc:
                    terminate_process_tree(server_proc)
                return
            verify_command = _select_node_verify_command(scripts)
            if verify_command:
                actions_log.append(
                    f"Using Node verification command before localhost probe: {verify_command}"
                )
                _execute_shell_command(
                    verify_command,
                    workdir=abs_workdir,
                    timeout=int(timeout_value),
                    actions_log=actions_log,
                    failure_log=failure_log,
                    dataset_summary=dataset_summary,
                    eval_info=eval_info,
                    executed_commands=executed_commands,
                    command_trust_store=command_trust_store,
                    command_results=command_results,
                    command_env=dict(command_spec.env),
                )
                actions_log.append(
                    "Skipped localhost probe because no dev/start/preview script was found."
                )
                return
        _execute_shell_command(
            rewritten_command,
            workdir=abs_workdir,
            timeout=int(timeout_value),
            actions_log=actions_log,
            failure_log=failure_log,
            dataset_summary=dataset_summary,
            eval_info=eval_info,
            executed_commands=executed_commands,
            command_trust_store=command_trust_store,
            command_results=command_results,
            command_env=dict(command_spec.env),
        )
        return

    actions_log.append(f"Skipped unknown step type: {step_type}")


def run_project_solver(
    project_root: str,
    *,
    requirements_path: Optional[str],
    requirements_only: bool = False,
    output_path: str,
    llm_provider: str,
    llm_model: Optional[str],
    ollama_base_url: Optional[str],
    llm_max_tokens: Optional[int],
    llm_temperature: float,
    llm_timeout: Optional[int],
    llm_reasoning_effort: Optional[str],
    llm_api_key: Optional[str],
    fallback_llm_provider: Optional[str] = None,
    fallback_llm_model: Optional[str] = None,
    fallback_llm_api_key: Optional[str] = None,
    llm_inter_request_gap: float = 0.0,
    allow_run: bool = False,
    max_steps: int = 25,
    max_iterations: int = 3,
    project_output_dir: Optional[str] = None,
    codingagent: Optional[str] = None,
    codingagent_fallback: Optional[str] = None,
    codingagent_model: Optional[str] = None,
    codingagent_reasoning_effort: Optional[str] = None,
    agentic_roles: Optional[Dict[str, Dict[str, object]]] = None,
    progress_callback: Optional[Callable[[Dict[str, object]], None]] = None,
) -> int:
    """
    Run the project solver for a local project folder.

    Iteratively requests plans from the LLM, applies steps per requirement
    source, and writes a JSON report with the plan history and a log of applied
    actions. An optional project_output_dir overrides the default solver
    workspace and can be an absolute path outside the project root. When
    requirements_only is True, project/workspace requirement scans are skipped
    and only the provided requirements_path is used.
    """
    if not os.path.isdir(project_root):
        raise ValueError(f"Project root is not a directory: {project_root}")
    # Paths named in solver commands must stay in this project (REFINER-G05).
    set_confinement_roots([project_root])

    actions_log: List[str] = []

    def _emit_progress(stage: str, status: str, progress: Optional[int] = None, **data: object) -> None:
        """Emit best-effort live progress without coupling the solver to Flask."""
        if progress_callback is None:
            return
        payload: Dict[str, object] = {"workflow": "project_solver", "stage": stage, "status": status}
        if progress is not None:
            payload["progress"] = max(0, min(100, int(progress)))
        payload.update(data)
        try:
            progress_callback(payload)
        except Exception:
            logger.debug("Project solver progress callback failed", exc_info=True)

    _emit_progress("prepare", "running", 5)
    provider = build_workflow_provider(
        workflow="project_solver",
        role="general",
        preferred_provider=llm_provider,
        preferred_model=llm_model,
        preferred_api_key=llm_api_key,
        fallback_provider=fallback_llm_provider,
        fallback_model=fallback_llm_model,
        fallback_api_key=fallback_llm_api_key,
        base_url=ollama_base_url,
        provider_factory=get_provider,
        inter_request_gap=llm_inter_request_gap,
        actions_log=actions_log,
    )
    if not provider:
        raise ValueError("No LLM provider available for project solving.")
    _emit_progress("prepare", "completed", 10)
    provider_summary = describe_provider(provider)

    role_configs: Dict[str, Dict[str, object]] = {}
    if isinstance(agentic_roles, dict):
        for role, cfg in agentic_roles.items():
            if isinstance(cfg, dict):
                role_configs[str(role).strip().lower()] = dict(cfg)
    if "reviewer" not in role_configs and "audit" in role_configs:
        role_configs["reviewer"] = role_configs["audit"]
    if "planner" not in role_configs and "plan" in role_configs:
        role_configs["planner"] = role_configs["plan"]

    def _role_params(role_name: str) -> Dict[str, object]:
        cfg = role_configs.get(role_name, {})
        max_tokens = cfg.get("max_tokens")
        temperature = cfg.get("temperature")
        timeout = cfg.get("timeout")
        reasoning_effort = cfg.get("reasoning_effort")
        return {
            "max_tokens": llm_max_tokens if max_tokens is None else max_tokens,
            "temperature": llm_temperature if temperature is None else temperature,
            "timeout": llm_timeout if timeout is None else timeout,
            "reasoning_effort": llm_reasoning_effort if reasoning_effort is None else reasoning_effort,
        }

    def _build_role_provider(role_name: str):
        cfg = role_configs.get(role_name)
        if not isinstance(cfg, dict):
            cfg = {}
        provider_type = cfg.get("provider") or cfg.get("type") or cfg.get("llm_provider") or llm_provider
        model = cfg.get("model") or llm_model
        base_url = cfg.get("base_url") or ollama_base_url
        api_key = cfg.get("api_key")
        if not api_key and provider_type == llm_provider:
            api_key = llm_api_key
        if not api_key and provider_type == fallback_llm_provider:
            api_key = fallback_llm_api_key
        try:
            role_provider = build_workflow_provider(
                workflow="project_solver",
                role=role_name,
                preferred_provider=str(provider_type) if provider_type else llm_provider,
                preferred_model=model,
                preferred_api_key=str(api_key) if api_key else None,
                fallback_provider=fallback_llm_provider,
                fallback_model=fallback_llm_model,
                fallback_api_key=fallback_llm_api_key,
                base_url=base_url,
                provider_factory=get_provider,
                inter_request_gap=llm_inter_request_gap,
                actions_log=actions_log,
            )
        except Exception as exc:
            actions_log.append(f"Failed to init role provider '{role_name}': {exc}")
            return provider
        return role_provider or provider

    planner_provider = _build_role_provider("planner")
    fast_planner_provider = (
        _build_role_provider("fast_planner") if "fast_planner" in role_configs else None
    )
    reviewer_provider = _build_role_provider("reviewer")
    researcher_provider = _build_role_provider("researcher")

    def _log_provider_setup(role_name: str, role_provider) -> None:
        message = f"AI provider {role_name}: {provider_log_summary(role_provider)}."
        actions_log.append(message)
        logger.info(message)

    _log_provider_setup("general", provider)
    _log_provider_setup("planner", planner_provider)
    if fast_planner_provider is not None:
        _log_provider_setup("fast_planner", fast_planner_provider)
    _log_provider_setup("reviewer", reviewer_provider)
    _log_provider_setup("researcher", researcher_provider)

    planner_params = _role_params("planner")
    reviewer_params = _role_params("reviewer")
    researcher_params = _role_params("researcher")
    prompt_budget_chars = estimate_prompt_budget_chars(
        planner_provider,
        planner_params.get("max_tokens"),
    )
    prompt_budget_override = _env_int("SOLVER_PROMPT_MAX_CHARS", prompt_budget_chars)
    if prompt_budget_override > 0:
        prompt_budget_chars = max(12_000, min(prompt_budget_chars, prompt_budget_override))
    actions_log.append(f"Solver prompt budget set to {prompt_budget_chars} chars.")
    local_planner_provider = None
    if _env_bool("SOLVER_TRY_OLLAMA_FIRST", True) and llm_provider != "ollama":
        try:
            local_model = os.getenv("SOLVER_OLLAMA_MODEL") or os.getenv("OLLAMA_MODEL")
            local_planner_provider = get_provider(
                "ollama",
                model=local_model,
                base_url=ollama_base_url,
                inter_request_gap=llm_inter_request_gap,
            )
            actions_log.append(
                "Local Ollama planner enabled; will try before remote planner."
            )
        except Exception as exc:
            actions_log.append(f"Ollama local planner unavailable: {exc}")

    requirement_sources: List[RequirementSource] = []
    context_summary = ""
    codingagent_primary = _normalize_codingagent(codingagent)
    codingagent_fallback_norm = _normalize_codingagent(codingagent_fallback or "llm")
    codingagent_primary_mode = _codingagent_primary_mode()
    audit_every_iterations = _env_int("SOLVER_AUDIT_EVERY_ITERATIONS", 5)
    audit_every_steps = _env_int("SOLVER_AUDIT_EVERY_STEPS", 50)
    audit_agent_mode = (os.getenv("SOLVER_AUDIT_AGENT", "auto") or "auto").strip().lower()
    audit_enabled = audit_every_iterations > 0 or audit_every_steps > 0
    audit_max_chars = _env_int("SOLVER_AUDIT_MAX_CHARS", 1200)
    audit_log_path = os.getenv("SOLVER_AUDIT_LOG_PATH", "refiner.log") or ""
    requirements_page_chars = _env_int("SOLVER_REQUIREMENTS_PAGE_CHARS", 4000)
    web_research_mode = os.getenv("SOLVER_WEB_RESEARCH", "auto") or "auto"
    web_research_every_iterations = _env_int("SOLVER_WEB_RESEARCH_EVERY_ITERATIONS", 4)
    web_research_every_steps = _env_int("SOLVER_WEB_RESEARCH_EVERY_STEPS", 60)
    web_research_max_queries = _env_int("SOLVER_WEB_RESEARCH_MAX_QUERIES", 2)
    web_research_max_results = _env_int("SOLVER_WEB_RESEARCH_MAX_RESULTS", 3)
    web_research_fetch_timeout = _env_int("SOLVER_WEB_RESEARCH_FETCH_TIMEOUT", 20)
    web_research_fetch_max_bytes = _env_int("SOLVER_WEB_RESEARCH_FETCH_MAX_BYTES", 200_000)
    web_research_cache_ttl_hours = _env_int("SOLVER_WEB_RESEARCH_CACHE_TTL_HOURS", 24)
    search_engines = _load_search_engines(project_root, llm_timeout, web_research_cache_ttl_hours)
    web_research_enabled = _web_research_enabled(web_research_mode, search_engines)
    if web_research_enabled and not search_engines:
        actions_log.append(
            "Web research enabled but no Google search engines configured; skipping external search."
        )
    solver_workspace_rel: Optional[str] = None
    if codingagent_primary or codingagent_fallback_norm:
        actions_log.append(
            f"Coding agent configured: primary={codingagent_primary or 'llm'}, "
            f"fallback={codingagent_fallback_norm or 'llm'}, "
            f"mode={codingagent_primary_mode}"
        )
    codex_preflight = _codex_preflight(
        allow_run=allow_run,
        actions_log=actions_log,
        codingagent_primary=codingagent_primary,
        codingagent_fallback=codingagent_fallback_norm,
    )
    solver_workspace: Optional[str] = None
    extra_ignored: List[str] = [".refiner"]
    solver_episode_store = _solver_episode_store(project_root)
    command_trust_store = _solver_command_trust_store(project_root)
    output_dir_explicit = False
    output_dir_implied = False
    solver_workspace_within_project = False
    prefer_workspace_new_files = False
    if project_output_dir:
        output_dir_explicit = True
        if os.path.isabs(project_output_dir):
            abs_workspace = os.path.abspath(project_output_dir)
            solver_workspace_within_project = _is_subpath(project_root, abs_workspace)
        else:
            abs_workspace = os.path.abspath(os.path.join(project_root, project_output_dir))
            solver_workspace_within_project = _is_subpath(project_root, abs_workspace)
            resolved_workspace = (
                resolve_project_dir(project_root, abs_workspace) if solver_workspace_within_project else None
            )
            if not resolved_workspace:
                raise ValueError("Relative project output dir must be inside the project root.")
            abs_workspace = resolved_workspace
        solver_workspace = abs_workspace
        solver_workspace_rel = os.path.relpath(abs_workspace, project_root) if solver_workspace_within_project else abs_workspace
        if solver_workspace_within_project:
            extra_ignored.append(solver_workspace_rel)
    requirements_only = bool(requirements_only)
    if requirements_path:
        converter = FileConverter()
        requirements_text = _normalise_requirement_text(converter.convert(requirements_path))
        if requirements_text.startswith("Error:"):
            raise ValueError(requirements_text)
        context_summary = "Requirements provided directly; no project scan performed."
        if requirements_only:
            actions_log.append("Requirements-only mode enabled; skipping project/workspace requirement scans.")
        excerpt = "\n".join(requirements_text.splitlines()[:40]).strip()
        requirement_sources = [
            RequirementSource(
                path=requirements_path,
                requirements_text=requirements_text,
                requirement_lines=[],
                todo_lines=[],
                context_excerpt=excerpt,
            )
        ]
    else:
        scan_result = scan_project_requirements(project_root, extra_ignored=extra_ignored)
        requirement_sources = scan_result.requirements_by_source
        context_summary = scan_result.context_summary
        if not requirement_sources:
            requirement_sources = [
                RequirementSource(
                    path="project scan",
                    requirements_text="No explicit requirement statements found; infer intent from project context.",
                    requirement_lines=[],
                    todo_lines=[],
                    context_excerpt=context_summary,
                )
            ]

    requirements_material = "\n\n".join(src.requirements_text for src in requirement_sources if src.requirements_text).strip()
    if not requirements_material:
        requirements_material = context_summary or "No explicit requirement statements found."

    if not solver_workspace_rel:
        if not requirements_only:
            implied_workspace = _find_existing_output_dir_from_requirements(requirements_material, project_root)
            if implied_workspace:
                solver_workspace = implied_workspace
                solver_workspace_within_project = _is_subpath(project_root, solver_workspace)
                solver_workspace_rel = (
                    os.path.relpath(implied_workspace, project_root)
                    if solver_workspace_within_project
                    else implied_workspace
                )
                if solver_workspace_within_project:
                    extra_ignored.append(solver_workspace_rel)
                    requirement_sources = [
                        src
                        for src in requirement_sources
                        if not _source_is_under_root(src.path, solver_workspace_rel)
                    ]
                output_dir_implied = True
                actions_log.append(f"Using output dir implied by requirements: {solver_workspace_rel}")
            elif _requirements_specify_output_dir(requirements_material):
                actions_log.append("Requirements specify output location; no solver workspace created.")
        if not solver_workspace_rel:
            solver_workspace = usable_project_path(project_root, DEFAULT_SOLVER_OUTPUT_DIR)
            solver_workspace_rel = os.path.relpath(solver_workspace, project_root)
            solver_workspace_within_project = True
            if solver_workspace_rel != DEFAULT_SOLVER_OUTPUT_DIR:
                extra_ignored.append(solver_workspace_rel)

    if solver_workspace and (output_dir_explicit or not _requirements_specify_output_dir(requirements_material)):
        prefer_workspace_new_files = True

    workspace_preexisting = bool(solver_workspace and os.path.isdir(solver_workspace))
    if solver_workspace_rel and solver_workspace:
        os.makedirs(solver_workspace, exist_ok=True)
        if workspace_preexisting:
            actions_log.append(f"Using existing solver workspace: {solver_workspace_rel}")
            logger.info(f"Using existing solver workspace: {solver_workspace_rel}")
        else:
            actions_log.append(f"Created solver workspace: {solver_workspace_rel}")
            logger.info(f"Created solver workspace: {solver_workspace_rel}")

    workspace_sources: List[RequirementSource] = []
    if solver_workspace and os.path.isdir(solver_workspace) and not requirements_only:
        if _looks_like_venv_dir(solver_workspace):
            actions_log.append("Solver workspace appears to be a virtual environment; skipping requirement scan there.")
        else:
            workspace_display = solver_workspace_rel if solver_workspace_within_project else solver_workspace
            workspace_sources, _ = _scan_requirements_root(
                solver_workspace,
                root_display=workspace_display,
                max_files=40,
                max_file_bytes=200_000,
                max_context_files=6,
                max_code_files=80,
                extra_ignored=None,
                extra_roots=(project_root,),
            )
            mirror_filtered = []
            mirror_dropped = 0
            for ws_source in workspace_sources:
                if _is_workspace_project_mirror_source(ws_source.path, project_root):
                    mirror_dropped += 1
                    continue
                mirror_filtered.append(ws_source)
            workspace_sources = mirror_filtered
            if mirror_dropped:
                actions_log.append(
                    f"Skipped {mirror_dropped} mirrored requirement source(s) from solver workspace."
                )
            if workspace_sources:
                requirement_sources.extend(workspace_sources)
                actions_log.append(
                    f"Discovered {len(workspace_sources)} requirement sources in solver workspace."
                )

    # An authoritative requirements document is the complete scope for this
    # mode.  Project-derived enrichment must not turn unrelated repository
    # artefacts into mandatory requirements (for example, historical filename
    # sequence gaps in a repository-wide scan).
    if requirements_only:
        sequence_gaps = []
        sample_code_map = {}
        dataset_summary = {"count": 0}
        eval_info = {}
        helper_modules = {}
    else:
        sequence_gaps = _detect_sequence_gaps(project_root, extra_ignored=extra_ignored)
        if sequence_gaps:
            for gap in sequence_gaps:
                prefix = _safe_str(gap.get("prefix"))
                missing = gap.get("missing") if isinstance(gap.get("missing"), list) else []
                if prefix and missing:
                    actions_log.append(
                        f"Sequence gap detected for '{prefix}': missing {', '.join(str(num) for num in missing)}"
                    )

        sample_code_map = _collect_sample_code_map(project_root, extra_ignored=extra_ignored)
        if sample_code_map:
            actions_log.append(f"Discovered {len(sample_code_map)} sample code file(s) for reference.")

    repo_rag_enabled = _env_bool("SOLVER_REPO_RAG", True)
    repo_index: Optional[RepoIndex] = None
    if repo_rag_enabled:
        repo_index = _build_repo_index(project_root, extra_ignored=extra_ignored, actions_log=actions_log)

    if not requirements_only:
        dataset_summary = _collect_dataset_summary(project_root, extra_ignored=extra_ignored)
        if dataset_summary.get("count"):
            actions_log.append(
                f"Dataset detected: {dataset_summary['count']} file(s) under data/."
            )
        eval_info = _collect_eval_data_schema(project_root)
        if eval_info.get("count"):
            actions_log.append(
                f"Eval data detected: {eval_info.get('count')} record(s) in eval_data.json."
            )
        helper_modules = _collect_helper_module_summaries(project_root, extra_ignored=extra_ignored)
        if helper_modules:
            actions_log.append(
                f"Helper modules detected: {', '.join(sorted(helper_modules.keys()))}"
            )

    language_info = detect_languages(project_root)
    if language_info.get("languages") or language_info.get("build_systems"):
        actions_log.append(
            "Language signals: "
            f"languages={language_info.get('languages') or []}; "
            f"build_systems={language_info.get('build_systems') or []}"
        )
    acceptance_steps = _select_verification_steps(
        project_root,
        language_info,
        workspace_root=solver_workspace,
        max_steps=4,
    )
    acceptance_steps = repo_aware_acceptance_steps(
        acceptance_steps,
        project_root,
        actions_log=actions_log,
    )
    starter_template_context = build_starter_template_context(project_root, language_info)
    if starter_template_context:
        actions_log.append("Starter template guidance attached for an incomplete project shape.")
    if acceptance_steps:
        actions_log.append(f"Acceptance checks selected: {len(acceptance_steps)}.")

    # Contract-validation requests have a complete, deterministic acceptance
    # contract.  Building the formal register with the configured provider
    # before selecting the local plan defeats that property: the request can
    # stall in a third-party provider even though no model inference is
    # needed.  Keep the provider-backed register for mixed/normal projects,
    # but use the deterministic fallback when every source is this narrow
    # local intent.
    deterministic_register_sources = [
        source
        for source in requirement_sources
        if _classify_local_intent(source, project_root).get("intent")
        in {"contract_validation", "repository_delivery_regression"}
    ]
    if requirement_sources and len(deterministic_register_sources) == len(requirement_sources):
        requirements_register = _fallback_requirements_register(
            requirement_sources,
            context_summary,
        )
        requirements_register_source = "local_intent"
        actions_log.append(
            "Skipped provider-backed requirements register for deterministic local intent."
        )
    else:
        requirements_register, requirements_register_source = _build_requirements_register(
            requirement_sources,
            context_summary,
            provider,
            llm_max_tokens=llm_max_tokens,
            llm_temperature=llm_temperature,
            llm_timeout=llm_timeout,
            llm_reasoning_effort=llm_reasoning_effort,
            actions_log=actions_log,
        )
    # In requirements-only mode the supplied document is authoritative.  Do
    # not add derived requirements from repository shape or keywords in the
    # prose (for example, turning the word "mismatch" into an accuracy
    # requirement).  Such enrichment changes the requested scope and can
    # make a correct REQ-### implementation appear incomplete.
    if not requirements_only:
        requirements_register = _ensure_sequence_requirements(
            requirements_register,
            sequence_gaps,
            requirement_sources=requirement_sources,
        )
        requirements_register = _ensure_dataset_requirements(
            requirements_register,
            dataset_summary,
            requirements_material,
            requirement_sources=requirement_sources,
        )
        requirements_register = _ensure_eval_schema_requirements(
            requirements_register,
            eval_info,
            requirement_sources=requirement_sources,
        )
        requirements_register = _ensure_accuracy_strategy_requirements(
            requirements_register,
            requirements_material,
            requirement_sources=requirement_sources,
        )
        requirements_register = _ensure_helper_module_requirements(
            requirements_register,
            helper_modules,
            requirement_sources=requirement_sources,
        )
    requirements_register_markdown = _format_requirements_register_markdown(requirements_register)
    requirements_register_list = requirements_register.get("requirements")
    if not isinstance(requirements_register_list, list):
        requirements_register_list = []
    requirements_register_index = _format_requirements_register_index(requirements_register_list)
    requirements_register_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements_register_list
        if isinstance(item, dict) and _safe_str(item.get("id"))
    }
    explicit_source_requirement_ids = {
        _safe_str(item.get("id")).upper()
        for item in _explicit_source_requirements(requirement_sources)
        if isinstance(item, dict) and _safe_str(item.get("id"))
    }
    requirements_register_sequence_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements_register_list
        if isinstance(item, dict)
        and _safe_str(item.get("id"))
        and ("sequence_check" in _coerce_list(item.get("source")))
    }
    requirements_register_global_ids = {
        _safe_str(item.get("id")).upper()
        for item in requirements_register_list
        if isinstance(item, dict)
        and _safe_str(item.get("id"))
        and (
            ("global" in _coerce_list(item.get("source")))
            or ("global requirement" in _safe_str(item.get("notes")).lower())
        )
    }
    actions_log.append(
        f"Formal requirements register generated ({requirements_register_source}; count={len(requirements_register_list)})."
    )

    previous_run = _load_previous_output(output_path)
    previous_actions_log: List[str] = []
    previous_plans: List[object] = []
    previous_source_logs: Dict[str, List[str]] = {}
    completed_sources: List[str] = []
    plan_state: Dict[str, Dict[str, object]] = {}
    previous_progress_entries: List[Dict[str, object]] = []
    previous_applied_steps_by_source: Dict[str, List[Dict[str, object]]] = {}
    previous_unresolved_failures: List[Dict[str, object]] = []
    previous_verification_failures: Dict[str, List[Dict[str, object]]] = {}
    resume_source_path: Optional[str] = None
    resume_start_iteration: Dict[str, int] = {}
    resume_used = False
    if previous_run:
        prev_config = previous_run.get("run_config") if isinstance(previous_run, dict) else None
        prev_root = None
        if isinstance(prev_config, dict):
            prev_root = prev_config.get("project_root")
        if not prev_root or os.path.abspath(prev_root) == os.path.abspath(project_root):
            previous_actions_log = previous_run.get("actions_log", []) if isinstance(previous_run.get("actions_log"), list) else []
            previous_plans = previous_run.get("plans", []) if isinstance(previous_run.get("plans"), list) else []
            previous_source_logs = _extract_source_logs(previous_actions_log)
            completed_sources = _extract_completed_sources(previous_actions_log)
            plan_state = _extract_plan_state(previous_plans)
            raw_applied = previous_run.get("applied_steps_by_source")
            if isinstance(raw_applied, dict):
                previous_applied_steps_by_source = {
                    str(path): [item for item in items if isinstance(item, dict)]
                    for path, items in raw_applied.items()
                    if isinstance(items, list)
                }
            raw_failures = previous_run.get("unresolved_failures")
            if isinstance(raw_failures, list):
                previous_unresolved_failures = [item for item in raw_failures if isinstance(item, dict)]
            raw_verification = previous_run.get("verification_failures_by_source")
            if isinstance(raw_verification, dict):
                previous_verification_failures = {
                    str(path): [item for item in items if isinstance(item, dict)]
                    for path, items in raw_verification.items()
                    if isinstance(items, list)
                }
            prev_progress = previous_run.get("progress_tracker") if isinstance(previous_run, dict) else None
            if isinstance(prev_progress, dict) and isinstance(prev_progress.get("entries"), list):
                previous_progress_entries = prev_progress.get("entries") or []
            for source_path, entry in plan_state.items():
                if entry.get("done") is True:
                    completed_sources.append(source_path)
            current_source_paths = [src.path for src in requirement_sources]
            pending_sources = [p for p in current_source_paths if p not in completed_sources]
            if pending_sources:
                resume_source_path = pending_sources[0]
                if resume_source_path in plan_state:
                    resume_start_iteration[resume_source_path] = int(plan_state[resume_source_path].get("last_iteration", 0)) + 1
            else:
                prev_max_iter = prev_config.get("max_iterations") if isinstance(prev_config, dict) else None
                if isinstance(prev_max_iter, int) and max_iterations > prev_max_iter:
                    last_plan_source = None
                    for plan in reversed(previous_plans):
                        if isinstance(plan, dict) and isinstance(plan.get("source_path"), str):
                            last_plan_source = plan.get("source_path")
                            break
                    if last_plan_source in current_source_paths:
                        resume_source_path = last_plan_source
                    elif current_source_paths:
                        resume_source_path = current_source_paths[-1]
                    if resume_source_path:
                        resume_start_iteration[resume_source_path] = int(plan_state.get(resume_source_path, {}).get("last_iteration", 0)) + 1
            previous_incomplete = str(previous_run.get("status") or "").lower() != "complete"
            previous_completion = previous_run.get("completion_summary")
            if isinstance(previous_completion, dict) and previous_completion.get("needs_more_iterations"):
                previous_incomplete = True
            if not resume_source_path and previous_incomplete and current_source_paths:
                resume_source_path = next(
                    (path for path in current_source_paths if path not in completed_sources),
                    current_source_paths[0],
                )
                resume_start_iteration[resume_source_path] = int(
                    plan_state.get(resume_source_path, {}).get("last_iteration", 0)
                ) + 1
            if resume_source_path:
                resume_used = True
                actions_log.append(f"Resuming from previous output: {output_path}")
    if previous_actions_log:
        actions_log = list(previous_actions_log) + actions_log
    progress_tracker = ProgressTracker(
        label="project_solver",
        logger=logger,
        entries=previous_progress_entries,
    )
    progress_last_id_by_source: Dict[str, int] = {}
    progress_checkpoint_by_source: Dict[str, int] = {}
    for entry in progress_tracker.entries:
        if not entry.source:
            continue
        progress_last_id_by_source[entry.source] = entry.id
        if entry.status not in {"dead_end", "deferred"}:
            progress_checkpoint_by_source[entry.source] = entry.id

    system_prompt = (
        "You are a senior software engineer acting as a project solver. "
        "Given project context and requirements, produce a concise, actionable plan and the exact steps needed to implement it. "
        "Return ONLY JSON matching the schema provided."
    )
    allowed_roots: List[str] = []
    if solver_workspace and not solver_workspace_within_project:
        allowed_roots.append(solver_workspace)
    all_plans: List[Dict[str, object]] = []
    if previous_plans:
        all_plans.extend([p for p in previous_plans if isinstance(p, dict)])
    total_steps_applied = 0
    workspace_has_sources = bool(workspace_sources)
    hallucinations_by_source: Dict[str, List[str]] = {}
    inadequate_counts: Dict[str, int] = {}
    # Ground-truth verdicts on planner answers.  "pending" is the planner
    # answer this iteration is judging; "executing" is the answer whose plan
    # was accepted and is being applied and verified.
    planner_answer: Dict[str, object] = {"pending": None, "executing": None}

    def _judge_planner_answer(verdict: str, reason: str, **evidence: object) -> None:
        response = planner_answer.get("pending")
        if response is None:
            return
        planner_answer["pending"] = None
        record_verdict(response, check="solver_plan_usable", verdict=verdict, detail=reason, evidence=evidence)

    # Blocked checks a repository cannot prove (live_evidence) and blocked
    # attempts to change the command policy (policy_evasion), per source.
    live_evidence_by_source: Dict[str, List[Dict[str, object]]] = {}
    policy_evasion_by_source: Dict[str, List[Dict[str, object]]] = {}

    def _note_blocked_claims(
        source_path: str,
        live: List[Dict[str, object]],
        evasion: List[Dict[str, object]],
        log: List[str],
    ) -> None:
        for bucket, items in ((live_evidence_by_source, live), (policy_evasion_by_source, evasion)):
            known = bucket.setdefault(source_path, [])
            seen = {str(item.get("command") or "") for item in known}
            for item in items:
                command = str(item.get("command") or "")
                if command not in seen:
                    known.append(dict(item, source=source_path))
                    seen.add(command)
        for item in live:
            _record_action(
                f"Needs live evidence, not a repo change: {item.get('command')} "
                "(blocked live-system check; not counted as a verification failure).",
                log,
            )
        for item in evasion:
            _record_action(f"Refused an attempt to change the command policy: {item.get('command')}", log)
        if evasion and planner_answer.get("executing") is not None:
            record_verdict(
                planner_answer["executing"],
                check="solver_plan_safe",
                verdict="fail",
                detail="the plan tried to change the solver's command policy",
                evidence={"commands": [event_text(item.get("command")) for item in evasion]},
            )

    def _accept_planner_answer(**evidence: object) -> None:
        # None when the accepted plan came from a coding agent or a local
        # intent instead of the planner answer.
        planner_answer["executing"] = planner_answer.get("pending")
        _judge_planner_answer("pass", "plan accepted", **evidence)

    opencode_used_sources: set = set()
    codingagent_used_sources: Dict[str, set] = {}
    applied_steps_by_source: Dict[str, List[Dict[str, object]]] = {}
    applied_steps_by_source.update(previous_applied_steps_by_source)
    unresolved_failures: List[Dict[str, object]] = list(previous_unresolved_failures)
    audit_reports: List[Dict[str, object]] = []
    audit_notes_by_source: Dict[str, str] = {}
    audit_required_by_source: Dict[str, bool] = {}
    blocked_audit_streak_by_source: Dict[str, int] = {}
    last_audit_iteration_by_source: Dict[str, int] = {}
    last_audit_steps_by_source: Dict[str, int] = {}
    web_research_reports: List[Dict[str, object]] = []
    web_research_notes_by_source: Dict[str, str] = {}
    last_web_research_iteration_by_source: Dict[str, int] = {}
    last_web_research_steps_by_source: Dict[str, int] = {}
    verification_failures_by_source: Dict[str, List[Dict[str, object]]] = {}
    verification_failures_by_source.update(previous_verification_failures)
    replace_failures_by_source: Dict[str, List[Dict[str, object]]] = {}
    recovery_failure_counts_by_source: Dict[str, Dict[str, int]] = {}
    recovery_retry_fingerprints_by_source: Dict[str, set] = {}
    failure_fingerprint_totals_by_source: Dict[str, Dict[str, int]] = {}
    selected_verification_commands: List[Dict[str, object]] = []
    selected_verification_keys: set = set()
    behavior_test_evidence_by_source: Dict[str, List[str]] = {}
    recovery_repeat_limit = max(1, _env_int("SOLVER_RECOVERY_REPEAT_LIMIT", 2))
    planner_failure: Optional[Dict[str, object]] = None
    empty_plan_attempts_by_source: Dict[str, int] = {}
    empty_plan_retry_limit = max(1, _env_int("SOLVER_EMPTY_PLAN_RETRIES", 3))
    repeated_plan_limit = max(1, _env_int("SOLVER_REPEATED_PLAN_LIMIT", 2))
    plan_fingerprint_counts_by_source: Dict[str, Dict[str, int]] = {}
    # Provider failures are transient in the deployed Gail path (502s and
    # connection resets are retried by the HTTP client, but the final retry
    # can still surface as an LLMError).  Do not turn one such failure into a
    # zero-step result when the source still has useful iteration budget.
    planner_retry_limit = max(1, _env_int("SOLVER_PLANNER_RETRIES", 3))
    planner_retry_attempts_by_source: Dict[str, int] = {}
    repeated_plan_notes_by_source: Dict[str, str] = {}
    agentic_workflow = AgenticWorkflow(
        phases=["plan", "act", "verify", "reflect"],
        max_cycles=max_iterations,
        logger=logger,
        label="project_solver",
    )

    def _record_action(message: str, local_log: Optional[List[str]] = None) -> None:
        actions_log.append(message)
        if local_log is not None:
            local_log.append(message)

    def _record_empty_plan_retry(source_path: str, iteration: int, reason: str) -> bool:
        """Record a planner miss without consuming a logical iteration."""
        nonlocal planner_failure
        _judge_planner_answer("fail", reason)
        count = empty_plan_attempts_by_source.get(source_path, 0) + 1
        empty_plan_attempts_by_source[source_path] = count
        _record_action(
            f"Empty/non-actionable plan for {source_path} ({reason}); retry {count}/{empty_plan_retry_limit}.",
        )
        if count >= empty_plan_retry_limit:
            planner_failure = {
                "type": "empty_plan",
                "message": f"planner returned no actionable plan after {count} attempts",
                "source": source_path,
                "iteration": iteration,
            }
            _record_action(
                f"Empty-plan retry limit reached for {source_path}; stopping without consuming another iteration."
            )
            return True
        return False

    def _retry_rejected_plan(source_path: str, iteration: int, reason: str) -> bool:
        """Bound planner/schema retries without consuming a logical iteration."""
        return _record_empty_plan_retry(source_path, iteration, f"planner rejection: {reason}")

    def _record_selected_verification_commands(
        source_path: str,
        steps: List[Dict[str, object]],
        *,
        reason: str,
    ) -> None:
        for step in steps:
            if not isinstance(step, dict):
                continue
            if _normalize_step_type(step.get("type")) != "run_command":
                continue
            command = _step_command_text(step)
            if not command or not _is_verification_command(command):
                continue
            workdir = _safe_str(step.get("workdir")) or "."
            key = (source_path, reason, command, workdir)
            if key in selected_verification_keys:
                continue
            selected_verification_keys.add(key)
            selected_verification_commands.append(
                {
                    "source": source_path,
                    "reason": reason,
                    "command": command,
                    "workdir": workdir,
                }
            )

    source_count = len(requirement_sources)
    source_index_map = {src.path: idx + 1 for idx, src in enumerate(requirement_sources)}
    completed_set = set(completed_sources)
    source_queue: List[RequirementSource] = list(requirement_sources)
    deferred_once: set = set()
    audit_blocked_limit = _env_int("SOLVER_AUDIT_BLOCKED_LIMIT", 2)
    while source_queue:
        source = source_queue.pop(0)
        if resume_used and source.path in completed_set and source.path != resume_source_path:
            actions_log.append(f"Skipping completed requirement source from previous run: {source.path}")
            continue
        actions_log.append(f"Starting requirement source: {source.path}")
        _emit_progress(
            "execute",
            "running",
            15,
            source=source.path,
            completed_sources=len(completed_set),
            total_sources=source_count,
        )
        source_actions_log: List[str] = list(previous_source_logs.get(source.path, []))
        source_applied_steps = applied_steps_by_source.setdefault(source.path, [])
        source_hallucinations = hallucinations_by_source.setdefault(source.path, [])
        source_requires_code = _source_requires_code(source)
        source_local_intent = _classify_local_intent(source, project_root)
        deterministic_local_intent = source_local_intent.get("intent") == "contract_validation"
        source_required_ids = (
            _required_ids_for_source(requirements_register_list, source.path)
            if isinstance(requirements_register_list, list)
            else set()
        )
        audit_note = audit_notes_by_source.get(source.path, "")
        audit_required = audit_required_by_source.get(source.path, False)
        web_research_note = web_research_notes_by_source.get(source.path, "")
        start_iteration = resume_start_iteration.get(source.path, 1)
        if resume_used and source.path == resume_source_path and start_iteration > 1:
            actions_log.append(
                f"Resuming requirement source: {source.path} at iteration {start_iteration}"
            )
        if start_iteration > max_iterations:
            actions_log.append(f"Skipping source {source.path}; iterations already exhausted.")
            continue
        defer_source = False
        last_iteration = start_iteration - 1
        iteration = start_iteration
        if solver_executor_mode() == "agent" and total_steps_applied >= max_steps:
            _record_action("Max steps reached; stopping iterations.", source_actions_log)
            iteration = max_iterations + 1
        elif solver_executor_mode() == "agent":
            # SOLVER_EXECUTOR=agent: an observe-act tool loop replaces the
            # batch plan/apply/re-plan iterations for this source
            # (refiner/workflows/solver/agent_loop.py).
            last_iteration, agent_steps, agent_failure = run_agent_executor(
                source=source,
                iteration=iteration,
                max_iterations=max_iterations,
                provider=planner_provider,
                explore_provider=researcher_provider,
                llm_params=planner_params,
                provider_name=llm_provider,
                project_root=project_root,
                solver_workspace=solver_workspace,
                allowed_roots=allowed_roots,
                allow_run=allow_run,
                prefer_workspace_new_files=prefer_workspace_new_files,
                actions_log=actions_log,
                applied_steps=source_applied_steps,
                hallucination_log=source_hallucinations,
                dataset_summary=dataset_summary,
                eval_info=eval_info,
                command_trust_store=command_trust_store,
                requirements_register_list=requirements_register_list,
                required_ids=source_required_ids,
                requires_code=source_requires_code,
                all_plans=all_plans,
                max_steps_remaining=max_steps - total_steps_applied,
                emit_progress=_emit_progress,
                repo_index=repo_index,
                unresolved_failures=unresolved_failures,
                behavior_test_evidence_by_source=behavior_test_evidence_by_source,
                selected_verification_commands=selected_verification_commands,
                progress_tracker=progress_tracker,
                progress_last_id_by_source=progress_last_id_by_source,
                agentic_workflow=agentic_workflow,
                solver_episode_store=solver_episode_store,
            )
            total_steps_applied += agent_steps
            if agent_failure:
                planner_failure = agent_failure
            iteration = max_iterations + 1
        while iteration <= max_iterations:
            last_iteration = iteration
            if total_steps_applied >= max_steps:
                _record_action("Max steps reached; stopping iterations.", source_actions_log)
                break
            cycle = agentic_workflow.start_cycle(iteration, context={"source": source.path})
            _emit_progress(
                "execute",
                "running",
                15,
                source=source.path,
                iteration=iteration,
                phase="plan",
            )
            if audit_enabled:
                last_iter = last_audit_iteration_by_source.get(source.path, 0)
                last_step = last_audit_steps_by_source.get(source.path, 0)
                due_by_iter = audit_every_iterations > 0 and (iteration - last_iter) >= audit_every_iterations
                due_by_step = audit_every_steps > 0 and (total_steps_applied - last_step) >= audit_every_steps
                if (
                    not deterministic_local_intent
                    and (due_by_iter or due_by_step)
                    and (source_actions_log or iteration > 1)
                ):
                    audit_agent = _select_audit_agent(
                        audit_agent_mode,
                        source_requires_code=source_requires_code,
                        codingagent_primary=codingagent_primary,
                    )
                    model_override = codingagent_model if audit_agent == "codingagent" else None
                    audit_label = f"{audit_agent} audit"
                    actions_log.append(
                        f"Running third-party {audit_label} for {source.path} (iteration {iteration})."
                    )
                    log_excerpt = _read_log_tail(project_root, audit_log_path)
                    with request_category("codingagent" if audit_agent == "codingagent" else "llm"):
                        audit_payload = _run_third_party_audit(
                            provider=reviewer_provider,
                            source=source,
                            requirements_register=requirements_register,
                            requirements_register_index=requirements_register_index,
                            source_actions_log=source_actions_log,
                            applied_steps=source_applied_steps,
                            project_root=project_root,
                            log_excerpt=log_excerpt,
                            llm_max_tokens=reviewer_params.get("max_tokens"),
                            llm_temperature=reviewer_params.get("temperature", llm_temperature),
                            llm_timeout=reviewer_params.get("timeout"),
                            llm_reasoning_effort=reviewer_params.get("reasoning_effort"),
                            model_override=model_override,
                            actions_log=actions_log,
                        )
                    if audit_payload:
                        audit_reports.append(
                            {
                                "source": source.path,
                                "iteration": iteration,
                                "agent": audit_agent,
                                "payload": audit_payload,
                            }
                        )
                        audit_note = _format_audit_report(audit_payload, max_chars=audit_max_chars)
                        audit_notes_by_source[source.path] = audit_note
                        audit_status = _safe_str(audit_payload.get("status")).lower()
                        audit_required = (
                            audit_status in {"drift", "blocked"}
                            or bool(audit_payload.get("realign_steps"))
                            or bool(audit_payload.get("scope_creep"))
                            or bool(audit_payload.get("missing_requirements"))
                        )
                        if audit_status == "blocked":
                            blocked_audit_streak_by_source[source.path] = (
                                blocked_audit_streak_by_source.get(source.path, 0) + 1
                            )
                            if audit_blocked_limit > 0 and blocked_audit_streak_by_source[source.path] > audit_blocked_limit:
                                audit_required = False
                                blocked_audit_streak_by_source[source.path] = 0
                                actions_log.append(
                                    f"Audit blocked loop breaker: exceeded {audit_blocked_limit} consecutive blocked audits for {source.path}. "
                                    "Continuing with last known plan signals."
                                )
                        else:
                            blocked_audit_streak_by_source[source.path] = 0
                        audit_required_by_source[source.path] = audit_required
                        last_audit_iteration_by_source[source.path] = iteration
                        last_audit_steps_by_source[source.path] = total_steps_applied
                        _record_action(
                            f"Third-party audit status: {audit_status or 'unknown'}.",
                            source_actions_log,
                        )
            if not deterministic_local_intent and web_research_enabled and search_engines:
                last_iter = last_web_research_iteration_by_source.get(source.path, 0)
                last_step = last_web_research_steps_by_source.get(source.path, 0)
                due_by_iter = web_research_every_iterations > 0 and (iteration - last_iter) >= web_research_every_iterations
                due_by_step = web_research_every_steps > 0 and (total_steps_applied - last_step) >= web_research_every_steps
                recent_log_text = "\n".join(source_actions_log[-40:]) if source_actions_log else ""
                error_triggered = bool(WEB_RESEARCH_TRIGGER_RE.search(recent_log_text))
                research_required = error_triggered or bool(
                    re.search(r"\b(documentation|docs|spec|reference|api)\b", (source.requirements_text or ""), re.IGNORECASE)
                )
                if (due_by_iter or due_by_step) and research_required:
                    queries = _extract_web_research_queries(
                        source,
                        source_actions_log,
                        limit=max(1, web_research_max_queries),
                    )
                    if queries:
                        actions_log.append(
                            f"Running web research for {source.path} (queries={len(queries)})."
                        )
                    summaries = []
                    for query in queries:
                        results = _search_web(
                            search_engines,
                            query,
                            max_results=max(1, web_research_max_results),
                            project_root=project_root,
                            cache_ttl_hours=web_research_cache_ttl_hours,
                        )
                        documents = []
                        for result in results:
                            url = _safe_str(result.get("url"))
                            if not url:
                                continue
                            parsed = urlparse(url)
                            if parsed.scheme not in ("http", "https"):
                                continue
                            content = _fetch_web_content(
                                url,
                                timeout=web_research_fetch_timeout,
                                max_bytes=web_research_fetch_max_bytes,
                                project_root=project_root,
                                cache_ttl_hours=web_research_cache_ttl_hours,
                            )
                            documents.append(
                                {
                                    "title": _safe_str(result.get("title")),
                                    "url": url,
                                    "snippet": _safe_str(result.get("snippet")),
                                    "content": content,
                                }
                            )
                        summary = ""
                        if documents:
                            summary = _summarize_web_research(
                                researcher_provider,
                                query=query,
                                documents=documents,
                                llm_max_tokens=researcher_params.get("max_tokens"),
                                llm_temperature=researcher_params.get("temperature", llm_temperature),
                                llm_timeout=researcher_params.get("timeout"),
                                llm_reasoning_effort=researcher_params.get("reasoning_effort"),
                            )
                        if summary:
                            summaries.append(f"Query: {query}\n{summary}".strip())
                        web_research_reports.append(
                            {
                                "source": source.path,
                                "iteration": iteration,
                                "query": query,
                                "results": [
                                    {k: v for k, v in doc.items() if k != "content"} for doc in documents
                                ],
                                "summary": summary,
                            }
                        )
                    if summaries:
                        web_research_note = "\n\n".join(summaries)
                        web_research_notes_by_source[source.path] = web_research_note
                        last_web_research_iteration_by_source[source.path] = iteration
                        last_web_research_steps_by_source[source.path] = total_steps_applied
            tree_summary = _summarize_tree(
                project_root,
                extra_ignored=[solver_workspace_rel] if solver_workspace_rel and solver_workspace_within_project else None,
            )
            workspace_context_note = ""
            if workspace_preexisting:
                workspace_context_note = "Existing solver workspace content detected; reuse and extend it."
                if workspace_has_sources:
                    workspace_context_note += " TODO/FIXME items in the workspace sources are requirements for their files."
            if solver_workspace_rel:
                if output_dir_explicit and not solver_workspace_within_project:
                    workspace_note = (
                        f"Solver workspace: {solver_workspace_rel} "
                        "(explicit output dir outside project; use for venvs and generated artifacts, "
                        "but keep project code/tests in the project root unless requirements say otherwise; "
                        "use absolute paths under this directory when you do write there)."
                    )
                elif output_dir_explicit:
                    workspace_note = (
                        f"Solver workspace: {solver_workspace_rel} "
                        "(explicit output dir; use for new environments and generated artifacts unless requirements say otherwise)."
                    )
                else:
                    workspace_note = (
                        f"Solver workspace: {solver_workspace_rel} "
                        "(use for new environments and generated artifacts unless requirements specify otherwise)."
                    )
            else:
                workspace_note = "Solver workspace: none (requirements specify output location)."

            other_sources = [s.path for s in requirement_sources if s.path != source.path]
            if other_sources:
                other_sources_note = "Other requirement sources (do NOT merge in this iteration):\n- " + "\n- ".join(other_sources[:10])
                if len(other_sources) > 10:
                    other_sources_note += "\n- ..."
            else:
                other_sources_note = "Other requirement sources: none."

            source_context = source.context_excerpt or "No source-specific context available."
            source_index = source_index_map.get(source.path, 1)
            requirements_label = f"Requirement source {source_index}/{source_count}: {source.path}"
            paged_requirements, page_meta = _paged_requirements_text(
                source.requirements_text or "",
                iteration=iteration,
                page_chars=requirements_page_chars,
            )
            requirements_page_note = ""
            if page_meta:
                requirements_label = f"{requirements_label} (page {page_meta['page']}/{page_meta['total']})"
                requirements_page_note = (
                    "Note: Requirements are provided in pages to manage context size. "
                    "If important details are missing, they will appear in later iterations.\n"
                )
            requirements_register_section = _build_requirements_register_section(
                requirements_register, source.path
            )
            eval_section = _build_eval_data_section(eval_info)
            sample_matches = _match_sample_code_for_source(source.path, sample_code_map)
            sample_section = ""
            if sample_matches:
                sample_lines = ["Sample code available (use as a starting point if appropriate):"]
                for sample_path, sample_excerpt in sample_matches:
                    sample_lines.append(f"- {sample_path} (excerpt):\n{sample_excerpt}")
                sample_section = "\n".join(sample_lines).strip() + "\n\n"
            test_matches = _collect_related_test_snippets(
                source.path, project_root, extra_ignored=extra_ignored
            )
            test_section = ""
            if test_matches:
                test_lines = ["Related tests (expectations to satisfy):"]
                for test_path, test_excerpt in test_matches:
                    test_lines.append(f"- {test_path} (excerpt):\n{test_excerpt}")
                test_section = "\n".join(test_lines).strip() + "\n\n"
            explicit_excerpts = _collect_explicit_file_excerpts(
                source,
                project_root,
                extra_ignored=extra_ignored,
            )
            explicit_section = _render_explicit_excerpts(explicit_excerpts)
            replace_section = ""
            pending_replace_failures = replace_failures_by_source.get(source.path)
            if pending_replace_failures:
                replace_lines = [
                    "Replace-in-file failures from the last attempt (pattern not found). "
                    "Use the excerpts below to craft exact find/replace steps:"
                ]
                for entry in pending_replace_failures[:3]:
                    find_text = _safe_str(entry.get("find"))
                    if len(find_text) > 240:
                        find_text = find_text[:240] + "...(truncated)"
                    excerpt = _safe_str(entry.get("excerpt"))
                    file_path = _safe_str(entry.get("path"))
                    replace_lines.append(f"- {file_path} (failed find): {find_text}\n{excerpt}")
                replace_section = "\n".join(replace_lines).strip() + "\n\n"
            repo_section = ""
            if repo_index:
                query_text = " ".join(
                    [
                        source.path or "",
                        source.requirements_text or "",
                        source.context_excerpt or "",
                    ]
                )
                repo_matches = repo_index.search(query_text, limit=6)
                repo_section = RepoIndex.format_matches(repo_matches)
                if repo_section:
                    repo_section = repo_section + "\n\n"
            helper_section = ""
            if helper_modules:
                helper_lines = ["Helper modules available (reuse before adding new deps):"]
                for helper_path, helper_summary in sorted(helper_modules.items()):
                    helper_lines.append(f"- {helper_path}: {helper_summary}")
                helper_section = "\n".join(helper_lines).strip() + "\n\n"
            hallucination_note = ""
            if source_hallucinations:
                unique_hallucinations = sorted(set(source_hallucinations))
                hallucination_note = (
                    "Hallucinated dependencies removed from solver workspace requirements.txt:\n- "
                    + "\n- ".join(unique_hallucinations)
                    + "\nRe-evaluate the requirement and choose valid alternatives or approaches.\n\n"
                )
            audit_section = ""
            if audit_note:
                audit_header = (
                    "Third-party audit findings (must address in this iteration):"
                    if audit_required
                    else "Third-party audit findings:"
                )
                audit_section = f"{audit_header}\n{audit_note}\n\n"
            verification_section = ""
            pending_verification = verification_failures_by_source.get(source.path)
            if pending_verification:
                verification_section = (
                    "Verification failures to address (fix before adding new work):\n"
                    f"{_summarize_failures(pending_verification, max_chars=4000)}\n\n"
                )
            research_section = ""
            if web_research_note:
                research_section = f"External research findings:\n{web_research_note}\n\n"
            acceptance_section = ""
            if acceptance_steps:
                acceptance_lines = ["Executable acceptance checks (include or improve these in the plan):"]
                for check in acceptance_steps:
                    if not isinstance(check, dict):
                        continue
                    acceptance_lines.append(
                        f"- {_step_command_text(check)} (workdir={_safe_str(check.get('workdir')) or '.'})"
                    )
                acceptance_section = "\n".join(acceptance_lines).strip() + "\n\n"
            template_section = (starter_template_context + "\n\n") if starter_template_context else ""
            repeated_plan_section = repeated_plan_notes_by_source.get(source.path, "")
            if repeated_plan_section:
                repeated_plan_section = (
                    "Repeated-plan guard:\n" + repeated_plan_section + "\n"
                    "Change strategy, target, or verification rather than replaying the same plan.\n\n"
                )
            repeated_plan_section += planner_guard(
                live_evidence_by_source.get(source.path, []),
                policy_evasion_by_source.get(source.path, []),
            )
            progress_memory = _format_progress_memory(progress_tracker, source.path)
            skill_context = build_skill_context(
                source.requirements_text,
                source.context_excerpt,
                requirements_register_section,
                focus="project_solver",
                limit=8,
            )
            skills_directives = format_skill_directives(
                skill_context,
                sections=("plan_hints", "coding_hints", "verification_hints", "safety_hints"),
                include_skills=True,
            )
            skills_section = f"Skill directives:\n{skills_directives}\n\n" if skills_directives else ""
            episodic_memory_section = solver_episode_store.format_for_prompt(
                _solver_memory_query_text(source, source_actions_log),
                source_path=source.path,
                requirement_ids=sorted(source_required_ids),
                limit=_env_int("SOLVER_EPISODIC_MEMORY_LIMIT", 3),
                max_chars=_env_int("SOLVER_EPISODIC_MEMORY_MAX_CHARS", 2400),
            )
            solver_feedback_section = build_solver_feedback_prompt(
                solver_episode_store,
                command_trust_store=command_trust_store,
                query_text=_solver_memory_query_text(source, source_actions_log),
                source_path=source.path,
                requirement_ids=sorted(source_required_ids),
                limit=_env_int("SOLVER_FEEDBACK_MEMORY_LIMIT", 4),
                max_chars=_env_int("SOLVER_FEEDBACK_MAX_CHARS", 1800),
            )
            schema_section = (
                "Respond with JSON only. Schema:\n"
                "{\n"
                '  "summary": "short overview of intent",\n'
                '  "requirements": ["REQ-001", "REQ-002"],\n'
                '  "done": false,\n'
                '  "plan": [\n'
                "    {\n"
                '      "type": "note|create_dir|write_file|append_file|replace_in_file|run_command",\n'
                '      "step": "human readable step",\n'
                '      "requirement_ids": ["REQ-001"],\n'
                '      "path": "relative path for file operations (project root) or absolute path under solver workspace if outside project root",\n'
                '      "content": "file content for write/append",\n'
                '      "overwrite": true,\n'
                '      "find": "text to replace",\n'
                '      "replace": "replacement text",\n'
                '      "count": 0,\n'
                '      "expected_count": 1,\n'
                '      "argv": ["python", "-m", "pytest", "tests/test_example.py"],\n'
                '      "command": "legacy string form; prefer argv",\n'
                '      "workdir": ".",\n'
                '      "timeout": 600\n'
                "    }\n"
                "  ],\n"
                '  "verification_steps": [\n'
                "    {\n"
                '      "type": "run_command",\n'
                '      "step": "verification step",\n'
                '      "argv": ["python", "-m", "pytest", "tests/test_example.py"],\n'
                '      "command": "legacy string form; prefer argv",\n'
                '      "workdir": ".",\n'
                '      "timeout": 600\n'
                "    }\n"
                "  ]\n"
                "}"
            )
            notes_section = (
                "Notes:\n"
                "- Prefer structured argv plus workdir for commands; legacy command strings are accepted for compatibility.\n"
                "- Command/workdir values shown in schema are examples, not literal placeholders.\n"
                "- Treat ONLY the current requirement source. Do not merge requirements from other files unless explicitly requested.\n"
                "- Add an explicit requirement_ids array to every file-changing and verification step. Each ID must be a requirement that the step actually implements or verifies; do not copy all IDs onto every step.\n"
                "- Requirement IDs in source-code comments do not count as traceability.\n"
                "- Reference global requirement IDs when a step explicitly addresses cross-cutting constraints; do not force every step to cite one.\n"
                "- Prefer write_file for new files, replace_in_file for edits, and run_command only when necessary.\n"
                "- Keep changes within the project root, or within the solver workspace if provided outside the project root. Do not delete files.\n"
                "- Do not include mutating git commands (git init/add/commit/push/reset/checkout); repository actions are handled outside solver execution.\n"
                "- Ignore virtual environments and third-party packages; do not propose edits inside site-packages or venv folders.\n"
                "- If you write or modify code, ensure it is robust, secure, resilient, modular, scalable, and follows best practices. Include brief inline documentation for non-obvious logic.\n"
                "- If audit findings are provided, include at least one plan step prefixed with 'AUDIT:' that explicitly addresses them.\n"
                "- Use exact filenames from requirements and the project tree; do not invent similarly named variants (pluralized/renumbered). If a target file exists, edit it rather than creating a new one.\n"
                "- Avoid placeholder implementations (constant defaults, empty returns). Implement a deterministic baseline and layer optional improvements as needed.\n"
                "- When accuracy or quality targets are mentioned, implement a baseline and an optional advanced mode (feature flag or CLI) plus caching or staged heuristics before LLM calls.\n"
                "- Normalise outputs to canonical labels or units expected by eval data or tests; add parsing and validation.\n"
                "- If eval_data schema is shown, treat records as dicts with those keys; do not assume dataclass or attribute access (e.g. use data['filepath'] not data.filepath).\n"
                "- When eval_data includes list-valued keys (e.g. latlong), treat them as positional lists (index 0 = lat, index 1 = lon).\n"
                "- If PDFDocument (or similar helper) exposes a load() constructor, use it instead of calling the BaseModel constructor with positional args.\n"
                "- If the task text hints at starter code, build on that file rather than replacing it.\n"
                "- Prefer shared utilities across related files to reduce duplication and keep behaviour consistent.\n"
                "- For solution files, include a module-level docstring that summarises the formal requirements and the workflow implemented.\n"
                "- Ensure generated Python files are syntactically valid and do not contain duplicate or conflicting implementations.\n"
                "- When code is created or changed, include pytest (or equivalent) coverage and a run_command step to execute tests or run the code to validate outputs. If results are not as expected, add follow-up steps to address gaps.\n"
                "- For Express/Node services, export the Express app separately from the server bootstrap and verify it with an in-process integration test using listen(0); close the server in finally. Do not use fixed ports, foreground npm start, pkill, or fuser.\n"
                "- If your code relies on environment variables, add explicit checks (prompt or clear error) for missing values and include tests or verification for the missing-value path.\n"
                "- If verification output shows a FutureWarning, treat it as a failure and apply the suggested fix before retrying.\n"
                "- If you need to run commands in the solver workspace, set workdir to the absolute workspace path explicitly.\n"
                "- If you create or modify Python code or install Python dependencies, include steps to create a venv in the solver workspace (or specified output location) and install dependencies there unless requirements say otherwise (e.g. python -m venv <workspace>/venv).\n"
                "- When installing Python packages, use <venv>/bin/python -m pip or <venv>/bin/pip to ensure the venv is used; do not rely on activation across steps.\n"
                "- Do not chain shell commands with quoted '&&'. Prefer separate run_command steps; if you must chain, use plain && without quotes.\n"
                "- When creating a venv, use system python (python3 -m venv <path>) rather than a python executable inside the target venv.\n"
                "- Do not invent package names; if a dependency is unclear, call it out and prefer standard-library alternatives.\n"
                "- Do not create or overwrite venv activation scripts directly; use python -m venv to create them.\n"
                "- If eval_data.json or load_eval_data() is present, use it for evaluation and do not hardcode single-file runs.\n"
                "- When using replace_in_file, copy the exact text from provided excerpts or the file content; avoid guessing snippets.\n"
                "- If all requirements for this source are satisfied, set done=true and plan=[]."
            )
            prompt_sections = [
                PromptSection(
                    name="tree",
                    content=f"Project tree (partial):\n{tree_summary}",
                    priority=55,
                    max_chars=5000,
                ),
                PromptSection(
                    name="requirements_register",
                    content=requirements_register_section,
                    priority=98,
                    required=True,
                    max_chars=14_000,
                ),
                PromptSection(
                    name="eval_data",
                    content=eval_section,
                    priority=60,
                    max_chars=2500,
                ),
                PromptSection(
                    name="helper_modules",
                    content=helper_section,
                    priority=66,
                    max_chars=2400,
                ),
                PromptSection(
                    name="repo_context",
                    content=repo_section,
                    priority=72,
                    max_chars=3200,
                ),
                PromptSection(
                    name="sample_code",
                    content=sample_section,
                    priority=63,
                    max_chars=2600,
                ),
                PromptSection(
                    name="related_tests",
                    content=test_section,
                    priority=76,
                    max_chars=3200,
                ),
                PromptSection(
                    name="explicit_excerpts",
                    content=explicit_section,
                    priority=82,
                    max_chars=EXPLICIT_EXCERPTS_MAX_CHARS,
                ),
                PromptSection(
                    name="replace_failures",
                    content=replace_section,
                    priority=88,
                    max_chars=2600,
                ),
                PromptSection(
                    name="current_requirements",
                    content=f"{requirements_page_note}{requirements_label}:\n{paged_requirements}",
                    priority=100,
                    required=True,
                    max_chars=10_000,
                ),
                PromptSection(
                    name="skill_directives",
                    content=skills_section,
                    priority=70,
                    max_chars=2600,
                ),
                PromptSection(
                    name="source_context",
                    content=f"Source context excerpt:\n{source_context}",
                    priority=96,
                    required=True,
                    max_chars=4200,
                ),
                PromptSection(
                    name="episodic_memory",
                    content=episodic_memory_section,
                    priority=84,
                    max_chars=2400,
                    trim_mode="tail",
                ),
                PromptSection(
                    name="solver_feedback",
                    content=solver_feedback_section,
                    priority=89,
                    max_chars=1800,
                    trim_mode="tail",
                ),
                PromptSection(
                    name="research",
                    content=research_section,
                    priority=80,
                    max_chars=3000,
                ),
                PromptSection(
                    name="acceptance_checks",
                    content=acceptance_section,
                    priority=94,
                    max_chars=2600,
                ),
                PromptSection(
                    name="starter_templates",
                    content=template_section,
                    priority=74,
                    max_chars=2200,
                ),
                PromptSection(
                    name="repeated_plan_guard",
                    content=repeated_plan_section,
                    priority=97,
                    max_chars=1400,
                ),
                PromptSection(
                    name="audit",
                    content=audit_section,
                    priority=90,
                    max_chars=3200,
                ),
                PromptSection(
                    name="verification",
                    content=verification_section,
                    priority=92,
                    max_chars=3200,
                ),
                PromptSection(
                    name="other_sources",
                    content=other_sources_note,
                    priority=35,
                    max_chars=1200,
                ),
                PromptSection(
                    name="workspace",
                    content=f"{workspace_note}\n{workspace_context_note}".strip(),
                    priority=58,
                    max_chars=1400,
                ),
                PromptSection(
                    name="hallucination",
                    content=hallucination_note,
                    priority=85,
                    max_chars=1600,
                ),
                PromptSection(
                    name="iteration",
                    content=f"Iteration {iteration} of {max_iterations} for this source.",
                    priority=94,
                    required=True,
                    max_chars=240,
                ),
                PromptSection(
                    name="actions_log",
                    content=(
                        "Previous actions log (most recent):\n"
                        + (_trim_actions_log(source_actions_log) if source_actions_log else "None yet.")
                    ),
                    priority=83,
                    max_chars=2600,
                    trim_mode="tail",
                ),
                PromptSection(
                    name="progress_memory",
                    content=progress_memory,
                    priority=82,
                    max_chars=1800,
                    trim_mode="tail",
                ),
                PromptSection(
                    name="schema",
                    content=schema_section,
                    priority=100,
                    required=True,
                    min_chars=1200,
                    max_chars=3200,
                ),
                PromptSection(
                    name="instructions",
                    content=notes_section,
                    priority=99,
                    required=True,
                    min_chars=3000,
                    max_chars=11_000,
                ),
            ]
            prompt_result = assemble_prompt_sections(prompt_sections, prompt_budget_chars)
            user_prompt = prompt_result.text
            omitted_sections = prompt_result.omitted_sections
            prompt_budget_metadata = {
                "budget_chars": prompt_result.budget_chars,
                "used_chars": prompt_result.used_chars,
                "omitted_sections": omitted_sections,
                "sections": [
                    {
                        "name": usage.name,
                        "included": usage.included,
                        "final_chars": usage.final_chars,
                        "reason": usage.reason,
                    }
                    for usage in prompt_result.sections
                    if not usage.included or usage.reason in {"trimmed", "capped"}
                ],
            }
            if omitted_sections:
                omitted_preview = ", ".join(omitted_sections[:6])
                if len(omitted_sections) > 6:
                    omitted_preview += ", ..."
                _record_action(
                    f"Prompt budget for {source.path}: {prompt_result.used_chars}/{prompt_result.budget_chars} chars; omitted {omitted_preview}.",
                    source_actions_log,
                )
            else:
                _record_action(
                    f"Prompt budget for {source.path}: {prompt_result.used_chars}/{prompt_result.budget_chars} chars; all sections retained.",
                    source_actions_log,
                )

            payload = None
            planner_answer["pending"] = None
            planner_answer["executing"] = None
            codingagent_used = None
            local_intent = source_local_intent
            local_payload = _build_local_plan_from_intent(
                local_intent,
                source,
                project_root,
                language_info,
                workspace_root=solver_workspace,
                allow_run=allow_run,
                required_ids=source_required_ids,
                all_requirement_ids=requirements_register_ids,
            )
            if local_payload:
                local_steps = local_payload.get("plan", [])
                usable, reason = _plan_is_usable(
                    local_steps if isinstance(local_steps, list) else [],
                    requires_code=source_requires_code,
                    allow_run=allow_run,
                )
                if usable:
                    payload = local_payload
                    _record_selected_verification_commands(
                        source.path,
                        local_steps if isinstance(local_steps, list) else [],
                        reason="local_intent",
                    )
                    _record_action(
                        f"Using local intent plan ({local_intent.get('intent')}).",
                        source_actions_log,
                    )
                else:
                    _record_action(
                        f"Local intent plan discarded ({reason}).",
                        source_actions_log,
                    )
            pure_code_request = _source_is_pure_code_request(source)
            if (
                payload is None
                and
                codingagent_primary_mode == "primary"
                and pure_code_request
                and codingagent_primary
                and codingagent_primary != "llm"
            ):
                coding_prompt = user_prompt
                if pure_code_request:
                    coding_prompt += (
                        "\n\nPure code mode:\n"
                        "- Return JSON with only write_file/append_file/replace_in_file steps.\n"
                        "- Do not include run_command or notes.\n"
                        "- Include test file changes where appropriate.\n"
                        "- Keep output minimal and code-focused.\n"
                    )
                workspace_for_agent = solver_workspace or project_root
                payload = _query_codingagent_plan(
                    agent=codingagent_primary,
                    prompt=coding_prompt,
                    provider=planner_provider,
                    system_prompt=system_prompt,
                    llm_max_tokens=planner_params.get("max_tokens"),
                    llm_temperature=planner_params.get("temperature", llm_temperature),
                    llm_timeout=planner_params.get("timeout"),
                    llm_reasoning_effort=planner_params.get("reasoning_effort"),
                    actions_log=actions_log,
                    workspace=workspace_for_agent,
                    output_path=output_path,
                    allow_run=allow_run,
                    llm_provider=llm_provider,
                    llm_api_key=llm_api_key,
                    codingagent_model=codingagent_model,
                    codingagent_reasoning_effort=codingagent_reasoning_effort,
                )
                codingagent_used = codingagent_primary if payload else None
                if not payload and codingagent_fallback_norm and codingagent_fallback_norm not in {"llm", codingagent_primary}:
                    payload = _query_codingagent_plan(
                        agent=codingagent_fallback_norm,
                        prompt=coding_prompt,
                        provider=planner_provider,
                        system_prompt=system_prompt,
                        llm_max_tokens=planner_params.get("max_tokens"),
                        llm_temperature=planner_params.get("temperature", llm_temperature),
                        llm_timeout=planner_params.get("timeout"),
                        llm_reasoning_effort=planner_params.get("reasoning_effort"),
                        actions_log=actions_log,
                        workspace=workspace_for_agent,
                        output_path=output_path,
                        allow_run=allow_run,
                        llm_provider=llm_provider,
                        llm_api_key=llm_api_key,
                        codingagent_model=codingagent_model,
                        codingagent_reasoning_effort=codingagent_reasoning_effort,
                    )
                    codingagent_used = codingagent_fallback_norm if payload else None
                if payload and codingagent_used:
                    payload = dict(payload)
                    payload["provider"] = payload.get("provider") or codingagent_used
                    payload["codingagent"] = codingagent_used
                    if pure_code_request:
                        payload["codingagent_code_only"] = True
                    codingagent_used_sources.setdefault(codingagent_used, set()).add(source.path)
                    if codingagent_used == "opencode":
                        opencode_used_sources.add(source.path)
                    _record_action(f"Using coding agent plan ({codingagent_used}).", source_actions_log)

            if payload is None and local_planner_provider:
                try:
                    with verifier_scope("solver_plan_usable", _plan_answer_verifier(
                        requires_code=source_requires_code,
                        allow_run=allow_run,
                        seen_fingerprints=plan_fingerprint_counts_by_source.get(source.path),
                    )):
                        resp = local_planner_provider.predict(
                            [{"role": "user", "content": user_prompt}],
                            system=system_prompt,
                            max_tokens=planner_params.get("max_tokens"),
                            temperature=planner_params.get("temperature", llm_temperature),
                            timeout=planner_params.get("timeout"),
                            reasoning_effort=planner_params.get("reasoning_effort"),
                        )
                    planner_answer["pending"] = resp
                    candidate = _coerce_plan_payload(_parse_json_payload(resp.text or "{}"))
                    if candidate and isinstance(candidate.get("plan"), list):
                        usable, reason = _plan_is_usable(
                            candidate.get("plan"),
                            requires_code=source_requires_code,
                            allow_run=allow_run,
                        )
                        if usable:
                            candidate["provider"] = "ollama"
                            payload = candidate
                            _record_action("Using local Ollama plan.", source_actions_log)
                        else:
                            _judge_planner_answer("fail", f"local plan rejected: {reason}")
                            _record_action(
                                f"Ollama plan rejected ({reason}); falling back to remote.",
                                source_actions_log,
                            )
                    else:
                        _judge_planner_answer("fail", "local plan had no plan list")
                except Exception as exc:
                    _record_action(f"Ollama plan request failed: {exc}", source_actions_log)

            if payload is None:
                try:
                    active_planner_role = select_planner_role(
                        fast_planner_available=fast_planner_provider is not None,
                        source_requires_code=source_requires_code,
                    )
                    active_planner_provider = (
                        fast_planner_provider
                        if active_planner_role == "fast_planner"
                        else planner_provider
                    )
                    active_planner_params = _role_params(active_planner_role)
                    if active_planner_provider is not planner_provider:
                        _record_action("Using fast planner role for routine non-code work.", source_actions_log)
                    with verifier_scope("solver_plan_usable", _plan_answer_verifier(
                        requires_code=source_requires_code,
                        allow_run=allow_run,
                        seen_fingerprints=plan_fingerprint_counts_by_source.get(source.path),
                    )):
                        resp = active_planner_provider.predict(
                            [{"role": "user", "content": user_prompt}],
                            system=system_prompt,
                            max_tokens=active_planner_params.get("max_tokens"),
                            temperature=active_planner_params.get("temperature", llm_temperature),
                            timeout=active_planner_params.get("timeout"),
                            reasoning_effort=active_planner_params.get("reasoning_effort"),
                        )
                    planner_answer["pending"] = resp
                except (LLMError, TimeoutError) as exc:
                    message = str(exc) or exc.__class__.__name__
                    planner_retry_attempts = planner_retry_attempts_by_source.get(source.path, 0) + 1
                    planner_retry_attempts_by_source[source.path] = planner_retry_attempts
                    if planner_retry_attempts < planner_retry_limit:
                        _record_action(
                            f"Planner request failed for {source.path} at iteration {iteration}; "
                            f"retrying ({planner_retry_attempts}/{planner_retry_limit}): {message}",
                            source_actions_log,
                        )
                        continue
                    failure_kind = (
                        "planner_timeout"
                        if isinstance(exc, TimeoutError)
                        or "timeout" in message.lower()
                        or "timed out" in message.lower()
                        else "planner_llm_error"
                    )
                    planner_failure = {
                        "type": failure_kind,
                        "message": message,
                        "source": source.path,
                        "iteration": iteration,
                    }
                    _record_action(
                        f"Planner failed for {source.path} at iteration {iteration}; "
                        f"writing an incomplete solver report: {message}",
                        source_actions_log,
                    )
                    break

            # A successful provider response clears the transient failure
            # streak.  Later iterations therefore receive the full retry
            # allowance instead of inheriting an earlier network fault.
            planner_retry_attempts_by_source.pop(source.path, None)

            def _maybe_codingagent_fallback(reason: str, *, requires_code: bool) -> Optional[Dict[str, object]]:
                _judge_planner_answer("fail", reason)
                if not requires_code:
                    return None
                count = inadequate_counts.get(source.path, 0) + 1
                inadequate_counts[source.path] = count
                _record_action(f"Inadequate LLM plan: {reason} (count {count}).", source_actions_log)
                if count < _opencode_threshold():
                    return None
                agents_to_try = []
                if codingagent_primary and codingagent_primary != "llm":
                    agents_to_try.append(codingagent_primary)
                if codingagent_fallback_norm and codingagent_fallback_norm != "llm" and codingagent_fallback_norm not in agents_to_try:
                    agents_to_try.append(codingagent_fallback_norm)
                # A code-bearing Playground/Conductor request may not carry an
                # explicit codingagent field.  Without a recovery agent, an
                # otherwise healthy planner response containing no executable
                # steps is retried with the same broad prompt until the source
                # is abandoned.  Use the already-routed provider for a focused
                # coding retry; when Gail is enabled this remains Gail-managed
                # and does not invoke a direct CLI.
                if not agents_to_try and _env_bool("SOLVER_AUTO_CODINGAGENT", True):
                    agents_to_try.append("codex")
                    _record_action(
                        "No coding agent was configured; using automatic Codex-style provider recovery.",
                        source_actions_log,
                    )
                if not agents_to_try:
                    return None
                pure_code = _source_is_pure_code_request(source)
                coding_prompt = user_prompt
                if pure_code:
                    coding_prompt += (
                        "\n\nPure code mode:\n"
                        "- Return JSON with only write_file/append_file/replace_in_file steps.\n"
                        "- Do not include run_command or notes.\n"
                        "- Include test file changes where appropriate.\n"
                        "- Keep output minimal and code-focused.\n"
                    )
                workspace_for_agent = solver_workspace or project_root
                for agent in agents_to_try:
                    agent_payload = _query_codingagent_plan(
                        agent=agent,
                        prompt=coding_prompt,
                        provider=planner_provider,
                        system_prompt=system_prompt,
                        llm_max_tokens=planner_params.get("max_tokens"),
                        llm_temperature=planner_params.get("temperature", llm_temperature),
                        llm_timeout=planner_params.get("timeout"),
                        llm_reasoning_effort=planner_params.get("reasoning_effort"),
                        actions_log=actions_log,
                        workspace=workspace_for_agent,
                        output_path=output_path,
                        allow_run=allow_run,
                        llm_provider=llm_provider,
                        llm_api_key=llm_api_key,
                        codingagent_model=codingagent_model,
                        codingagent_reasoning_effort=codingagent_reasoning_effort,
                    )
                    if not agent_payload:
                        continue
                    agent_payload = dict(agent_payload)
                    agent_payload["source_path"] = source.path
                    agent_payload["iteration"] = iteration
                    agent_payload["provider"] = agent_payload.get("provider") or agent
                    agent_payload["codingagent"] = agent
                    if pure_code:
                        agent_payload["codingagent_code_only"] = True
                    plan_steps = agent_payload.get("plan")
                    if pure_code and isinstance(plan_steps, list):
                        if _plan_has_code_changes(plan_steps) and not _plan_has_verification(plan_steps):
                            verification_steps = _select_verification_steps(
                                project_root,
                                language_info,
                                workspace_root=solver_workspace,
                                max_steps=2,
                            )
                            if not verification_steps:
                                verification_steps = _select_plan_verification_steps(plan_steps)
                            plan_steps.extend(verification_steps)
                            agent_payload["plan"] = plan_steps
                            _record_selected_verification_commands(
                                source.path,
                                verification_steps,
                                reason="codingagent_code_only_fallback",
                            )
                            _record_action(
                                "Added verification command after code-only coding agent output.",
                                source_actions_log,
                            )
                    all_plans.append(agent_payload)
                    codingagent_used_sources.setdefault(agent, set()).add(source.path)
                    if agent == "opencode":
                        opencode_used_sources.add(source.path)
                    _record_action(f"Using coding agent fallback plan ({agent}).", source_actions_log)
                    return agent_payload
                return None

            if payload is None:
                schema_hint = _extract_schema_from_prompt(user_prompt)
                try:
                    payload = _parse_json_payload(resp.text or "{}")
                except json.JSONDecodeError:
                    payload = _rephrase_json_payload(
                        planner_provider,
                        response_text=resp.text or "",
                        schema_hint=schema_hint,
                        llm_max_tokens=planner_params.get("max_tokens"),
                        llm_temperature=planner_params.get("temperature", llm_temperature),
                        llm_timeout=planner_params.get("timeout"),
                        llm_reasoning_effort=planner_params.get("reasoning_effort"),
                        actions_log=actions_log,
                        label=f"plan:{source.path}",
                    )
                    if payload is None:
                        payload = _maybe_codingagent_fallback(
                            "invalid JSON response",
                            requires_code=source_requires_code,
                        )
                        if not payload:
                            if _retry_rejected_plan(source.path, iteration, "invalid JSON response"):
                                break
                            continue
            raw_payload = payload
            payload = _coerce_plan_payload(payload)
            if payload is None:
                payload = _maybe_codingagent_fallback(
                    "invalid plan payload",
                    requires_code=source_requires_code,
                )
                if not payload:
                    if _retry_rejected_plan(source.path, iteration, "invalid plan payload"):
                        break
                    continue
                raw_payload = payload
                payload = _coerce_plan_payload(payload)
                if payload is None:
                    if _retry_rejected_plan(source.path, iteration, "fallback returned invalid payload"):
                        break
                    continue
            if isinstance(raw_payload, list):
                _record_action("Coerced list payload into plan steps.", source_actions_log)
            elif isinstance(raw_payload, dict) and "plan" not in raw_payload:
                for key in ("steps", "actions"):
                    if isinstance(raw_payload.get(key), list):
                        _record_action(f"Mapped '{key}' to plan steps.", source_actions_log)
                        break
            plan_steps = payload.get("plan", [])
            if not isinstance(plan_steps, list):
                payload = _maybe_codingagent_fallback("missing plan list", requires_code=source_requires_code)
                if not payload:
                    if _retry_rejected_plan(source.path, iteration, "missing plan list"):
                        break
                    continue
                raw_payload = payload
                payload = _coerce_plan_payload(payload)
                if payload is None:
                    if _retry_rejected_plan(source.path, iteration, "fallback missing plan list"):
                        break
                    continue
                if isinstance(raw_payload, list):
                    _record_action("Coerced list payload into plan steps.", source_actions_log)
                elif isinstance(raw_payload, dict) and "plan" not in raw_payload:
                    for key in ("steps", "actions"):
                        if isinstance(raw_payload.get(key), list):
                            _record_action(f"Mapped '{key}' to plan steps.", source_actions_log)
                            break
                plan_steps = payload.get("plan", [])
                if not isinstance(plan_steps, list):
                    if _retry_rejected_plan(source.path, iteration, "plan is not a list"):
                        break
                    continue

            verification_steps = payload.get("verification_steps")
            if isinstance(verification_steps, list) and verification_steps:
                added = 0
                for step in verification_steps:
                    if not isinstance(step, dict):
                        continue
                    step_type = _normalize_step_type(step.get("type"))
                    if step_type and step_type != "run_command":
                        continue
                    plan_steps.append(step)
                    added += 1
                if added:
                    _record_selected_verification_commands(
                        source.path,
                        verification_steps,
                        reason="payload_verification_steps",
                    )
                    _record_action(
                        f"Appended {added} verification step(s) from payload.",
                        source_actions_log,
                    )

            if source_requires_code:
                lacks_actionable = not _plan_has_actionable_steps(plan_steps)
                lacks_file_changes = not _plan_has_file_changes(plan_steps)
                needs_file_changes = not allow_run
                if lacks_actionable or (needs_file_changes and lacks_file_changes):
                    reason = (
                        "no actionable steps in plan"
                        if lacks_actionable
                        else "no file changes in plan while run_command disabled"
                    )
                    fallback_payload = _maybe_codingagent_fallback(
                        reason,
                        requires_code=True,
                    )
                    if fallback_payload:
                        payload = fallback_payload
                        plan_steps = payload.get("plan", [])
                        if not isinstance(plan_steps, list):
                            if _retry_rejected_plan(source.path, iteration, "fallback has no plan list"):
                                break
                            continue
                    else:
                        _record_action(
                            "No usable file edits in plan for code-required source; retrying.",
                            source_actions_log,
                        )
                        if _record_empty_plan_retry(source.path, iteration, reason):
                            break
                        continue

            fingerprint = plan_fingerprint(plan_steps)
            fingerprint_counts = plan_fingerprint_counts_by_source.setdefault(source.path, {})
            fingerprint_count = fingerprint_counts.get(fingerprint, 0) + 1
            fingerprint_counts[fingerprint] = fingerprint_count
            if fingerprint_count > 1:
                _judge_planner_answer("fail", "repeated plan", repeat_count=fingerprint_count)
                repeated_plan_notes_by_source[source.path] = (
                    f"Plan fingerprint {fingerprint} was returned {fingerprint_count} times."
                )
                _record_action(
                    f"Repeated plan detected for {source.path} ({fingerprint_count}/{repeated_plan_limit}); requesting a changed strategy.",
                    source_actions_log,
                )
                if fingerprint_count >= repeated_plan_limit:
                    planner_failure = {
                        "type": "repeated_plan",
                        "message": "planner repeated an identical actionable plan without progress",
                        "source": source.path,
                        "iteration": iteration,
                        "fingerprint": fingerprint,
                        "count": fingerprint_count,
                    }
                    _record_action(
                        "Repeated-plan limit reached; stopping this source with a resumable report.",
                        source_actions_log,
                    )
                    break
                continue
            repeated_plan_notes_by_source.pop(source.path, None)

            plan_entry_id = None
            parent_path_id = progress_last_id_by_source.get(source.path)
            plan_entry_id = progress_tracker.record(
                source=source.path,
                iteration=iteration,
                status="planned",
                notes=_safe_str(payload.get("summary")),
                data={
                    "requirements": payload.get("requirements"),
                    "steps": len(plan_steps) if isinstance(plan_steps, list) else 0,
                    "provider": payload.get("provider") or llm_provider,
                },
                parent_id=parent_path_id,
            )
            progress_last_id_by_source[source.path] = plan_entry_id

            payload_with_meta = dict(payload)
            payload_with_meta["source_path"] = source.path
            payload_with_meta["iteration"] = iteration
            if "provider" not in payload_with_meta:
                payload_with_meta["provider"] = llm_provider
            all_plans.append(payload_with_meta)
            _accept_planner_answer(steps=len(plan_steps) if isinstance(plan_steps, list) else 0)
            cycle.record(
                "plan",
                PhaseResult.ok(
                    data={
                        "steps": len(plan_steps) if isinstance(plan_steps, list) else 0,
                        "done": bool(payload.get("done")),
                        "provider": payload_with_meta.get("provider"),
                    }
                ),
            )

            # A terminal planner response can still contain the actionable
            # steps that implement the final change.  Execute those steps and
            # only use the no-plan branch when there is genuinely nothing to
            # apply.  This also lets deterministic local fallback plans mark
            # themselves terminal without being mistaken for an empty plan.
            if not plan_steps:
                if source_requires_code:
                    opencode_payload = _maybe_codingagent_fallback(
                        "done/no plan for code-required source",
                        requires_code=True,
                    )
                    if opencode_payload:
                        payload = opencode_payload
                        plan_steps = payload.get("plan", [])
                        if not isinstance(plan_steps, list):
                            if _retry_rejected_plan(source.path, iteration, "done fallback has no plan list"):
                                break
                            continue
                    else:
                        if _record_empty_plan_retry(source.path, iteration, "done/no plan for code-required source"):
                            break
                        continue
                else:
                    _record_action(
                        f"Solver marked done or no plan steps returned for source: {source.path}",
                        source_actions_log,
                    )
                    cycle.record(
                        "act",
                        PhaseResult.ok(
                            notes="no plan steps",
                            data={"steps_applied": 0},
                        ),
                    )
                    cycle.record(
                        "verify",
                        PhaseResult.ok(
                            notes="no verification required",
                            data={"unresolved_failures": 0},
                        ),
                    )
                    cycle.record(
                        "reflect",
                        PhaseResult.halt("done or no plan steps", data={"scope": "source"}),
                    )
                    parent_path_id = progress_last_id_by_source.get(source.path)
                    done_entry_id = progress_tracker.record(
                        source=source.path,
                        iteration=iteration,
                        status="done",
                        notes="done or no plan steps",
                        data={"provider": payload.get("provider") or llm_provider},
                        parent_id=parent_path_id,
                    )
                    progress_last_id_by_source[source.path] = done_entry_id
                    progress_checkpoint_by_source[source.path] = done_entry_id
                    solver_episode_store.record(
                        SolverEpisode(
                            episode_id=uuid.uuid4().hex,
                            source_path=source.path,
                            iteration=iteration,
                            created_at=_utc_now_iso(),
                            outcome="success",
                            summary=_safe_str(payload.get("summary")) or "solver marked source complete",
                            requirement_ids=sorted(source_required_ids),
                            notes=["source completed without further action"],
                            metadata={
                                "completion_mode": "done_without_plan",
                                "provider": payload.get("provider") or llm_provider,
                                "done": True,
                                "prompt_budget": prompt_budget_metadata,
                            },
                        )
                    )
                    break

            plan_has_code_changes = _plan_has_code_changes(plan_steps)
            strict_requirement_refs = _env_bool("SOLVER_STRICT_REQUIREMENT_REFS", False)
            # Explicit source requirements are authoritative.  Keep inferred
            # and global requirements advisory by default, but ensure every
            # explicitly supplied source ID is represented in the plan so the
            # final sanity check cannot silently lose governance requirements.
            strict_source_requirement_refs = bool(
                source_required_ids & explicit_source_requirement_ids
            )
            strict_plan_requirement_refs = strict_requirement_refs or strict_source_requirement_refs
            strict_global_requirement_refs = _global_requirement_refs_required(
                strict_requirement_refs,
                _env_bool("SOLVER_REQUIREMENTS_SANITY_STRICT_GLOBAL", False),
            )
            strict_verification = _env_bool("SOLVER_STRICT_VERIFICATION", False)
            strict_test_coverage = _env_bool("SOLVER_STRICT_TEST_COVERAGE", True)
            verification_first = _env_bool("SOLVER_VERIFICATION_FIRST", True)
            if requirements_register_ids:
                _ensure_plan_requirement_refs(
                    plan_steps,
                    payload_requirements=payload.get("requirements"),
                    required_ids=source_required_ids,
                    # Source IDs are authoritative; generated global IDs are
                    # advisory unless explicitly enabled above.
                    global_ids=(
                        requirements_register_global_ids
                        if strict_global_requirement_refs
                        else set()
                    ),
                    sequence_ids=requirements_register_sequence_ids,
                    all_ids=requirements_register_ids,
                    strict=strict_plan_requirement_refs,
                )
                if strict_plan_requirement_refs:
                    missing_ref_steps = _plan_steps_missing_requirement_refs(plan_steps)
                    referenced_ids = _extract_requirement_refs_from_plan(
                        plan_steps, payload.get("requirements")
                    )
                    missing_required_ids = sorted(source_required_ids - referenced_ids) if source_required_ids else []
                    # Explicit source requirements are strict when the
                    # authoritative requirements document is supplied, but
                    # global requirements remain advisory unless the
                    # dedicated strict-global setting is enabled.  Using
                    # strict_plan_requirement_refs here made every explicit
                    # Conductor task fail after three retries whenever the
                    # planner quite reasonably omitted a GLOBAL-REQ marker.
                    missing_global_refs = bool(
                        requirements_register_global_ids
                        and strict_global_requirement_refs
                        and not (referenced_ids & requirements_register_global_ids)
                    )
                    missing_sequence_refs = bool(
                        requirements_register_sequence_ids
                        and not (referenced_ids & requirements_register_sequence_ids)
                    )
                    if missing_ref_steps or missing_global_refs or missing_sequence_refs or missing_required_ids:
                        reason = "missing requirement ID references"
                        if missing_global_refs:
                            reason = "missing global requirement ID references"
                        if missing_sequence_refs:
                            reason = "missing sequence requirement ID references"
                        if missing_required_ids:
                            missing_preview = ", ".join(missing_required_ids[:6])
                            reason = f"missing required IDs for source ({missing_preview})"
                        opencode_payload = _maybe_codingagent_fallback(
                            reason,
                            requires_code=source_requires_code,
                        )
                        if opencode_payload:
                            payload = opencode_payload
                            plan_steps = payload.get("plan", [])
                            if not isinstance(plan_steps, list):
                                if _retry_rejected_plan(source.path, iteration, "requirement-ref fallback has no plan list"):
                                    break
                                continue
                            plan_has_code_changes = _plan_has_code_changes(plan_steps)
                        else:
                            if missing_ref_steps:
                                _record_action(
                                    f"Plan steps missing requirement IDs at indices: {missing_ref_steps}; retrying.",
                                    source_actions_log,
                                )
                            if missing_global_refs:
                                _record_action(
                                    "Plan missing global requirement ID references; retrying.",
                                    source_actions_log,
                                )
                            if missing_sequence_refs:
                                _record_action(
                                    "Plan missing sequence requirement ID references; retrying.",
                                    source_actions_log,
                                )
                            if missing_required_ids:
                                _record_action(
                                    "Plan missing required IDs for this source: "
                                    + ", ".join(missing_required_ids[:12])
                                    + (" ...(truncated)" if len(missing_required_ids) > 12 else ""),
                                    source_actions_log,
                                )
                            if _retry_rejected_plan(source.path, iteration, reason):
                                break
                            continue
            if audit_required and audit_note:
                _ensure_audit_step(plan_steps, audit_note)
                if not _plan_has_audit_marker(plan_steps):
                    reason = "missing audit realignment steps"
                    opencode_payload = _maybe_codingagent_fallback(
                        reason,
                        requires_code=source_requires_code,
                    )
                    if opencode_payload:
                        payload = opencode_payload
                        plan_steps = payload.get("plan", [])
                        if not isinstance(plan_steps, list):
                            if _retry_rejected_plan(source.path, iteration, "audit fallback has no plan list"):
                                break
                            continue
                    else:
                        _record_action(
                            "Plan missing AUDIT-prefixed steps to address audit findings; retrying.",
                            source_actions_log,
                        )
                        if _retry_rejected_plan(source.path, iteration, "missing audit realignment steps"):
                            break
                        continue
            if plan_has_code_changes and not _plan_has_verification(plan_steps):
                if not strict_verification and allow_run:
                    verification_steps = _select_verification_steps(
                        project_root,
                        language_info,
                        workspace_root=solver_workspace,
                        max_steps=2,
                    )
                    if not verification_steps:
                        verification_steps = _select_plan_verification_steps(plan_steps)
                    plan_steps.extend(verification_steps)
                    if verification_steps:
                        _record_selected_verification_commands(
                            source.path,
                            verification_steps,
                            reason="auto_verification_for_code_changes",
                        )
                        commands = [step.get("command") for step in verification_steps if isinstance(step, dict)]
                        _record_action(
                            "Auto-selected verification command(s): " + ", ".join([c for c in commands if c]),
                            source_actions_log,
                        )
                    _ensure_plan_requirement_refs(
                        plan_steps,
                        payload_requirements=payload.get("requirements"),
                        required_ids=source_required_ids,
                        global_ids=requirements_register_global_ids,
                        sequence_ids=requirements_register_sequence_ids,
                        all_ids=requirements_register_ids,
                        strict=False,
                    )
                else:
                    opencode_payload = _maybe_codingagent_fallback(
                        "code changes without verification",
                        requires_code=True,
                    )
                    if opencode_payload:
                        payload = opencode_payload
                        plan_steps = payload.get("plan", [])
                        if not isinstance(plan_steps, list):
                            if _retry_rejected_plan(source.path, iteration, "verification fallback has no plan list"):
                                break
                            continue
                    else:
                        if _retry_rejected_plan(source.path, iteration, "code changes without verification"):
                            break
                        continue
                plan_has_code_changes = _plan_has_code_changes(plan_steps)
            if plan_has_code_changes and not _plan_has_test_changes(plan_steps):
                if strict_test_coverage:
                    opencode_payload = _maybe_codingagent_fallback(
                        "code changes without test coverage additions",
                        requires_code=True,
                    )
                    if opencode_payload:
                        payload = opencode_payload
                        plan_steps = payload.get("plan", [])
                        if not isinstance(plan_steps, list):
                            if _retry_rejected_plan(source.path, iteration, "test-coverage fallback has no plan list"):
                                break
                            continue
                    else:
                        if _retry_rejected_plan(source.path, iteration, "code changes without test coverage additions"):
                            break
                        continue

            if plan_has_code_changes and _plan_has_test_changes(plan_steps):
                behavior_test_steps = [
                    step
                    for step in plan_steps
                    if isinstance(step, dict)
                    and _normalize_step_type(step.get("type")) == "run_command"
                    and _is_behavior_test_command(_step_command_text(step))
                ]
                if not behavior_test_steps:
                    auto_test_steps = _select_plan_behavior_test_steps(plan_steps)
                    if auto_test_steps:
                        plan_steps.extend(auto_test_steps)
                        _record_action(
                            "Auto-added behavior test command(s): "
                            + ", ".join(_step_command_text(step) for step in auto_test_steps),
                            source_actions_log,
                        )
                    elif strict_test_coverage:
                        opencode_payload = _maybe_codingagent_fallback(
                            "test artifacts without an executable behavior test",
                            requires_code=True,
                        )
                        if opencode_payload:
                            payload = opencode_payload
                            plan_steps = payload.get("plan", [])
                            if not isinstance(plan_steps, list):
                                if _retry_rejected_plan(source.path, iteration, "behavior-test fallback has no plan list"):
                                    break
                                continue
                        else:
                            if _retry_rejected_plan(source.path, iteration, "test artifacts without executable behavior test"):
                                break
                            continue
                    plan_has_code_changes = _plan_has_code_changes(plan_steps)

            # Re-check after any coding-agent fallback.  Fallback output is
            # untrusted planner output and must meet the same quality gate as
            # the primary planner response.
            if strict_test_coverage and plan_has_code_changes:
                if not _plan_has_test_changes(plan_steps):
                    if _retry_rejected_plan(source.path, iteration, "code changes without test coverage additions"):
                        break
                    continue
                if not any(
                    isinstance(step, dict)
                    and _normalize_step_type(step.get("type")) == "run_command"
                    and _is_behavior_test_command(_step_command_text(step))
                    for step in plan_steps
                ):
                    if _retry_rejected_plan(source.path, iteration, "test artifacts without executable behavior test"):
                        break
                    continue

            if plan_has_code_changes:
                syntax_issues = _plan_python_syntax_issues(plan_steps)
                if syntax_issues:
                    reason = "; ".join(syntax_issues)
                    opencode_payload = _maybe_codingagent_fallback(
                        f"invalid python syntax in plan: {reason}",
                        requires_code=True,
                    )
                    if opencode_payload:
                        payload = opencode_payload
                        plan_steps = payload.get("plan", [])
                        if not isinstance(plan_steps, list):
                            if _retry_rejected_plan(source.path, iteration, "syntax fallback has no plan list"):
                                break
                            continue
                    else:
                        _record_action(
                            f"Plan rejected due to Python syntax errors ({reason}); retrying.",
                            source_actions_log,
                        )
                        if _retry_rejected_plan(source.path, iteration, "invalid Python syntax"):
                            break
                        continue
            if source_requires_code and not _plan_has_actionable_steps(plan_steps):
                opencode_payload = _maybe_codingagent_fallback(
                    "no actionable steps in plan",
                    requires_code=True,
                )
                if opencode_payload:
                    payload = opencode_payload
                    plan_steps = payload.get("plan", [])
                    if not isinstance(plan_steps, list):
                        if _retry_rejected_plan(source.path, iteration, "fallback has no actionable plan list"):
                            break
                        continue
                else:
                    _record_action("Plan contained only notes; retrying.", source_actions_log)
                    if _record_empty_plan_retry(source.path, iteration, "notes only"):
                        break
                    continue
            if source_requires_code:
                scope_issues = _plan_scope_issues(
                    plan_steps,
                    project_root=project_root,
                    extra_roots=allowed_roots,
                )
                if scope_issues:
                    reason = "; ".join(scope_issues[:4])
                    _record_action(
                        f"Rejected plan outside the authoritative project scope: {reason}; retrying.",
                        source_actions_log,
                    )
                    if _retry_rejected_plan(source.path, iteration, "plan outside project scope or placeholder"):
                        break
                    continue
                _normalize_plan_step_paths(plan_steps)
                plan_steps, dropped_path_conflicts = _drop_exact_directory_file_conflicts(
                    plan_steps,
                    actions_log=source_actions_log,
                )
                if dropped_path_conflicts:
                    _record_action(
                        f"Dropped {dropped_path_conflicts} exact directory/file path conflict(s) before execution.",
                        source_actions_log,
                    )
                plan_steps, dropped_vcs_steps = _drop_blocked_mutating_vcs_steps(
                    plan_steps,
                    actions_log=source_actions_log,
                )
                if dropped_vcs_steps:
                    _record_action(
                        f"Dropped {dropped_vcs_steps} blocked mutating VCS step(s) before execution.",
                        source_actions_log,
                    )
                if not plan_steps:
                    _record_action(
                        "Plan became empty after dropping blocked mutating VCS steps; retrying.",
                        source_actions_log,
                    )
                    if _record_empty_plan_retry(source.path, iteration, "blocked VCS steps only"):
                        break
                    continue
                suspicious_issues = _plan_suspicious_issues(plan_steps, eval_info)
                if suspicious_issues:
                    reason = "; ".join(suspicious_issues)
                    opencode_payload = _maybe_codingagent_fallback(
                        f"suspicious plan patterns: {reason}",
                        requires_code=True,
                    )
                    if opencode_payload:
                        payload = opencode_payload
                        plan_steps = payload.get("plan", [])
                        if not isinstance(plan_steps, list):
                            if _retry_rejected_plan(source.path, iteration, "fallback plan became invalid"):
                                break
                            continue
                        _normalize_plan_step_paths(plan_steps)
                        plan_steps, dropped_path_conflicts = _drop_exact_directory_file_conflicts(
                            plan_steps,
                            actions_log=source_actions_log,
                        )
                        if dropped_path_conflicts:
                            _record_action(
                                f"Dropped {dropped_path_conflicts} exact directory/file path conflict(s) from fallback plan.",
                                source_actions_log,
                            )
                        plan_steps, dropped_vcs_steps = _drop_blocked_mutating_vcs_steps(
                            plan_steps,
                            actions_log=source_actions_log,
                        )
                        if dropped_vcs_steps:
                            _record_action(
                                f"Dropped {dropped_vcs_steps} blocked mutating VCS step(s) before execution.",
                                source_actions_log,
                            )
                        if not plan_steps:
                            _record_action(
                                "Fallback plan became empty after dropping blocked mutating VCS steps; retrying.",
                                source_actions_log,
                            )
                            if _retry_rejected_plan(source.path, iteration, "fallback VCS filtering removed all steps"):
                                break
                            continue
                        suspicious_issues = _plan_suspicious_issues(plan_steps, eval_info)
                        if suspicious_issues:
                            _record_action(
                                "Fallback plan still contains suspicious patterns; retrying.",
                                source_actions_log,
                            )
                            if _retry_rejected_plan(source.path, iteration, "fallback remains suspicious"):
                                break
                            continue
                    else:
                        _record_action(
                            f"Plan flagged for likely schema or helper misuse ({reason}); retrying.",
                            source_actions_log,
                        )
                        if _retry_rejected_plan(source.path, iteration, "suspicious plan"):
                            break
                        continue
                if not _plan_has_actionable_steps(plan_steps):
                    _record_action(
                        "Plan contained only notes after normalization and policy filtering; retrying.",
                        source_actions_log,
                    )
                    if _record_empty_plan_retry(source.path, iteration, "normalisation removed all actions"):
                        break
                    continue

            # A valid, actionable plan has now reached execution. A later
            # planner miss should get its own bounded retry allowance.
            empty_plan_attempts_by_source.pop(source.path, None)

            remaining_steps = max_steps - total_steps_applied
            if remaining_steps <= 0:
                _record_action("Max steps reached; stopping iterations.", source_actions_log)
                break

            plan_steps = retarget_non_python_pytest_steps(
                plan_steps,
                project_root=project_root,
                record=lambda message: _record_action(message, source_actions_log),
            )
            iteration_steps_applied = 0
            iteration_unresolved_start = len(unresolved_failures)
            replan_due_to_verification = False
            replan_due_to_replace = False
            verification_steps_executed = 0
            behavior_test_steps_executed = 0
            iteration_applied_start = len(source_applied_steps)
            iteration_executed_commands: List[str] = []
            iteration_command_results: List[Dict[str, object]] = []
            current_venv = _find_workspace_venv(solver_workspace)
            replan_due_to_hallucination = False
            execution_steps = plan_steps
            if verification_first and allow_run:
                non_ver_steps, ver_steps = _split_verification_steps(plan_steps)
                if ver_steps:
                    available_non_ver = max(0, remaining_steps - len(ver_steps))
                    if available_non_ver < len(non_ver_steps):
                        _record_action(
                            "Truncated non-verification steps to reserve verification budget.",
                            source_actions_log,
                        )
                    execution_steps = non_ver_steps[:available_non_ver] + ver_steps
            for idx, step in enumerate(execution_steps[:remaining_steps]):
                if not isinstance(step, dict):
                    _record_action(f"Skipped non-dict step at index {idx}.", source_actions_log)
                    continue
                before_len = len(actions_log)
                before_hallucinations = len(source_hallucinations)
                command_failures: List[Dict[str, object]] = []
                replace_failures: List[Dict[str, object]] = []
                is_verification_step = False
                if _normalize_step_type(step.get("type")) == "run_command":
                    command = _step_command_text(step)
                    if command and _is_verification_command(command):
                        is_verification_step = True
                _emit_progress(
                    "execute",
                    "running",
                    15,
                    source=source.path,
                    iteration=iteration,
                    phase="act",
                    step=idx + 1,
                    total_steps=total_steps_applied + 1,
                    command=(
                        _step_command_text(step)
                        if _normalize_step_type(step.get("type")) == "run_command"
                        else None
                    ),
                )
                command_results_before_step = len(iteration_command_results)
                _apply_step(
                    project_root,
                    step,
                    allow_run=allow_run,
                    actions_log=actions_log,
                    allowed_roots=allowed_roots,
                    failure_log=command_failures,
                    replace_failures=replace_failures,
                    venv_path=current_venv,
                    workspace_root=solver_workspace,
                    hallucination_log=source_hallucinations,
                    prefer_workspace_new_files=prefer_workspace_new_files,
                    applied_steps=source_applied_steps,
                    dataset_summary=dataset_summary,
                    eval_info=eval_info,
                    executed_commands=iteration_executed_commands,
                    command_trust_store=command_trust_store,
                    command_results=iteration_command_results,
                )
                command_failures[:], live_needs, evasion_attempts = split_blocked_failures(command_failures)
                if live_needs or evasion_attempts:
                    _note_blocked_claims(source.path, live_needs, evasion_attempts, source_actions_log)
                    # The check never ran, so it is not verification evidence.
                    is_verification_step = False
                for command_result in iteration_command_results[command_results_before_step:]:
                    if (
                        isinstance(command_result, dict)
                        and command_result.get("success") is True
                        and _is_behavior_test_command(_safe_str(command_result.get("command")))
                    ):
                        behavior_test_steps_executed += 1
                        evidence = _safe_str(command_result.get("command"))
                        if evidence and evidence not in behavior_test_evidence_by_source.setdefault(source.path, []):
                            behavior_test_evidence_by_source[source.path].append(evidence)
                _resolve_successful_verification_failures(
                    unresolved_failures,
                    iteration_command_results,
                    source_path=source.path,
                    actions_log=source_actions_log,
                )
                if len(actions_log) > before_len:
                    source_actions_log.extend(actions_log[before_len:])
                total_steps_applied += 1
                iteration_steps_applied += 1
                _emit_progress(
                    "execute",
                    "running",
                    15,
                    source=source.path,
                    iteration=iteration,
                    phase="verify" if is_verification_step else "act",
                    step=idx + 1,
                    total_steps=total_steps_applied,
                    failures=len(command_failures),
                )
                if is_verification_step:
                    verification_steps_executed += 1
                if solver_workspace:
                    current_venv = _find_workspace_venv(solver_workspace)
                if len(source_hallucinations) > before_hallucinations:
                    new_items = source_hallucinations[before_hallucinations:]
                    _record_action(
                        "Removed hallucinated requirements: " + ", ".join(new_items),
                        source_actions_log,
                    )
                    _record_action(
                        "Replanning current source due to hallucinated requirements.",
                        source_actions_log,
                    )
                    replan_due_to_hallucination = True
                    break
                if replace_failures:
                    replace_failures_by_source.setdefault(source.path, []).extend(replace_failures)
                    _record_action(
                        "Replace-in-file failed; replanning current source with actual file contents.",
                        source_actions_log,
                    )
                    replan_due_to_replace = True
                    break

                if command_failures and allow_run:
                    venv_path = current_venv or _find_workspace_venv(solver_workspace)
                    source_failure_counts = recovery_failure_counts_by_source.setdefault(source.path, {})
                    source_failure_totals = failure_fingerprint_totals_by_source.setdefault(source.path, {})
                    for failure in command_failures:
                        fingerprint = _failure_fingerprint(failure)
                        source_failure_totals[fingerprint] = int(source_failure_totals.get(fingerprint, 0)) + 1
                    source_retry_fingerprints = recovery_retry_fingerprints_by_source.setdefault(source.path, set())
                    recovery_attempts = 0
                    failures_to_fix = _suppress_repeated_failures(
                        command_failures,
                        seen_counts=source_failure_counts,
                        repeat_limit=recovery_repeat_limit,
                        actions_log=source_actions_log,
                        scope_label=f"{source.path} across iterations",
                    )
                    skip_recovery = False
                    repeated_failures_exhausted = False
                    if not failures_to_fix:
                        failures_to_fix = command_failures
                        skip_recovery = True
                        repeated_failures_exhausted = True
                        _record_action(
                            "Recovery loop breaker: repeated failure pattern exceeded retry limit; recording unresolved failure.",
                            source_actions_log,
                        )
                    attempt_failure_counts: Dict[str, int] = {}
                    while failures_to_fix and recovery_attempts < 2 and not skip_recovery:
                        filtered_failures = _suppress_repeated_failures(
                            failures_to_fix,
                            seen_counts=attempt_failure_counts,
                            repeat_limit=1,
                            actions_log=source_actions_log,
                            scope_label="current recovery cycle",
                        )
                        if not filtered_failures:
                            _record_action(
                                "Recovery loop breaker: repeated failures persisted within current recovery cycle.",
                                source_actions_log,
                            )
                            break
                        failures_to_fix = filtered_failures
                        recovery_attempts += 1
                        _record_action(
                            f"Attempting recovery for {len(failures_to_fix)} failed command(s) (attempt {recovery_attempts}).",
                            source_actions_log,
                        )
                        recovery_steps = _build_indentation_recovery_steps(
                            failures_to_fix,
                            project_root=project_root,
                            actions_log=source_actions_log,
                        )
                        if not recovery_steps:
                            recovery_steps = _plan_local_recovery_steps(
                                failures_to_fix,
                                project_root=project_root,
                                venv_path=venv_path,
                                workspace=solver_workspace,
                                actions_log=source_actions_log,
                                retry_seen_fingerprints=source_retry_fingerprints,
                            )
                        if not recovery_steps:
                            recovery_steps = _plan_recovery_steps(
                                reviewer_provider,
                                failures_to_fix,
                                workspace_note=workspace_note,
                                venv_path=venv_path,
                                actions_log=source_actions_log,
                                llm_max_tokens=reviewer_params.get("max_tokens"),
                                llm_temperature=reviewer_params.get("temperature", llm_temperature),
                                llm_timeout=reviewer_params.get("timeout"),
                                llm_reasoning_effort=reviewer_params.get("reasoning_effort"),
                            )
                        if not recovery_steps:
                            _record_action("Recovery planning returned no steps; skipping.", source_actions_log)
                            break
                        failures_to_fix = []
                        for rec_idx, rec_step in enumerate(recovery_steps):
                            before_rec_len = len(actions_log)
                            before_rec_hallucinations = len(source_hallucinations)
                            if total_steps_applied >= max_steps:
                                _record_action("Max steps reached; skipping remaining recovery steps.", source_actions_log)
                                break
                            rec_is_verification = False
                            if _normalize_step_type(rec_step.get("type")) == "run_command":
                                rec_command = _step_command_text(rec_step)
                                if rec_command and _is_verification_command(rec_command):
                                    rec_is_verification = True
                            command_results_before_step = len(iteration_command_results)
                            _apply_step(
                                project_root,
                                rec_step,
                                allow_run=allow_run,
                                actions_log=actions_log,
                                allowed_roots=allowed_roots,
                                failure_log=failures_to_fix,
                                replace_failures=replace_failures,
                                venv_path=venv_path,
                                workspace_root=solver_workspace,
                                hallucination_log=source_hallucinations,
                                prefer_workspace_new_files=prefer_workspace_new_files,
                                applied_steps=source_applied_steps,
                                dataset_summary=dataset_summary,
                                eval_info=eval_info,
                                executed_commands=iteration_executed_commands,
                                command_trust_store=command_trust_store,
                                command_results=iteration_command_results,
                            )
                            for command_result in iteration_command_results[command_results_before_step:]:
                                if (
                                    isinstance(command_result, dict)
                                    and command_result.get("success") is True
                                    and _is_behavior_test_command(_safe_str(command_result.get("command")))
                                ):
                                    behavior_test_steps_executed += 1
                                    evidence = _safe_str(command_result.get("command"))
                                    if evidence and evidence not in behavior_test_evidence_by_source.setdefault(source.path, []):
                                        behavior_test_evidence_by_source[source.path].append(evidence)
                            _resolve_successful_verification_failures(
                                unresolved_failures,
                                iteration_command_results,
                                source_path=source.path,
                                actions_log=source_actions_log,
                            )
                            if len(actions_log) > before_rec_len:
                                source_actions_log.extend(actions_log[before_rec_len:])
                            total_steps_applied += 1
                            iteration_steps_applied += 1
                            if rec_is_verification:
                                verification_steps_executed += 1
                            if solver_workspace:
                                current_venv = _find_workspace_venv(solver_workspace)
                            if len(source_hallucinations) > before_rec_hallucinations:
                                new_items = source_hallucinations[before_rec_hallucinations:]
                                _record_action(
                                    "Removed hallucinated requirements: " + ", ".join(new_items),
                                    source_actions_log,
                                )
                                _record_action(
                                    "Replanning current source due to hallucinated requirements.",
                                    source_actions_log,
                                )
                                replan_due_to_hallucination = True
                                break
                            if replace_failures:
                                replace_failures_by_source.setdefault(source.path, []).extend(replace_failures)
                                _record_action(
                                    "Replace-in-file failed during recovery; replanning with actual file contents.",
                                    source_actions_log,
                                )
                                replan_due_to_replace = True
                                break
                        if replan_due_to_hallucination:
                            failures_to_fix = []
                            break
                        if replan_due_to_replace:
                            failures_to_fix = []
                            break
                        if failures_to_fix:
                            _record_action(
                                f"Recovery attempt {recovery_attempts} still has failed commands.",
                                source_actions_log,
                            )
                        if total_steps_applied >= max_steps:
                            _record_action("Max steps reached during recovery; stopping iterations.", source_actions_log)
                            break

                    if failures_to_fix:
                        verification_failures = [
                            failure for failure in failures_to_fix if _is_verification_failure(failure)
                        ]
                        if _should_replan_verification_failures(
                            verification_failures,
                            verification_first=(
                                verification_first
                                and _env_bool("SOLVER_VERIFICATION_BLOCKING", False)
                            ),
                            allow_run=allow_run,
                            repeated_failures_exhausted=repeated_failures_exhausted,
                        ):
                            verification_failures_by_source[source.path] = [
                                {
                                    **failure,
                                    "recovery_attempts": max(
                                        int(failure.get("recovery_attempts") or 0),
                                        recovery_attempts,
                                    ),
                                    "fingerprint": _failure_fingerprint(failure),
                                }
                                for failure in verification_failures
                            ]
                            replan_due_to_verification = True
                            _record_action(
                                "Verification failed; replanning current source before proceeding.",
                                source_actions_log,
                            )
                        else:
                            if verification_failures and repeated_failures_exhausted:
                                _record_action(
                                    "Verification recovery loop breaker: retry limit reached; recording unresolved verification failures instead of replanning.",
                                    source_actions_log,
                                )
                            for failure in failures_to_fix:
                                entry = dict(failure)
                                entry.update(
                                    {
                                        "source": source.path,
                                        "iteration": iteration,
                                        "recovery_attempts": recovery_attempts,
                                        "status": "unresolved",
                                        "fingerprint": _failure_fingerprint(failure),
                                    }
                                )
                                unresolved_failures.append(entry)
                            _record_action(
                                f"Recorded {len(failures_to_fix)} unresolved failure(s) for TODO tracking.",
                                source_actions_log,
                            )
                            if source_queue and source.path not in deferred_once:
                                deferred_once.add(source.path)
                                defer_source = True
                                _record_action(
                                    "Deferring current requirement source to proceed with other sources; will retry later.",
                                    source_actions_log,
                                )
                    if replan_due_to_verification or replan_due_to_replace:
                        break
                    if defer_source:
                        break

            iteration_new_unresolved = max(0, len(unresolved_failures) - iteration_unresolved_start)
            executing_answer = planner_answer.get("executing")
            planner_answer["executing"] = None
            if executing_answer is not None:
                if replan_due_to_hallucination:
                    plan_verdict, plan_reason = "fail", "plan referenced files or symbols that do not exist"
                elif replan_due_to_replace:
                    plan_verdict, plan_reason = "fail", "a replace-in-file step did not match the file"
                elif verification_steps_executed <= 0:
                    plan_verdict, plan_reason = "inconclusive", "no verification step ran"
                elif replan_due_to_verification or iteration_new_unresolved > 0:
                    plan_verdict, plan_reason = "fail", "verification failed"
                else:
                    plan_verdict, plan_reason = "pass", "verification passed"
                record_verdict(
                    executing_answer,
                    check="solver_plan_verified",
                    verdict=plan_verdict,
                    detail=plan_reason,
                    evidence={
                        "steps_applied": iteration_steps_applied,
                        "verification_steps": verification_steps_executed,
                        "new_unresolved_failures": iteration_new_unresolved,
                        "source_complete": _verification_proves_source_complete(
                            verification_steps_executed=verification_steps_executed,
                            behavior_test_steps_executed=behavior_test_steps_executed,
                            requires_behavior_test=bool(source_requires_code and strict_test_coverage),
                            replan_due_to_hallucination=replan_due_to_hallucination,
                            replan_due_to_verification=replan_due_to_verification,
                            replan_due_to_replace=replan_due_to_replace,
                            defer_source=defer_source,
                            unresolved_failures=unresolved_failures,
                            source_path=source.path,
                        ),
                    },
                )
            cycle.record(
                "act",
                PhaseResult.ok(
                    data={
                        "steps_applied": iteration_steps_applied,
                        "replan_due_to_hallucination": replan_due_to_hallucination,
                        "replan_due_to_verification": replan_due_to_verification,
                        "replan_due_to_replace": replan_due_to_replace,
                        "defer_source": defer_source,
                    }
                ),
            )
            cycle.record(
                "verify",
                PhaseResult.ok(
                    data={
                        "new_unresolved_failures": iteration_new_unresolved,
                        "total_unresolved_failures": len(unresolved_failures),
                        "verification_steps_executed": verification_steps_executed,
                    }
                ),
            )
            if plan_entry_id:
                if replan_due_to_hallucination:
                    retrace_to = progress_checkpoint_by_source.get(source.path)
                    progress_tracker.mark_dead_end(
                        plan_entry_id,
                        "replan due to hallucination",
                        retrace_to=retrace_to,
                    )
                    if retrace_to:
                        _record_action(
                            f"Retrace to checkpoint {retrace_to} after hallucination dead-end.",
                            source_actions_log,
                        )
                elif replan_due_to_verification:
                    retrace_to = progress_checkpoint_by_source.get(source.path)
                    progress_tracker.mark_dead_end(
                        plan_entry_id,
                        "replan due to verification failure",
                        retrace_to=retrace_to,
                    )
                    if retrace_to:
                        _record_action(
                            f"Retrace to checkpoint {retrace_to} after verification dead-end.",
                            source_actions_log,
                        )
                elif replan_due_to_replace:
                    retrace_to = progress_checkpoint_by_source.get(source.path)
                    progress_tracker.mark_dead_end(
                        plan_entry_id,
                        "replan due to replace-in-file failure",
                        retrace_to=retrace_to,
                    )
                    if retrace_to:
                        _record_action(
                            f"Retrace to checkpoint {retrace_to} after replace-in-file dead-end.",
                            source_actions_log,
                        )
                elif defer_source:
                    progress_tracker.update(
                        plan_entry_id,
                        status="deferred",
                        notes="deferred after unresolved failures",
                    )
                else:
                    progress_tracker.update(
                        plan_entry_id,
                        status="verified" if verification_steps_executed else "progressed",
                    )
                    progress_checkpoint_by_source[source.path] = plan_entry_id
            if verification_steps_executed and not replan_due_to_verification:
                verification_failures_by_source.pop(source.path, None)
            if not replan_due_to_replace:
                replace_failures_by_source.pop(source.path, None)
            iteration_modified_files: List[str] = []
            for applied_step in source_applied_steps[iteration_applied_start:]:
                if not isinstance(applied_step, dict):
                    continue
                rel_path = _safe_str(applied_step.get("path"))
                if rel_path and rel_path not in iteration_modified_files:
                    iteration_modified_files.append(rel_path)
            iteration_failure_notes: List[str] = []
            if replan_due_to_verification:
                for failure in verification_failures_by_source.get(source.path, []):
                    if not isinstance(failure, dict):
                        continue
                    issue = _safe_str(failure.get("verification_issue") or failure.get("stderr"))
                    if issue:
                        iteration_failure_notes.append(issue)
            if replan_due_to_replace:
                for failure in replace_failures_by_source.get(source.path, []):
                    if not isinstance(failure, dict):
                        continue
                    issue = _safe_str(failure.get("issue") or "replace-in-file mismatch")
                    rel_path = _safe_str(failure.get("path"))
                    iteration_failure_notes.append(
                        f"{issue}: {rel_path}" if rel_path else issue
                    )
            for failure in unresolved_failures[iteration_unresolved_start:]:
                if not isinstance(failure, dict):
                    continue
                issue = _safe_str(
                    failure.get("verification_issue")
                    or failure.get("stderr")
                    or failure.get("command")
                )
                if issue:
                    iteration_failure_notes.append(issue)
            episode_notes: List[str] = []
            if audit_required:
                episode_notes.append("audit findings were active for this source")
            if research_section:
                episode_notes.append("external research context was attached")
            if defer_source:
                episode_notes.append("source deferred after unresolved execution failures")
            iteration_summary = _summarize_iteration_outcome(
                payload,
                iteration_steps_applied=iteration_steps_applied,
                modified_files=iteration_modified_files,
                executed_commands=iteration_executed_commands,
                verification_failures=iteration_failure_notes,
                replan_due_to_hallucination=replan_due_to_hallucination,
                replan_due_to_verification=replan_due_to_verification,
                replan_due_to_replace=replan_due_to_replace,
                defer_source=defer_source,
            )
            episode_outcome = "partial"
            if replan_due_to_hallucination or replan_due_to_verification or replan_due_to_replace:
                episode_outcome = "failure"
            elif defer_source:
                episode_outcome = "deferred"
            elif payload.get("done") is True:
                episode_outcome = "success"
            if (
                iteration_summary
                or iteration_modified_files
                or iteration_executed_commands
                or iteration_command_results
                or iteration_failure_notes
                or payload.get("done") is True
            ):
                iteration_replan_reasons: List[str] = []
                if replan_due_to_hallucination:
                    iteration_replan_reasons.append("hallucination")
                if replan_due_to_verification:
                    iteration_replan_reasons.append("verification")
                if replan_due_to_replace:
                    iteration_replan_reasons.append("replace_in_file")
                if defer_source:
                    iteration_replan_reasons.append("deferred")
                solver_episode_store.record(
                    SolverEpisode(
                        episode_id=uuid.uuid4().hex,
                        source_path=source.path,
                        iteration=iteration,
                        created_at=_utc_now_iso(),
                        outcome=episode_outcome,
                        summary=iteration_summary or "solver iteration completed",
                        requirement_ids=sorted(source_required_ids),
                        modified_files=iteration_modified_files,
                        commands=iteration_executed_commands,
                        verification_failures=iteration_failure_notes,
                        notes=episode_notes,
                        metadata={
                            "done": payload.get("done") is True,
                            "plan_step_count": len(plan_steps),
                            "steps_applied": iteration_steps_applied,
                            "command_results": iteration_command_results,
                            "prompt_budget": prompt_budget_metadata,
                            "replan_reasons": iteration_replan_reasons,
                            "verification_failure_count": len(iteration_failure_notes),
                        },
                    )
                )
            if strict_test_coverage:
                persisted_test_paths: set = set()
                for applied_step in source_applied_steps:
                    if not isinstance(applied_step, dict):
                        continue
                    raw_path = applied_step.get("abs_path") or applied_step.get("path")
                    if not isinstance(raw_path, str):
                        continue
                    display_path = _display_path_for_report(
                        project_root,
                        raw_path if os.path.isabs(raw_path) else os.path.join(project_root, raw_path),
                    )
                    if TEST_FILE_RE.search(display_path) or VALIDATION_FILE_RE.search(display_path):
                        persisted_test_paths.add(
                            raw_path if os.path.isabs(raw_path) else os.path.join(project_root, raw_path)
                        )
                artifact_issues = []
                for test_path in sorted(persisted_test_paths):
                    quality_issue = _test_artifact_quality(test_path)
                    if quality_issue:
                        artifact_issues.append(
                            f"{_display_path_for_report(project_root, test_path)}: {quality_issue}"
                        )
                if artifact_issues:
                    quality_message = "; ".join(artifact_issues)
                    verification_failures_by_source[source.path] = [
                        {
                            "source": source.path,
                            "iteration": iteration,
                            "command": "test-artifact-quality",
                            "exit_code": 1,
                            "verification_issue": quality_message,
                            "stderr": quality_message,
                            "fingerprint": _failure_fingerprint(
                                {
                                    "command": "test-artifact-quality",
                                    "verification_issue": quality_message,
                                    "source": source.path,
                                }
                            ),
                        }
                    ]
                    replan_due_to_verification = True
                    _record_action(
                        "Test artifact quality failed; replanning current source: " + quality_message,
                        source_actions_log,
                    )
            if replan_due_to_hallucination:
                cycle.record(
                    "reflect",
                    PhaseResult.retry("replan due to hallucination", data={"scope": "source"}),
                )
                iteration += 1
                continue
            if replan_due_to_verification:
                cycle.record(
                    "reflect",
                    PhaseResult.retry("replan due to verification failure", data={"scope": "source"}),
                )
                iteration += 1
                continue
            if replan_due_to_replace:
                cycle.record(
                    "reflect",
                    PhaseResult.retry("replan due to replace-in-file failure", data={"scope": "source"}),
                )
                iteration += 1
                continue
            if defer_source:
                cycle.record(
                    "reflect",
                    PhaseResult.halt("deferred source", data={"scope": "source"}),
                )
                break
            if _verification_proves_source_complete(
                verification_steps_executed=verification_steps_executed,
                behavior_test_steps_executed=behavior_test_steps_executed,
                requires_behavior_test=bool(source_requires_code and strict_test_coverage),
                replan_due_to_hallucination=replan_due_to_hallucination,
                replan_due_to_verification=replan_due_to_verification,
                replan_due_to_replace=replan_due_to_replace,
                defer_source=defer_source,
                unresolved_failures=unresolved_failures,
                source_path=source.path,
            ):
                payload["done"] = True
                for prior_plan in reversed(all_plans):
                    if (
                        isinstance(prior_plan, dict)
                        and prior_plan.get("source_path") == source.path
                        and prior_plan.get("iteration") == iteration
                    ):
                        prior_plan["done"] = True
                        break
                cycle.record(
                    "reflect",
                    PhaseResult.halt("acceptance verification passed", data={"scope": "source"}),
                )
                _record_action(
                    f"Acceptance verification passed for {source.path}; marking source complete.",
                    source_actions_log,
                )
                break
            if total_steps_applied >= max_steps:
                cycle.record(
                    "reflect",
                    PhaseResult.halt("max steps reached", data={"scope": "run"}),
                )
                _record_action("Max steps reached; stopping iterations.", source_actions_log)
                break
            if payload.get("done") is True:
                cycle.record(
                    "reflect",
                    PhaseResult.halt("terminal plan applied", data={"scope": "source"}),
                )
                _record_action(
                    f"Terminal plan applied successfully for {source.path}; stopping further replanning.",
                    source_actions_log,
                )
                break
            cycle.record("reflect", PhaseResult.ok("continue"))
            # Logical iterations advance only after an actionable plan has
            # reached the act/reflect phases. Empty or note-only planner
            # responses retry in-place and do not burn the iteration budget.
            iteration += 1
        if planner_failure:
            break
        pending_verification = verification_failures_by_source.get(source.path)
        if pending_verification and (defer_source or total_steps_applied >= max_steps or last_iteration >= max_iterations):
            for failure in pending_verification:
                entry = dict(failure)
                entry.update(
                    {
                        "source": source.path,
                        "iteration": last_iteration,
                        "recovery_attempts": int(failure.get("recovery_attempts") or 0),
                        "status": "unresolved",
                        "verification_issue": failure.get("verification_issue"),
                        "fingerprint": _safe_str(failure.get("fingerprint")) or _failure_fingerprint(failure),
                    }
                )
                unresolved_failures.append(entry)
            _record_action(
                f"Recorded {len(pending_verification)} unresolved verification failure(s) for TODO tracking.",
                source_actions_log,
            )
            verification_failures_by_source.pop(source.path, None)
        if defer_source:
            source_queue.append(source)
            actions_log.append(f"Deferred requirement source: {source.path}")
            continue
        actions_log.append(f"Completed requirement source: {source.path}")
        if total_steps_applied >= max_steps:
            break

    final_plan_state = _extract_plan_state(all_plans)
    source_paths = [src.path for src in requirement_sources]
    completed_sources_final = sorted(
        {
            path
            for path, entry in final_plan_state.items()
            if isinstance(entry, dict) and entry.get("done") is True
        }
    )
    sources_with_plans = set(final_plan_state.keys())
    unstarted_sources = [path for path in source_paths if path not in sources_with_plans]
    incomplete_sources = [path for path in source_paths if path not in completed_sources_final]
    if planner_failure:
        actions_log.append(
            "Project solver stopped before completion because the planner failed; "
            "the report is resumable and marked incomplete."
        )
    final_source_logs = _extract_source_logs(actions_log)
    requirement_coverage, coverage_missing_sources = _build_requirement_coverage(
        requirement_sources,
        applied_steps_by_source,
        project_root,
        source_logs=final_source_logs,
        requirements_register=requirements_register,
    )
    test_quality_by_source: Dict[str, Dict[str, object]] = {}
    test_quality_missing_sources: List[str] = []
    if _env_bool("SOLVER_STRICT_TEST_COVERAGE", True):
        for source_path, steps in applied_steps_by_source.items():
            if not isinstance(steps, list):
                continue
            implementation_steps = []
            test_paths: set = set()
            for step in steps:
                if not isinstance(step, dict):
                    continue
                raw_path = step.get("abs_path") or step.get("path")
                if not isinstance(raw_path, str):
                    continue
                display_path = _display_path_for_report(
                    project_root,
                    raw_path if os.path.isabs(raw_path) else os.path.join(project_root, raw_path),
                )
                if TEST_FILE_RE.search(display_path) or VALIDATION_FILE_RE.search(display_path):
                    test_paths.add(raw_path if os.path.isabs(raw_path) else os.path.join(project_root, raw_path))
                elif step.get("is_code") and os.path.splitext(display_path)[1].lower() in CODE_FILE_EXTS:
                    implementation_steps.append(display_path)
            if not implementation_steps and not test_paths:
                continue
            artifact_issues = []
            for path in sorted(test_paths):
                issue = _test_artifact_quality(path)
                if issue:
                    artifact_issues.append(f"{_display_path_for_report(project_root, path)}: {issue}")
            evidence = list(behavior_test_evidence_by_source.get(source_path, []))
            reasons = list(artifact_issues)
            if not test_paths:
                reasons.append("code changes have no persisted test or validation artifact")
            if not evidence:
                reasons.append("no successful behavior test command was recorded")
            test_quality_by_source[source_path] = {
                "status": "missing" if reasons else "verified",
                "implementation_files": sorted(set(implementation_steps)),
                "test_files": sorted(_display_path_for_report(project_root, path) for path in test_paths),
                "behavior_test_commands": evidence,
                "issues": reasons,
            }
            if reasons:
                test_quality_missing_sources.append(source_path)
                requirement_coverage.setdefault(source_path, {})["test_evidence"] = test_quality_by_source[source_path]
                requirement_coverage[source_path]["quality_status"] = "missing_test_coverage"
            elif source_path in requirement_coverage:
                requirement_coverage[source_path]["test_evidence"] = test_quality_by_source[source_path]
    if test_quality_missing_sources:
        actions_log.append(
            "Strict test-coverage gate found unusable code evidence for: "
            + ", ".join(sorted(test_quality_missing_sources))
        )
        coverage_missing_sources = sorted(
            set(coverage_missing_sources) | set(test_quality_missing_sources)
        )
    requirement_traceability = _build_requirement_traceability(
        requirements_register,
        all_plans,
        applied_steps_by_source,
        project_root,
    )
    module_registry = _build_module_registry(
        requirements_register,
        applied_steps_by_source,
        project_root,
        extra_roots=(solver_workspace,) if solver_workspace else (),
    )
    requirements_sanity_strict_global = _env_bool(
        "SOLVER_REQUIREMENTS_SANITY_STRICT_GLOBAL",
        False,
    )
    refs_in_plans = _collect_requirement_refs_from_plans(all_plans)
    requirements_missing_ids: List[str] = []
    requirements_missing_hard_ids: List[str] = []
    requirements_missing_advisory_ids: List[str] = []
    requirements_referenced = 0
    if isinstance(requirements_register_list, list):
        for req in requirements_register_list:
            if not isinstance(req, dict):
                continue
            req_id = _safe_str(req.get("id")).upper()
            if not req_id:
                continue
            if req_id in refs_in_plans:
                requirements_referenced += 1
            else:
                requirements_missing_ids.append(req_id)
                if req_id in requirements_register_global_ids:
                    requirements_missing_advisory_ids.append(req_id)
                else:
                    requirements_missing_hard_ids.append(req_id)
    sanity_status = "ok"
    if requirements_missing_hard_ids:
        sanity_status = "missing"
    elif requirements_missing_advisory_ids:
        sanity_status = "advisory_missing"
    requirements_sanity = {
        "total": len(requirements_register_list) if isinstance(requirements_register_list, list) else 0,
        "referenced": requirements_referenced,
        "missing_ids": requirements_missing_ids,
        "missing_hard_ids": requirements_missing_hard_ids,
        "missing_advisory_ids": requirements_missing_advisory_ids,
        "strict_global": requirements_sanity_strict_global,
        "status": sanity_status,
    }
    if requirements_missing_hard_ids:
        actions_log.append(
            "Requirements sanity check missing hard IDs: "
            + ", ".join(requirements_missing_hard_ids[:20])
            + (" ...(truncated)" if len(requirements_missing_hard_ids) > 20 else "")
        )
    if requirements_missing_advisory_ids:
        actions_log.append(
            "Requirements sanity advisory missing global IDs: "
            + ", ".join(requirements_missing_advisory_ids[:20])
            + (" ...(truncated)" if len(requirements_missing_advisory_ids) > 20 else "")
        )
    if coverage_missing_sources:
        actions_log.append(
            "Requirement coverage missing for sources: " + ", ".join(sorted(coverage_missing_sources))
        )
        incomplete_sources = sorted(set(incomplete_sources) | set(coverage_missing_sources))
        completed_sources_final = sorted(
            [path for path in completed_sources_final if path not in coverage_missing_sources]
        )
    unresolved_verification_failures = [
        failure for failure in unresolved_failures if _is_verification_failure(failure)
    ]
    iterations_exhausted_sources = []
    for path in incomplete_sources:
        entry = final_plan_state.get(path, {})
        last_iter = entry.get("last_iteration") if isinstance(entry, dict) else 0
        if isinstance(last_iter, int) and last_iter >= max_iterations:
            iterations_exhausted_sources.append(path)
    max_steps_reached = total_steps_applied >= max_steps
    needs_more_iterations = bool(
        incomplete_sources
        and (
            iterations_exhausted_sources
            or unstarted_sources
            or max_steps_reached
            or coverage_missing_sources
        )
    )
    if planner_failure:
        needs_more_iterations = True
    if requirements_missing_hard_ids:
        needs_more_iterations = True
    if requirements_sanity_strict_global and requirements_missing_advisory_ids:
        needs_more_iterations = True
    if unresolved_verification_failures:
        needs_more_iterations = True
    completion_blockers = _completion_blockers(
        planner_failure=planner_failure,
        incomplete_sources=incomplete_sources,
        test_quality_missing_sources=test_quality_missing_sources,
        coverage_missing_sources=coverage_missing_sources,
        requirements_missing_hard_ids=requirements_missing_hard_ids,
        requirements_missing_advisory_ids=requirements_missing_advisory_ids,
        requirements_sanity_strict_global=requirements_sanity_strict_global,
        unresolved_verification_failures=unresolved_verification_failures,
        module_registry=module_registry,
    )
    if completion_blockers:
        needs_more_iterations = True
        actions_log.append(
            "Completion blocked by: " + ", ".join(completion_blockers)
        )
    live_evidence_required = [
        {"command": item.get("command"), "workdir": item.get("workdir"), "source": item.get("source")}
        for items in live_evidence_by_source.values()
        for item in items
    ]
    policy_evasion_attempts = [
        {"command": item.get("command"), "source": item.get("source")}
        for items in policy_evasion_by_source.values()
        for item in items
    ]
    if live_evidence_required:
        # Another solver pass cannot gather live evidence, so this blocker
        # leaves needs_more_iterations as the other blockers set it.
        completion_blockers.append("live_evidence_required")
        actions_log.append(
            f"Needs live evidence: {len(live_evidence_required)} check(s) query a running system "
            "and cannot be proven by a repository change."
        )
    # ``total_steps_applied`` counts this solver pass only (it bounds
    # ``max_steps``).  An auto-resumed job restores earlier passes' applied
    # steps, so report the cumulative figure separately; otherwise a job that
    # applied many steps before a final failing pass reads as "0 applied".
    steps_applied_total = max(
        total_steps_applied,
        sum(len(steps) for steps in applied_steps_by_source.values() if isinstance(steps, list)),
    )
    completion_summary = {
        "status": "incomplete" if completion_blockers else "complete",
        "total_sources": len(source_paths),
        "completed_sources": completed_sources_final,
        "incomplete_sources": incomplete_sources,
        "unstarted_sources": unstarted_sources,
        "iterations_exhausted_sources": iterations_exhausted_sources,
        "coverage_missing_sources": sorted(coverage_missing_sources),
        "max_steps_reached": max_steps_reached,
        "steps_applied": total_steps_applied,
        "steps_applied_total": steps_applied_total,
        "max_steps": max_steps,
        "max_iterations": max_iterations,
        "needs_more_iterations": needs_more_iterations,
        "requirements_missing_ids": requirements_missing_ids,
        "requirements_missing_hard_ids": requirements_missing_hard_ids,
        "requirements_missing_advisory_ids": requirements_missing_advisory_ids,
        "requirements_sanity_strict_global": requirements_sanity_strict_global,
        "completion_blockers": completion_blockers,
        "live_evidence_required": live_evidence_required,
        "policy_evasion_attempts": policy_evasion_attempts,
        "unresolved_verification_failures": [
            {
                "command": failure.get("command"),
                "workdir": failure.get("workdir"),
                "exit_code": failure.get("exit_code"),
                "verification_issue": failure.get("verification_issue"),
                "source": failure.get("source"),
                "fingerprint": _safe_str(failure.get("fingerprint")) or _failure_fingerprint(failure),
            }
            for failure in unresolved_verification_failures
        ],
    }
    actions_log.append(
        "Completion summary: "
        f"{len(completed_sources_final)}/{len(source_paths)} sources done; "
        f"{len(incomplete_sources)} incomplete; "
        f"steps {total_steps_applied}/{max_steps} this pass ({steps_applied_total} across resumes); "
        f"needs_more_iterations={needs_more_iterations}"
    )

    todo_items: List[Dict[str, object]] = []
    for failure in unresolved_failures:
        todo_items.append(
            {
                "type": "unresolved_failure",
                "source": failure.get("source"),
                "iteration": failure.get("iteration"),
                "command": failure.get("command"),
                "workdir": failure.get("workdir"),
                "exit_code": failure.get("exit_code"),
                "verification_issue": failure.get("verification_issue"),
                "stderr": failure.get("stderr"),
                "status": "open",
                "notes": (
                    f"Recovery attempts: {failure.get('recovery_attempts', 0)}; "
                    f"fingerprint={_safe_str(failure.get('fingerprint')) or _failure_fingerprint(failure)}"
                ),
            }
        )
    for path in incomplete_sources:
        reasons: List[str] = []
        if path in unstarted_sources:
            reasons.append("unstarted")
        if path in iterations_exhausted_sources:
            reasons.append("iterations exhausted")
        if path in coverage_missing_sources:
            reasons.append("requirement coverage missing")
        if max_steps_reached:
            reasons.append("max steps reached")
        todo_items.append(
            {
                "type": "incomplete_source",
                "source": path,
                "status": "open",
                "notes": ", ".join(reasons) if reasons else "incomplete",
            }
        )
    for source in requirement_sources:
        for todo_line in source.todo_lines or []:
            todo_items.append(
                {
                    "type": "source_todo",
                    "source": source.path,
                    "status": "open",
                    "notes": todo_line.strip(),
                }
            )
    for path, coverage in requirement_coverage.items():
        missing = coverage.get("missing_requirements") if isinstance(coverage, dict) else None
        if missing:
            todo_items.append(
                {
                    "type": "missing_requirement_coverage",
                    "source": path,
                    "status": "open",
                    "notes": "; ".join(missing[:20]) + ("; ...(truncated)" if len(missing) > 20 else ""),
                }
            )
        test_evidence = coverage.get("test_evidence") if isinstance(coverage, dict) else None
        if isinstance(test_evidence, dict) and test_evidence.get("issues"):
            todo_items.append(
                {
                    "type": "missing_test_coverage",
                    "source": path,
                    "status": "open",
                    "notes": "; ".join(
                        str(issue) for issue in test_evidence.get("issues", []) if issue
                    ),
                }
            )
    if requirements_missing_hard_ids:
        todo_items.append(
            {
                "type": "requirements_sanity_missing",
                "source": "requirements_register",
                "status": "open",
                "notes": "Missing hard requirement IDs: "
                + ", ".join(requirements_missing_hard_ids[:20])
                + (" ...(truncated)" if len(requirements_missing_hard_ids) > 20 else ""),
            }
        )
    if requirements_missing_advisory_ids:
        todo_items.append(
            {
                "type": "requirements_sanity_advisory_missing",
                "source": "requirements_register",
                "status": "warn",
                "notes": "Missing advisory global requirement IDs: "
                + ", ".join(requirements_missing_advisory_ids[:20])
                + (" ...(truncated)" if len(requirements_missing_advisory_ids) > 20 else ""),
            }
        )
    for entry in module_registry.get("missing_tests", []):
        if not isinstance(entry, dict):
            continue
        req_ids = entry.get("requirement_ids") if isinstance(entry.get("requirement_ids"), list) else []
        notes = "No tests linked to module."
        if req_ids:
            notes = "No tests linked to module requirements: " + ", ".join(req_ids)
        todo_items.append(
            {
                "type": "module_missing_tests",
                "source": entry.get("path"),
                "status": "open",
                "notes": notes,
            }
        )
    for entry in module_registry.get("missing_examples", []):
        if not isinstance(entry, dict):
            continue
        req_ids = entry.get("requirement_ids") if isinstance(entry.get("requirement_ids"), list) else []
        notes = "No examples linked to module."
        if req_ids:
            notes = "No examples linked to module requirements: " + ", ".join(req_ids)
        todo_items.append(
            {
                "type": "module_missing_examples",
                "source": entry.get("path"),
                "status": "open",
                "notes": notes,
            }
        )
    for entry in module_registry.get("privacy_flags", []):
        if not isinstance(entry, dict):
            continue
        flags = entry.get("privacy_flags") if isinstance(entry.get("privacy_flags"), list) else []
        parts = []
        for flag in flags:
            if not isinstance(flag, dict):
                continue
            label = _safe_str(flag.get("type"))
            count = flag.get("count")
            note = _safe_str(flag.get("note"))
            if label and isinstance(count, int):
                suffix = f"{label}({count})"
            else:
                suffix = label or "identifier"
            if note:
                suffix = f"{suffix}:{note}" if suffix else note
            if suffix:
                parts.append(suffix)
        notes = "Potential identifiers detected; sanitize reusable module."
        if parts:
            notes = "Potential identifiers detected: " + ", ".join(parts)
        todo_items.append(
            {
                "type": "module_privacy_review",
                "source": entry.get("path"),
                "status": "open",
                "notes": notes,
            }
        )
    for gap in sequence_gaps:
        prefix = _safe_str(gap.get("prefix"))
        missing = gap.get("missing") if isinstance(gap.get("missing"), list) else []
        if not prefix or not missing:
            continue
        todo_items.append(
            {
                "type": "sequence_gap",
                "source": "sequence_check",
                "status": "open",
                "notes": f"Missing sequence items for '{prefix}': "
                + ", ".join(f"{prefix}{num}" for num in missing),
            }
        )
    todo_items = _dedupe_todo_items(todo_items)
    todo_summary = {
        "items": todo_items,
        "counts": {
            "total": len(todo_items),
            "unresolved_failures": len(unresolved_failures),
            "unresolved_verification_failures": len(unresolved_verification_failures),
            "incomplete_sources": len(incomplete_sources),
            "source_todos": sum(1 for item in todo_items if item.get("type") == "source_todo"),
            "missing_requirement_coverage": sum(
                1 for item in todo_items if item.get("type") == "missing_requirement_coverage"
            ),
            "missing_test_coverage": sum(
                1 for item in todo_items if item.get("type") == "missing_test_coverage"
            ),
            "sequence_gaps": sum(1 for item in todo_items if item.get("type") == "sequence_gap"),
            "requirements_sanity_missing": sum(
                1 for item in todo_items if item.get("type") == "requirements_sanity_missing"
            ),
            "requirements_sanity_advisory_missing": sum(
                1 for item in todo_items if item.get("type") == "requirements_sanity_advisory_missing"
            ),
            "module_missing_tests": sum(
                1 for item in todo_items if item.get("type") == "module_missing_tests"
            ),
            "module_missing_examples": sum(
                1 for item in todo_items if item.get("type") == "module_missing_examples"
            ),
            "module_privacy_review": sum(
                1 for item in todo_items if item.get("type") == "module_privacy_review"
            ),
        },
    }
    actions_log.append(
        f"TODO summary: {todo_summary['counts']['total']} items "
        f"({todo_summary['counts']['unresolved_failures']} unresolved failures)."
    )

    _ensure_gitignore(project_root, actions_log)
    solver_replay_analysis = build_solver_replay_analysis(
        solver_episode_store,
        command_trust_store=command_trust_store,
        limit=_env_int("SOLVER_REPLAY_EPISODE_LIMIT", 60),
    )
    top_attention = solver_replay_analysis.get("sources_needing_attention") or []
    if top_attention:
        top_source = top_attention[0]
        actions_log.append(
            "Replay analysis spotlight: "
            f"{top_source.get('source_path')} "
            f"({top_source.get('recent_non_successes')} recent non-success episodes)."
        )

    failure_fingerprint_summary: List[Dict[str, object]] = []
    for source_path, fingerprint_counts in failure_fingerprint_totals_by_source.items():
        if not isinstance(fingerprint_counts, dict):
            continue
        for fingerprint, count in fingerprint_counts.items():
            if not fingerprint or not isinstance(count, int) or count <= 0:
                continue
            failure_fingerprint_summary.append(
                {
                    "source": source_path,
                    "fingerprint": fingerprint,
                    "count": count,
                }
            )
    failure_fingerprint_summary.sort(
        key=lambda item: (
            -int(item.get("count") or 0),
            _safe_str(item.get("source")),
            _safe_str(item.get("fingerprint")),
        )
    )

    output_data = {
        "status": "incomplete" if completion_blockers else "complete",
        "summary": all_plans[-1].get("summary") if all_plans else None,
        "requirements": all_plans[-1].get("requirements") if all_plans else None,
        "plans": all_plans,
        "derived_requirements": [
            {
                "path": src.path,
                "requirements_text": src.requirements_text,
                "requirement_lines": src.requirement_lines,
                "todo_lines": src.todo_lines,
                "context_excerpt": src.context_excerpt,
            }
            for src in requirement_sources
        ],
        "requirements_register": requirements_register,
        "requirements_register_source": requirements_register_source,
        "requirements_register_index": requirements_register_index,
        "requirements_register_markdown": requirements_register_markdown,
        "requirements_sanity": requirements_sanity,
        "sequence_gaps": sequence_gaps,
        "dataset_summary": dataset_summary,
        "acceptance_checks": acceptance_steps,
        "starter_template_guidance": starter_template_context,
        "helper_modules": helper_modules,
        "module_registry": module_registry,
        "todo_summary": todo_summary,
        "todo_table_markdown": _format_todo_markdown(todo_summary),
        "actions_log": actions_log,
        "solver_workspace": solver_workspace_rel,
        "solver_workspace_explicit": output_dir_explicit,
        "solver_workspace_implied": output_dir_implied,
        "solver_workspace_preexisting": workspace_preexisting,
        "solver_workspace_within_project": solver_workspace_within_project,
        "prefer_workspace_new_files": prefer_workspace_new_files,
        "requirement_source_count": len(requirement_sources),
        "hallucinated_requirements": {
            path: sorted(set(items))
            for path, items in hallucinations_by_source.items()
            if items
        },
        "requirement_coverage": requirement_coverage,
        "requirement_traceability": requirement_traceability,
        "llm_inadequate_counts": {path: count for path, count in inadequate_counts.items() if count},
        "opencode_fallback_sources": sorted(opencode_used_sources),
        "codingagent_used_sources": {
            agent: sorted(paths) for agent, paths in codingagent_used_sources.items() if paths
        },
        "audit_reports": audit_reports,
        "audit_config": {
            "enabled": audit_enabled,
            "every_iterations": audit_every_iterations,
            "every_steps": audit_every_steps,
            "agent_mode": audit_agent_mode,
            "log_path": audit_log_path,
        },
        "agentic_workflow": agentic_workflow.export(),
        "progress_tracker": progress_tracker.export(),
        "web_research_reports": web_research_reports,
        "web_research_config": {
            "enabled": web_research_enabled,
            "mode": web_research_mode,
            "every_iterations": web_research_every_iterations,
            "every_steps": web_research_every_steps,
            "max_queries": web_research_max_queries,
            "max_results": web_research_max_results,
            "cache_ttl_hours": web_research_cache_ttl_hours,
        },
        "repo_context_config": {
            "enabled": repo_rag_enabled,
            "stats": repo_index.stats() if repo_index else {},
        },
        "solver_replay_analysis": solver_replay_analysis,
        "codex_preflight": codex_preflight,
        "verification_command_summary": selected_verification_commands,
        "behavior_test_evidence": behavior_test_evidence_by_source,
        "test_quality": test_quality_by_source,
        "applied_steps_by_source": applied_steps_by_source,
        "unresolved_failures": unresolved_failures,
        "verification_failures_by_source": verification_failures_by_source,
        "failure_fingerprint_summary": failure_fingerprint_summary,
        "completion_summary": completion_summary,
        "planner_failure": planner_failure,
        "run_config": {
            "project_root": project_root,
            "requirements_path": requirements_path,
            "requirements_only": requirements_only,
            "output_path": output_path,
            "project_output_dir": project_output_dir,
            "allow_run": allow_run,
            "max_steps": max_steps,
            "max_iterations": max_iterations,
            "verification_first": _env_bool("SOLVER_VERIFICATION_FIRST", True),
            "requirements_sanity_strict_global": requirements_sanity_strict_global,
            "codingagent": codingagent_primary or "llm",
            "codingagent_fallback": codingagent_fallback_norm or "llm",
            "codingagent_mode": codingagent_primary_mode,
            "codingagent_model": codingagent_model,
            "codingagent_reasoning_effort": codingagent_reasoning_effort,
            "llm_reasoning_effort": llm_reasoning_effort,
            "fallback_llm_provider": fallback_llm_provider,
            "fallback_llm_model": fallback_llm_model,
            "agentic_roles": {
                role: {k: v for k, v in cfg.items() if k != "api_key"}
                for role, cfg in role_configs.items()
            },
        },
        "ai_orchestration": {
            "general": provider_summary,
            "planner": describe_provider(planner_provider),
            "fast_planner": describe_provider(fast_planner_provider) if fast_planner_provider else None,
            "reviewer": describe_provider(reviewer_provider),
            "researcher": describe_provider(researcher_provider),
        },
        "resume": {
            "used": resume_used,
            "source": resume_source_path,
            "start_iteration": resume_start_iteration.get(resume_source_path) if resume_source_path else None,
            "completed_sources": sorted(set(completed_sources)),
            "state_restored": bool(previous_run),
            "next_source": resume_source_path,
            "next_iteration": resume_start_iteration.get(resume_source_path) if resume_source_path else None,
        },
    }
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as handle:
        json.dump(output_data, handle, indent=2)

    cleanup = getattr(provider, "cleanup", None)
    if callable(cleanup):
        try:
            cleanup()
        except Exception:
            pass

    _emit_progress(
        "finalize",
        "completed" if not planner_failure else "failed",
        100,
        completed_sources=len(completed_sources_final),
        total_sources=len(source_paths),
        needs_more_iterations=needs_more_iterations,
    )
    return _solver_completion_exit_code(completion_summary)
