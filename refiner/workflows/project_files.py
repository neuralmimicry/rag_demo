"""Find the files and folders of a project, with links resolved."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import logging
import os
import re
from typing import Iterable, Optional, Tuple

from refiner.runtime.env import in_refiner_job

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1024)
def _log_skipped(root: str, name: str) -> None:
    logger.warning("Skipped %r: it is not part of the project.", name)


def _relative_name(root: str, path: str) -> str:
    if not os.path.isabs(path):
        return path
    name = os.path.relpath(path, root)
    return os.path.basename(path) if name.startswith("..") else name


def is_within(folder: str, path: str) -> bool:
    """Return whether ``path`` is ``folder`` or lies below it. Both are resolved paths."""

    return path == folder or path.startswith(os.path.join(folder, ""))


def resolve_project_file(
    project_root: str,
    path: str,
    *,
    extra_roots: Iterable[str] = (),
    log: bool = True,
) -> Optional[str]:
    """Return the resolved path of a file or folder of the project, or None.

    ``path`` is absolute or relative to ``project_root``. Every link in it is
    resolved, also a link to a folder. Open the returned path, not the given
    one. A path that leads out of the project and of ``extra_roots`` is logged
    once by its relative name, and the caller goes on without it.
    """

    try:
        resolved = os.path.realpath(os.path.join(project_root, path))
    except (OSError, ValueError):
        return None
    for root in (project_root, *extra_roots):
        if is_within(os.path.realpath(root), resolved):
            return resolved
    if log:
        _log_skipped(project_root, _relative_name(project_root, path))
    return None


def resolve_project_dir(project_root: str, path: str, *, extra_roots: Iterable[str] = ()) -> Optional[str]:
    """Return the resolved path of a folder that is written to, or None.

    The same check as :func:`resolve_project_file`. A folder of the project is
    returned as a path below ``project_root`` with no links after it, so the
    folder that was checked is also the folder that is written to. The folder
    does not have to exist yet.
    """

    resolved = resolve_project_file(project_root, path, extra_roots=extra_roots)
    if resolved is None:
        return None
    below_root = os.path.relpath(resolved, os.path.realpath(project_root))
    if below_root == os.pardir or below_root.startswith(os.path.join(os.pardir, "")):
        return resolved
    return os.path.normpath(os.path.join(project_root, below_root))


def usable_project_path(root: str, name: str, *, extra_roots: Iterable[str] = ()) -> str:
    """Return the path of an own file or folder below ``root``, links resolved.

    If ``name`` is a link that leads out, the next name is used: ``name_2``,
    ``name_3`` and so on.
    """

    stem, suffix = os.path.splitext(name)
    candidate, number = name, 1
    while True:
        path = resolve_project_dir(root, candidate, extra_roots=extra_roots)
        if path:
            return path
        number += 1
        candidate = f"{stem}_{number}{suffix}"


def is_single_name(name: str) -> bool:
    """Return whether ``name`` can only name an entry of one folder."""

    return bool(name.strip()) and name not in (os.curdir, os.pardir) and not re.search(r"[/\\\0]", name)


def path_without_links(root: str, *names: str) -> Optional[str]:
    """Return the real path of ``root/name/...``, or None if a link is on the way.

    Every name has to be a single folder name, so the result always lies below
    ``root`` and is never ``root`` itself. ``root`` may be a link.
    """

    if not names or not all(is_single_name(name) for name in names):
        return None
    path = os.path.join(os.path.realpath(root), *names)
    return path if os.path.realpath(path) == path else None


@dataclass(frozen=True)
class ConfigPaths:
    """Resolve the files and folders that a delivery config names.

    They have to lie in the project, with links resolved. Only a config that
    was given from outside the project may also name absolute paths elsewhere,
    and not in a job of the web service.
    """

    project_root: str
    allow_absolute: bool = False

    @classmethod
    def for_config(cls, project_root: str, config_path: str) -> "ConfigPaths":
        """Decide by where the config file is: neither it nor its target may be in the project."""

        path = os.path.abspath(config_path)
        in_project = any(
            resolve_project_file(project_root, place, log=False) for place in (path, os.path.dirname(path))
        )
        return cls(project_root, allow_absolute=not in_project and not in_refiner_job())

    def resolve(self, value: object, *, base: Optional[str] = None) -> Optional[str]:
        """Return the resolved path, or None if there is none or it is not allowed.

        A relative path starts at ``base``, by default the project.
        """

        path = str(value or "").strip()
        if not path:
            return None
        if self.allow_absolute and os.path.isabs(path):
            return path
        return resolve_project_dir(base or self.project_root, path, extra_roots=(self.project_root,))

    def own(self, base: str, name: str) -> str:
        """Return the path of an own file or folder below ``base``."""

        return usable_project_path(base, name, extra_roots=(self.project_root,))

    def approval(self, approval_file: object, base: str, name: str) -> Tuple[bool, str]:
        """Return whether an approval file exists, and the path that is looked at.

        A configured file that is not allowed is not looked at; the approval
        is then expected at its default place, ``name`` in ``base``. Without
        an allowed path there is no approval.
        """

        path = self.resolve(approval_file) or self.resolve(name, base=base)
        return bool(path and os.path.isfile(path)), path or ""
