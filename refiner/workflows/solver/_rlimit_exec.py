"""Apply POSIX resource limits, then exec a command (REFINER-G02).

Usage: ``python -I -S _rlimit_exec.py [--cpu N] [--fsize-mb N] [--nofile N]
[--as-mb N] -- argv...``.  ``0`` leaves a limit unchanged.  The script is run
as a separate, isolated interpreter by
``refiner.workflows.solver.sandbox.wrap_with_limits`` so the limits are set
before any project code starts, without a ``preexec_fn`` in the
multi-threaded job runner.  It imports only the standard library.  Limits can
only be lowered, never raised above the inherited hard limit.
"""

import os
import sys

try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX
    resource = None


def _lower(kind, value):
    """Set soft and hard limit to ``value`` (never above the current hard)."""
    if resource is None or value <= 0:
        return
    _soft, hard = resource.getrlimit(kind)
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    try:
        resource.setrlimit(kind, (value, value))
    except (ValueError, OSError):
        pass


def main(argv):
    if "--" not in argv:
        sys.stderr.write("usage: _rlimit_exec.py [limits] -- command...\n")
        return 2
    split = argv.index("--")
    options, command = argv[:split], argv[split + 1:]
    if not command:
        sys.stderr.write("_rlimit_exec.py: no command\n")
        return 2
    values = {}
    for index in range(0, len(options) - 1, 2):
        try:
            values[options[index]] = int(options[index + 1])
        except ValueError:
            values[options[index]] = 0
    if resource is not None:
        try:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (ValueError, OSError):
            pass
        _lower(resource.RLIMIT_CPU, values.get("--cpu", 0))
        _lower(resource.RLIMIT_FSIZE, values.get("--fsize-mb", 0) * 1024 * 1024)
        _lower(resource.RLIMIT_NOFILE, values.get("--nofile", 0))
        if hasattr(resource, "RLIMIT_AS"):
            _lower(resource.RLIMIT_AS, values.get("--as-mb", 0) * 1024 * 1024)
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        sys.stderr.write(f"{command[0]}: {exc.strerror or exc}\n")
        return 127
    return 0  # pragma: no cover - exec does not return


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
