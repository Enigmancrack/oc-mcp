"""Cross-platform process table and kill-tree for the oc-mcp v5 proxy.

Import safety
-------------
Importing this module touches no platform API: no ``/proc`` scan, no
``fcntl``/``winreg``/``ctypes.windll`` import, no ``subprocess`` call, no
``signal`` handler installation. The backend is resolved inside every
function through :func:`backend`, so ``import ocmcp.procs`` succeeds on every
platform and only fails when the unsupported backend is actually used.

Backends
--------
``linux``
    ``/proc/<pid>/stat`` (pid, ppid, state), ``/proc/<pid>/cmdline`` (argv)
    and ``/proc/<pid>/status`` (``VmRSS``). ``argv`` is exact: the kernel
    keeps the NUL-separated argument vector. Kernel threads expose an empty
    ``cmdline`` and therefore an empty ``argv``.
``darwin``
    ``ps -axo pid=,ppid=,rss=,command=``. Approximation: on macOS the argument
    vector is not exposed by ``ps``, so ``argv`` is the command line split on
    whitespace. A single argument containing spaces (``-c "a b"``) is therefore
    reported as two entries, and ``state`` is unavailable (empty string).
``win32``
    ``tasklist /FO CSV /NH``. Approximation: ``argv`` holds the image name
    only (``python.exe``), never the real command line, and ``state`` is the
    tasklist status column (``Running``/``Not Responding``/``Unknown``).
    ``ppid`` is always 0 (tasklist does not report it), so :func:`descendants`
    returns ``[]`` there and the tree is terminated with
    ``taskkill /PID <pid> /T /F`` instead. Windows has no SIGTERM, so every
    reported signal is ``"SIGKILL"``.
``unknown``
    :func:`iter_processes` raises ``RuntimeError("unsupported platform")``;
    :func:`is_alive` returns ``False`` and :func:`kill_tree` returns ``[]``
    instead of raising, so callers can treat them as no-ops.
"""

import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass

__all__ = [
    "ProcInfo",
    "backend",
    "iter_processes",
    "descendants",
    "kill_tree",
    "is_alive",
]

#: Dead states as reported by /proc/<pid>/stat (zombie / dead).
_DEAD_STATES = ("Z", "X", "x")


@dataclass(frozen=True)
class ProcInfo:
    """One row of the process table.

    ``argv`` is a tuple so that the record stays immutable and hashable; it is
    the full argument vector on Linux and an approximation elsewhere (see the
    backend notes in the module docstring).
    """

    pid: int
    ppid: int
    rss_kb: int
    argv: tuple
    state: str


def backend():
    """Return ``"linux"``, ``"darwin"``, ``"win32"`` or ``"unknown"``."""
    platform = sys.platform
    if platform.startswith("linux"):
        return "linux"
    if platform == "darwin":
        return "darwin"
    if platform == "win32" or platform.startswith("cygwin") or platform.startswith("msys"):
        return "win32"
    return "unknown"


def _warn(message, quiet):
    if not quiet:
        sys.stderr.write("oc-mcp procs: %s\n" % message)
        sys.stderr.flush()


# --------------------------------------------------------------------------
# linux: /proc
# --------------------------------------------------------------------------


def _linux_stat(pid):
    """Return ``(state, ppid)`` from /proc/<pid>/stat, or None when unreadable.

    ``comm`` may contain spaces and parentheses, so the numeric fields are
    taken from after the *last* closing parenthesis.
    """
    try:
        with open("/proc/%d/stat" % pid, "rb") as handle:
            raw = handle.read().decode("utf-8", "replace")
    except OSError:
        return None
    end = raw.rfind(")")
    if end < 0:
        return None
    fields = raw[end + 2:].split()
    if len(fields) < 2:
        return None
    try:
        return fields[0], int(fields[1])
    except ValueError:
        return None


def _linux_rss_kb(pid):
    try:
        with open("/proc/%d/status" % pid, "rb") as handle:
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return 0
    for line in lines:
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[1])
                except ValueError:
                    return 0
    return 0


def _linux_argv(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as handle:
            raw = handle.read()
    except OSError:
        return ()
    if not raw:
        return ()
    return tuple(os.fsdecode(part) for part in raw.split(b"\0") if part)


def _iter_linux():
    try:
        entries = os.listdir("/proc")
    except OSError as exc:
        raise RuntimeError("cannot read /proc: %s" % exc)
    table = []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        stat = _linux_stat(pid)
        if stat is None:  # the process vanished mid-scan
            continue
        state, ppid = stat
        table.append(
            ProcInfo(
                pid=pid,
                ppid=ppid,
                rss_kb=_linux_rss_kb(pid),
                argv=_linux_argv(pid),
                state=state,
            )
        )
    table.sort(key=lambda info: info.pid)
    return table


# --------------------------------------------------------------------------
# darwin: ps
# --------------------------------------------------------------------------


def _run(argv):
    """Run *argv* and return the completed process; stderr is discarded."""
    return subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        universal_newlines=True,
        errors="replace",
        check=False,
    )


def _iter_darwin():
    result = _run(["ps", "-axo", "pid=,ppid=,rss=,command="])
    if result.returncode != 0:
        raise RuntimeError("ps failed with status %d" % result.returncode)
    table = []
    for line in (result.stdout or "").splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            rss_kb = int(parts[2])
        except ValueError:
            continue
        command = parts[3] if len(parts) > 3 else ""
        # Approximation: macOS ps does not expose the argument vector, so the
        # command column is split on whitespace (see module docstring).
        table.append(
            ProcInfo(
                pid=pid,
                ppid=ppid,
                rss_kb=rss_kb,
                argv=tuple(command.split()),
                state="",
            )
        )
    table.sort(key=lambda info: info.pid)
    return table


# --------------------------------------------------------------------------
# win32: tasklist / taskkill
# --------------------------------------------------------------------------


def _split_csv(line):
    """Split one tasklist CSV row, honouring double-quoted fields."""
    fields = []
    current = []
    quoted = False
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if quoted:
            if char == '"':
                if index + 1 < length and line[index + 1] == '"':
                    current.append('"')
                    index += 2
                    continue
                quoted = False
                index += 1
                continue
            current.append(char)
            index += 1
            continue
        if char == '"':
            quoted = True
            index += 1
            continue
        if char == ",":
            fields.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    fields.append("".join(current))
    return fields


def _win_rss_kb(text):
    digits = "".join(char for char in text if char.isdigit())
    if not digits:
        return 0
    try:
        return int(digits)
    except ValueError:
        return 0


def _iter_win32():
    result = _run(["tasklist", "/FO", "CSV", "/NH"])
    if result.returncode != 0:
        raise RuntimeError("tasklist failed with status %d" % result.returncode)
    table = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line or not line.startswith('"'):
            continue
        fields = _split_csv(line)
        if len(fields) < 5:
            continue
        try:
            pid = int(fields[1])
        except ValueError:
            continue
        status = fields[5].strip() if len(fields) > 5 else ""
        # Approximation: tasklist exposes the image name only, no parent and
        # no command line (see module docstring).
        table.append(
            ProcInfo(
                pid=pid,
                ppid=0,
                rss_kb=_win_rss_kb(fields[4]),
                argv=(fields[0],),
                state=status,
            )
        )
    table.sort(key=lambda info: info.pid)
    return table


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------


def iter_processes():
    """Return the whole process table as a list of :class:`ProcInfo`."""
    name = backend()
    if name == "linux":
        return _iter_linux()
    if name == "darwin":
        return _iter_darwin()
    if name == "win32":
        return _iter_win32()
    raise RuntimeError("unsupported platform")


def _children_map(table):
    children = {}
    for info in table:
        children.setdefault(info.ppid, []).append(info.pid)
    return children


def _walk(table, root):
    """Return ``[(pid, depth)]`` for every descendant of *root*, BFS order."""
    children = _children_map(table)
    known = {info.pid for info in table}
    found = []
    seen = {root}
    queue = [(root, 0)]
    while queue:
        current, depth = queue.pop(0)
        for child in sorted(children.get(current, ())):
            if child in seen or child not in known:
                continue
            seen.add(child)
            found.append((child, depth + 1))
            queue.append((child, depth + 1))
    return found


def descendants(pid):
    """Return every transitive child pid of *pid* (excluding *pid* itself)."""
    pid = int(pid)
    return [child for child, _depth in _walk(iter_processes(), pid)]


def is_alive(pid):
    """True when *pid* exists and is not a zombie.

    Membership in the process table is used instead of ``os.kill(pid, 0)``
    because on Windows ``os.kill`` with a non-console signal *terminates* the
    target. On an unsupported platform the answer is ``False``.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        table = iter_processes()
    except (RuntimeError, OSError):
        return False
    for info in table:
        if info.pid == pid:
            return info.state.upper() not in _DEAD_STATES
    return False


def _protected_pids(table):
    """pids that must never be signalled: 0, 1, ourselves and our ancestors."""
    protected = {0, 1, os.getpid()}
    parents = {info.pid: info.ppid for info in table}
    current = os.getpid()
    seen = set()
    while current not in seen:
        seen.add(current)
        parent = parents.get(current, 0)
        if parent <= 0:
            break
        protected.add(parent)
        current = parent
    return protected


def _own_group():
    try:
        return os.getpgid(0)
    except OSError:
        return None


def _signal_pid(pid, sig):
    """Send *sig* to *pid*, or to its process group when it is the leader.

    The group path is skipped for pid 0/1 and when the group is our own (a
    ``killpg`` there would kill this process). Returns True on delivery.
    """
    if pid <= 1:
        return False
    try:
        group = os.getpgid(pid)
    except OSError:
        group = None
    own = _own_group()
    if group is not None and group == pid and group != own:
        try:
            os.killpg(group, sig)
            return True
        except OSError:
            pass
    try:
        os.kill(pid, sig)
        return True
    except OSError:
        return False


def _kill_tree_win32(pid, targets, quiet):
    """Force-kill the tree with taskkill; Windows has no graceful signal."""
    result = _run(["taskkill", "/PID", str(pid), "/T", "/F"])
    if result.returncode != 0:
        _warn("taskkill failed with status %d" % result.returncode, quiet)
        return []
    return [(item, "SIGKILL") for item in targets]


def kill_tree(pid, grace=3.0, quiet=True):
    """Terminate *pid* and its descendants.

    POSIX: SIGTERM the process group (or the pid) deepest-first, wait *grace*
    seconds, SIGKILL the survivors. Windows: ``taskkill /PID <pid> /T /F``.

    Returns ``[(pid, "SIGTERM"|"SIGKILL")]`` for every pid a signal was
    delivered to, target first. pid 0, pid 1, this process and its ancestors
    are never signalled; such a target yields ``[]``.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        _warn("invalid pid", quiet)
        return []
    if pid <= 1:
        _warn("refusing to kill pid %d" % pid, quiet)
        return []

    name = backend()
    if name == "unknown":
        _warn("unsupported platform", quiet)
        return []
    try:
        table = iter_processes()
    except (RuntimeError, OSError) as exc:
        _warn("cannot read the process table: %s" % exc, quiet)
        return []

    protected = _protected_pids(table)
    if pid in protected:
        _warn("refusing to kill protected pid %d" % pid, quiet)
        return []

    targets = [pid] + [child for child, _depth in _walk(table, pid)]
    targets = [item for item in targets if item not in protected]

    if name == "win32":
        return _kill_tree_win32(pid, targets, quiet)

    delivered = {}

    # Deepest first so a parent cannot respawn a child that was just killed.
    for target in reversed(targets):
        if _signal_pid(target, signal.SIGTERM):
            delivered[target] = "SIGTERM"

    if grace and grace > 0:
        time.sleep(float(grace))

    for target in reversed(targets):
        if not is_alive(target):
            continue
        if _signal_pid(target, signal.SIGKILL):
            delivered[target] = "SIGKILL"

    return [(item, delivered[item]) for item in targets if item in delivered]
