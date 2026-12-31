"""Find the files and folders of a project, with links resolved."""

from __future__ import annotations

from functools import lru_cache
import logging
import os
from typing import Iterable, Optional

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1024)
def _log_skipped(root: str, name: str) -> None:
    logger.warning("Skipped %r: it is not part of the project.", name)


def _relative_name(root: str, path: str) -> str:
    if not os.path.isabs(path):
        return path
    name = os.path.relpath(path, root)
    return os.path.basename(path) if name.startswith("..") else name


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
        real_root = os.path.realpath(root)
        if resolved == real_root or resolved.startswith(os.path.join(real_root, "")):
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
