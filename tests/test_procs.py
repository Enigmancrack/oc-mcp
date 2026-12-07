#!/usr/bin/env python3
"""Checks for ``ocmcp/procs.py`` — the cross-platform process backend (stdlib only).

    python3 tests/test_procs.py        # last line "OK <checks>", exit 0/1

Covered: backend() values, iter_processes() self entry + argv shape,
descendants(1), kill_tree() on a ``sleep 300`` child, sibling survival after a
tree kill, is_alive() on live/dead pids, and the pid 1 guard. Every child is
tracked in ``_CHILDREN`` and reaped in a ``finally`` block, so a failed
assertion cannot leave a stray ``sleep 300`` behind. Branches for other
operating systems print ``SKIP <branch>: not <platform>`` instead of running.
"""

import os
import signal
import subprocess
import sys
import time
import traceback

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from ocmcp import procs  # noqa: E402

SLEEP = "sleep"
GRACE = 1.0        # shorter than the 3 s default; keeps the whole run < 30 s
DEADLINE = 5.0     # spec: the killed child is gone within 5 s
BACKENDS = ("linux", "darwin", "win32", "unknown")

_CHECKS = 0
_FAILURES = []
_CHILDREN = []


# --------------------------------------------------------------- tiny harness
def ok(name, condition, detail=""):
    """Record one check; a false *condition* becomes a failure line."""
    global _CHECKS
    _CHECKS += 1
    if not condition:
        _FAILURES.append("%s%s" % (name, " (%s)" % detail if detail else ""))
    return bool(condition)


def run(name, fn):
    """Run one test function; a raised exception is a failure, not a crash."""
    before = len(_FAILURES)
    try:
        fn()
    except Exception:
        _FAILURES.append("%s raised:\n%s" % (name, traceback.format_exc()))
    if len(_FAILURES) == before:
        print("PASS %s" % name)
    else:
        print("FAIL %s" % name)


# -------------------------------------------------------------------- helpers
def spawn_sleep(seconds=300):
    """Start ``sleep 300`` and return its Popen once it is in the process table."""
    proc = subprocess.Popen(
        [SLEEP, str(seconds)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _CHILDREN.append(proc)
    deadline = time.time() + DEADLINE
    while time.time() < deadline:
        if procs.is_alive(proc.pid):
            return proc
        if proc.poll() is not None:
            break
        time.sleep(0.02)
    reap(proc)
    raise AssertionError("child %d never appeared in the process table" % proc.pid)


def reap(proc):
    """Kill (if needed) and wait for *proc* so no orphan survives this run."""
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def wait_dead(pid, timeout):
    """True when ``is_alive(pid)`` turns False within *timeout* seconds."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if procs.is_alive(pid) is False:
            return True
        time.sleep(0.02)
    return False


def unused_pid():
    """A pid that cannot be allocated (one past the kernel pid ceiling)."""
    try:
        with open("/proc/sys/kernel/pid_max") as handle:
            return int(handle.read().strip()) + 1
    except (OSError, ValueError):
        return (1 << 22) + 1


def skip_spawn_branch():
    """True (and prints SKIP) when a POSIX ``sleep`` binary is not available."""
    if procs.backend() in ("linux", "darwin"):
        return False
    print("SKIP kill_tree: no POSIX 'sleep' on %s" % sys.platform)
    return True


# ---------------------------------------------------------------------- tests
def test_backend():
    name = procs.backend()
    ok("backend() is one of the four values", name in BACKENDS, repr(name))
    expected = "unknown"
    for prefix, label in (("linux", "linux"), ("darwin", "darwin"), ("win32", "win32")):
        if sys.platform.startswith(prefix):
            expected = label
    ok("backend() matches sys.platform (%s)" % sys.platform, name == expected,
       "got %r, expected %r" % (name, expected))


def test_iter_processes_self():
    table = procs.iter_processes()
    ok("process table is not empty", len(table) > 0, "len=%d" % len(table))
    ok("process table is a list of records", isinstance(table, list))
    ok("process table is sorted by pid",
       [info.pid for info in table] == sorted(info.pid for info in table))
    rows = [info for info in table if info.pid == os.getpid()]
    if not ok("own pid appears exactly once", len(rows) == 1, "found %d" % len(rows)):
        return
    me = rows[0]
    ok("own record is a ProcInfo", isinstance(me, procs.ProcInfo), repr(type(me)))
    ok("own ppid is int >= 0", isinstance(me.ppid, int) and me.ppid >= 0, repr(me.ppid))
    ok("own rss_kb is int >= 0", isinstance(me.rss_kb, int) and me.rss_kb >= 0, repr(me.rss_kb))
    ok("own state is str", isinstance(me.state, str), repr(me.state))
    ok("own argv is a tuple", isinstance(me.argv, tuple), repr(type(me.argv)))
    ok("own argv is non-empty", len(me.argv) > 0, repr(me.argv))
    ok("own argv holds only str", all(isinstance(arg, str) for arg in me.argv), repr(me.argv))


def test_descendants():
    result = procs.descendants(1)
    ok("descendants(1) returns a list", isinstance(result, list), repr(type(result)))
    ok("descendants(1) holds ints", all(isinstance(pid, int) for pid in result), repr(result[:8]))
    ok("descendants(1) has no duplicates", len(set(result)) == len(result))
    ok("descendants(1) never contains 1", 1 not in result)
    own = procs.descendants(os.getpid())
    ok("descendants(self) returns a list", isinstance(own, list), repr(type(own)))
    ok("descendants(self) excludes self", os.getpid() not in own)


def test_kill_tree_single():
    if skip_spawn_branch():
        return
    proc = spawn_sleep()
    try:
        ok("target is alive before kill_tree", procs.is_alive(proc.pid) is True)
        # No grace argument: exercise the documented default (3 s SIGTERM).
        returned = procs.kill_tree(proc.pid)
        ok("kill_tree returns a list", isinstance(returned, list), repr(type(returned)))
        ok("kill_tree reports the target pid",
           any(entry[0] == proc.pid for entry in returned), repr(returned))
        ok("kill_tree entries are (int, str) pairs",
           all(isinstance(entry, tuple) and len(entry) == 2
               and isinstance(entry[0], int) and isinstance(entry[1], str)
               for entry in returned), repr(returned))
        ok("kill_tree reports a known signal name",
           all(entry[1] in ("SIGTERM", "SIGKILL") for entry in returned), repr(returned))
        ok("signal module agrees on the reported name",
           all(getattr(signal, entry[1], None) is not None for entry in returned),
           repr(returned))
        ok("target is gone within %g s" % DEADLINE, wait_dead(proc.pid, DEADLINE))
        ok("is_alive(target) is False after kill_tree", procs.is_alive(proc.pid) is False)
    finally:
        reap(proc)


def test_sibling_survives():
    if skip_spawn_branch():
        return
    first = spawn_sleep()
    second = spawn_sleep()
    try:
        killed = procs.kill_tree(first.pid, grace=GRACE)
        ok("kill_tree returned entries for the target", len(killed) > 0, repr(killed))
        ok("killed sibling is dead", wait_dead(first.pid, DEADLINE))
        ok("untargeted sibling is still alive", procs.is_alive(second.pid) is True)
        ok("untargeted sibling is not in the kill report",
           second.pid not in [entry[0] for entry in killed], repr(killed))
        ok("untargeted sibling was not terminated", second.poll() is None)
    finally:
        reap(first)
        reap(second)


def test_is_alive():
    ok("is_alive(self) is True", procs.is_alive(os.getpid()) is True)
    ok("is_alive(0) is False", procs.is_alive(0) is False)
    ok("is_alive(-1) is False", procs.is_alive(-1) is False)
    if not skip_spawn_branch():
        dead = subprocess.Popen(
            [SLEEP, "0"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _CHILDREN.append(dead)
        try:
            dead.wait(timeout=5)
            ok("is_alive(exited pid %d) is False" % dead.pid,
               procs.is_alive(dead.pid) is False)
        finally:
            reap(dead)
    free = unused_pid()
    ok("is_alive(unallocated pid %d) is False" % free, procs.is_alive(free) is False)


def test_pid1_untouched():
    ok("pid 1 is alive before the guard test", procs.is_alive(1) is True)
    raised = False
    try:
        returned = procs.kill_tree(1, grace=0.1)
    except Exception as exc:              # raising is an acceptable contract
        raised = True
        returned = None
        print("note: kill_tree(1) raised %r" % (exc,))
    ok("kill_tree(1) reports no delivered signal",
       raised or returned == [], repr(returned))
    ok("pid 1 still alive after kill_tree(1)", procs.is_alive(1) is True)
    ok("kill_tree(0) delivers nothing", procs.kill_tree(0, grace=0.1) == [])


def test_unknown_platform():
    """Pure check: no process is touched, only sys.platform is shadowed."""
    saved = procs.sys.platform
    procs.sys.platform = "sunos5"
    try:
        ok("backend() reports 'unknown' off the supported platforms",
           procs.backend() == "unknown", repr(procs.backend()))
        raised = None
        try:
            procs.iter_processes()
        except RuntimeError as exc:
            raised = exc
        ok("iter_processes raises RuntimeError on an unknown platform",
           raised is not None, "nothing raised")
        ok("RuntimeError message is exactly 'unsupported platform'",
           raised is not None and str(raised) == "unsupported platform",
           repr(None if raised is None else str(raised)))
    finally:
        procs.sys.platform = saved
    ok("sys.platform restored after the unknown-platform check",
       procs.sys.platform == saved, repr(procs.sys.platform))


def test_darwin_branch():
    if procs.backend() != "darwin":
        print("SKIP darwin: not %s" % sys.platform)
        return
    table = procs.iter_processes()
    ok("darwin table is non-empty", len(table) > 0)
    me = [info for info in table if info.pid == os.getpid()]
    ok("darwin table contains self", len(me) == 1)
    if me:
        ok("darwin argv is a tuple of str",
           isinstance(me[0].argv, tuple) and all(isinstance(a, str) for a in me[0].argv))
    ok("darwin descendants(1) is a list", isinstance(procs.descendants(1), list))


def test_win32_branch():
    if procs.backend() != "win32":
        print("SKIP win32: not %s" % sys.platform)
        return
    table = procs.iter_processes()
    ok("win32 table is non-empty", len(table) > 0)
    me = [info for info in table if info.pid == os.getpid()]
    ok("win32 table contains self", len(me) == 1)
    if me:
        ok("win32 argv is a non-empty tuple of str",
           isinstance(me[0].argv, tuple) and len(me[0].argv) > 0
           and all(isinstance(a, str) for a in me[0].argv), repr(me[0].argv))
        ok("win32 ppid is 0 (tasklist has no parent column)", me[0].ppid == 0,
           repr(me[0].ppid))
    ok("win32 descendants(1) is a list", isinstance(procs.descendants(1), list))


TESTS = (
    ("backend", test_backend),
    ("iter_processes_self", test_iter_processes_self),
    ("descendants", test_descendants),
    ("kill_tree_single", test_kill_tree_single),
    ("sibling_survives", test_sibling_survives),
    ("is_alive", test_is_alive),
    ("pid1_untouched", test_pid1_untouched),
    ("unknown_platform", test_unknown_platform),
    ("darwin_branch", test_darwin_branch),
    ("win32_branch", test_win32_branch),
)


def main():
    started = time.time()
    try:
        for name, fn in TESTS:
            run(name, fn)
    finally:
        for proc in _CHILDREN:
            reap(proc)
    elapsed = time.time() - started
    if elapsed > 30.0:
        _FAILURES.append("run took %.1f s, budget is 30 s" % elapsed)
    for line in _FAILURES:
        print("FAIL %s" % line)
    if _FAILURES:
        print("%d check(s) failed, %d passed, %.2f s" % (len(_FAILURES), _CHECKS, elapsed))
        return 1
    print("OK %d (%.2f s)" % (_CHECKS, elapsed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
