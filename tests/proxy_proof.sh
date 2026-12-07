#!/usr/bin/env bash
# End-to-end proof for `oc-mcp proxy` (wave 1).
#
# Starts the real proxy as a child process over real stdio pipes, drives it with
# an inline newline-JSON client, and asserts the whole activate/deactivate
# lifecycle against tests/fake_server.py. One `PASS <step>` line per step,
# `FAIL <step>: <detail>` + non-zero exit on the first failure.
#
# Usage: bash tests/proxy_proof.sh
set -u

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PY=$(command -v python3 || true)
if [[ -z $PY ]]; then
    echo "FAIL setup: python3 not found in PATH"
    exit 1
fi

TMP=$(mktemp -d "${TMPDIR:-/tmp}/oc-mcp-proof.XXXXXX") || {
    echo "FAIL setup: mktemp failed"
    exit 1
}
export OC_MCP_STATE="$TMP/state"
mkdir -p "$OC_MCP_STATE"
SERVERS="$TMP/servers.json"
PIDFILE="$TMP/proxy.pid"
CHILDPIDFILE="$TMP/child.pid"

cleanup() {
    if [[ -f $PIDFILE ]]; then
        local pid
        pid=$(cat "$PIDFILE" 2>/dev/null || true)
        if [[ -n ${pid:-} ]] && kill -0 "$pid" 2>/dev/null; then
            kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
            sleep 0.2
            kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
        fi
    fi
    rm -rf "$TMP"
}
trap cleanup EXIT INT TERM HUP

"$PY" - "$SERVERS" "$PY" "$REPO" <<'PY' || exit 1
import json
import sys

path, python, repo = sys.argv[1:4]
spec = {
    "fake": {
        "command": [
            python,
            repo + "/tests/fake_server.py",
            "--name", "fake",
            "--tools", "echo,boom,slow",
        ],
        "env": {},
    }
}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(spec, handle, indent=2)
    handle.write("\n")
PY

"$PY" - "$SERVERS" "$REPO" "$OC_MCP_STATE" "$PIDFILE" "$CHILDPIDFILE" <<'PY'
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

servers, repo, state, pidfile, childpidfile = sys.argv[1:6]

META = [
    "mcp_list",
    "mcp_search",
    "mcp_activate",
    "mcp_deactivate",
    "mcp_status",
    "mcp_call",
]
RECV_TIMEOUT = 20.0


class Fail(Exception):
    def __init__(self, step, detail):
        super().__init__(detail)
        self.step = step
        self.detail = detail


class Proxy:
    """The real proxy process, spoken to over newline-delimited JSON."""

    def __init__(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = repo
        env["OC_MCP_STATE"] = state
        env["PYTHONUNBUFFERED"] = "1"
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "ocmcp.proxy",
                "--servers", servers,
                "--call-timeout", "10",
            ],
            cwd=repo,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        with open(pidfile, "w", encoding="utf-8") as handle:
            handle.write(str(self.proc.pid))
        self.queue = queue.Queue()
        self.next_id = 0
        self.notifications = []
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for raw in self.proc.stdout:
                text = raw.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if isinstance(msg, dict) and "method" in msg and "id" not in msg:
                    self.notifications.append(msg)
                    continue
                self.queue.put(msg)
        except Exception:
            pass
        finally:
            self.queue.put(None)

    def send(self, msg):
        blob = json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n"
        self.proc.stdin.write(blob)
        self.proc.stdin.flush()

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)

    def request(self, method, params=None, timeout=RECV_TIMEOUT):
        self.next_id += 1
        msg_id = self.next_id
        msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError("%s: no response in %.0fs" % (method, timeout))
            try:
                item = self.queue.get(timeout=remaining)
            except queue.Empty:
                continue
            if item is None:
                raise EOFError("%s: proxy closed stdout" % method)
            if isinstance(item, dict) and item.get("id") == msg_id:
                return item


def result_of(step, response, method):
    if not isinstance(response, dict):
        raise Fail(step, "%s: response is not an object" % method)
    if "error" in response:
        raise Fail(step, "%s: JSON-RPC error %s" % (method, response["error"]))
    result = response.get("result")
    if not isinstance(result, dict):
        raise Fail(step, "%s: result is not an object: %r" % (method, result))
    return result


def text_of(result):
    parts = []
    for block in result.get("content") or []:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "".join(parts)


def tool_names(proxy, step):
    result = result_of(step, proxy.request("tools/list"), "tools/list")
    tools = result.get("tools")
    if not isinstance(tools, list):
        raise Fail(step, "tools/list: tools is not a list")
    names = []
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise Fail(step, "tools/list: malformed tool entry %r" % (tool,))
        names.append(tool["name"])
    return names


def call(proxy, step, tool, arguments=None):
    response = proxy.request(
        "tools/call", {"name": tool, "arguments": arguments or {}}
    )
    result = result_of(step, response, "tools/call %s" % tool)
    if result.get("isError"):
        raise Fail(step, "%s returned isError: %s" % (tool, text_of(result)))
    return result, text_of(result)


def pass_step(name, detail=""):
    if detail:
        print("PASS %s (%s)" % (name, detail))
    else:
        print("PASS %s" % name)
    sys.stdout.flush()


def main():
    proxy = Proxy()
    try:
        # 1 -- initialize
        step = "initialize"
        init = result_of(
            step,
            proxy.request(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "proxy-proof", "version": "0"},
                },
            ),
            "initialize",
        )
        if init.get("protocolVersion") != "2025-06-18":
            raise Fail(step, "protocolVersion=%r" % (init.get("protocolVersion"),))
        info = init.get("serverInfo") or {}
        if info.get("name") != "oc-mcp":
            raise Fail(step, "serverInfo.name=%r" % (info.get("name"),))
        instructions = init.get("instructions")
        if not isinstance(instructions, str) or not instructions.strip():
            raise Fail(step, "instructions missing")
        caps = init.get("capabilities") or {}
        if not (caps.get("tools") or {}).get("listChanged"):
            raise Fail(step, "capabilities.tools.listChanged is not true")
        proxy.notify("notifications/initialized")
        pass_step(step)

        # 2 -- baseline tools/list: exactly the 6 meta-tools, no child tools
        step = "tools_list_baseline"
        names = tool_names(proxy, step)
        if len(names) != 6:
            raise Fail(step, "expected 6 tools, got %d: %s" % (len(names), names))
        if set(names) != set(META):
            raise Fail(step, "tool names are not the 6 meta-tools: %s" % (names,))
        bad = [name for name in names if not name.startswith("mcp_")]
        if bad:
            raise Fail(step, "non meta tool names: %s" % (bad,))
        namespaced = [name for name in names if "__" in name]
        if namespaced:
            raise Fail(step, "child tools visible before activation: %s" % (namespaced,))
        pass_step(step, "6 meta-tools")

        # 3 -- mcp_list shows the configured but inactive fake server
        step = "mcp_list"
        _, text = call(proxy, step, "mcp_list")
        if "fake" not in text:
            raise Fail(step, "fake not listed: %r" % text)
        if "inactive" not in text:
            raise Fail(step, "fake not reported as inactive: %r" % text)
        pass_step(step)

        # 4 -- mcp_activate fake: child spawned, tools namespaced
        step = "mcp_activate"
        _, text = call(proxy, step, "mcp_activate", {"server": "fake"})
        if "activated: fake" not in text:
            raise Fail(step, "unexpected text: %r" % text)
        if "pid=" not in text or "tools=3" not in text:
            raise Fail(step, "missing pid/tool count: %r" % text)
        if "fake__echo" not in text:
            raise Fail(step, "activation does not advertise fake__echo: %r" % text)
        match = re.search(r"pid=(\d+)", text)
        if match is None:
            raise Fail(step, "no child pid in activation text: %r" % text)
        with open(childpidfile, "w", encoding="utf-8") as handle:
            handle.write(match.group(1))
        pass_step(step, "tools=3 pid=%s" % match.group(1))

        # 5 -- activated tools are listed, namespaced
        step = "tools_list_activated"
        names = tool_names(proxy, step)
        if "fake__echo" not in names:
            raise Fail(step, "fake__echo missing from tools/list: %s" % (names,))
        if "fake__boom" not in names:
            raise Fail(step, "fake__boom missing from tools/list: %s" % (names,))
        if len(names) != 9:
            raise Fail(step, "expected 9 tools, got %d: %s" % (len(names), names))
        pass_step(step, "9 tools")

        # 6 -- routing of a namespaced call through the child
        step = "tools_call_echo"
        payload = "hello from proxy proof"
        _, text = call(proxy, step, "fake__echo", {"text": payload})
        if text != payload:
            raise Fail(step, "echo returned %r, expected %r" % (text, payload))
        pass_step(step)

        # 7 -- mcp_deactivate fake: child stopped, tools hidden
        step = "mcp_deactivate"
        _, text = call(proxy, step, "mcp_deactivate", {"server": "fake"})
        if "deactivated fake" not in text:
            raise Fail(step, "unexpected text: %r" % text)
        pass_step(step)

        # 8 -- tools/list is back to the 6 meta-tools only
        step = "tools_list_restored"
        names = tool_names(proxy, step)
        if len(names) != 6 or set(names) != set(META):
            raise Fail(step, "expected the 6 meta-tools, got %s" % (names,))
        leftovers = [name for name in names if "__" in name]
        if leftovers:
            raise Fail(step, "child tools still listed: %s" % (leftovers,))
        pass_step(step, "6 meta-tools")

        # 9 -- EOF: the proxy must exit 0 and reap every child
        step = "eof_cleanup"
        proxy.proc.stdin.close()
        try:
            rc = proxy.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            raise Fail(step, "proxy did not exit on stdin EOF")
        if rc != 0:
            raise Fail(step, "proxy exit code %d" % rc)
        print("EOF_OK %d" % rc)
        sys.stdout.flush()
        return 0
    finally:
        try:
            if proxy.proc.poll() is None:
                proxy.proc.stdin.close()
        except Exception:
            pass
        try:
            if proxy.proc.poll() is None:
                proxy.proc.wait(timeout=3)
        except Exception:
            try:
                proxy.proc.kill()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Fail as failure:
        print("FAIL %s: %s" % (failure.step, failure.detail))
        sys.exit(1)
    except (TimeoutError, EOFError) as exc:
        print("FAIL transport: %s" % exc)
        sys.exit(1)
PY
status=$?
if [[ $status -ne 0 ]]; then
    exit "$status"
fi

# 9 (cont.) -- no child survived: precise argv scan (/proc) plus the pid we saw
# at activation. A plain `pgrep -f fake_server.py` would also match unrelated
# parents whose command line merely mentions that path, so match argv entries.
if ! "$PY" - "$CHILDPIDFILE" <<'PY'
import os
import sys

childpidfile = sys.argv[1]
problems = []

for pid in sorted(os.listdir("/proc"), key=lambda item: int(item) if item.isdigit() else 0):
    if not pid.isdigit():
        continue
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as handle:
            argv = [part for part in handle.read().split(b"\0") if part]
    except OSError:
        continue
    for arg in argv:
        if os.path.basename(arg.decode("utf-8", "replace")) == "fake_server.py":
            problems.append("leftover child pid %s: %s" % (
                pid, " ".join(part.decode("utf-8", "replace") for part in argv)))
            break

try:
    with open(childpidfile, "r", encoding="utf-8") as handle:
        child_pid = int(handle.read().strip())
except (OSError, ValueError):
    child_pid = None
if child_pid is not None:
    try:
        os.kill(child_pid, 0)
        problems.append("child pid %d is still alive after EOF" % child_pid)
    except ProcessLookupError:
        pass
    except PermissionError:
        problems.append("child pid %d still exists (permission denied)" % child_pid)

for problem in problems:
    print(problem)
sys.exit(1 if problems else 0)
PY
then
    echo "FAIL eof_cleanup: child process survived the proxy"
    exit 1
fi
echo "PASS eof_cleanup (exit 0, no fake_server.py process)"
echo "PROOF OK: 9 steps"
exit 0
