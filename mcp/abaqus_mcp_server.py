# -*- coding: utf-8 -*-
"""
Abaqus/CAE Standard MCP Server (Zero-Dependency Python 3 Stdio JSON-RPC 2.0).

Wraps the local Abaqus/CAE AI Bridge HTTP REST API (127.0.0.1:18765) so any
MCP-compatible AI client (Antigravity, Cursor, Claude Desktop, Claude Code,
Codex CLI, etc.) can automatically discover and invoke live Abaqus tools
without manual prompt handoff.

Zero external packages required (Python 3 standard library only).
Always bypasses HTTP(S)_PROXY / ALL_PROXY for local loopback requests.
"""

import json
import os
import socket
import sys
import urllib.error
import urllib.request

SERVER_NAME = "abaqus-ai-bridge"
SERVER_VERSION = "1.3.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

STATE_DIR = os.path.join(os.path.expanduser("~"), ".abaqus_ai_bridge")
SESSIONS_DIR = os.path.join(STATE_DIR, "sessions")
DEFAULT_SESSION_CANDIDATES = [
    os.path.join(STATE_DIR, "session.json"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "session.json"),
]


def _configure_stdio():
    for stream, kw in (
        (sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
        (sys.stdout, {"encoding": "utf-8", "errors": "replace", "newline": "\n"}),
        (sys.stderr, {"encoding": "utf-8", "errors": "replace"}),
    ):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(**kw)
            except Exception:
                pass


def _find_session_file():
    env_path = os.environ.get("ABAQUS_BRIDGE_SESSION")
    if env_path and os.path.exists(env_path):
        return env_path
    for path in DEFAULT_SESSION_CANDIDATES:
        if os.path.exists(path):
            return path
    raise FileNotFoundError(
        "Abaqus AI Bridge is not running (session.json not found). "
        "Please open Abaqus/CAE and ensure Plug-ins -> AI Bridge -> Start Server is active."
    )


def _iter_fallback_sessions():
    """Yield per-instance session metadata from ~/.abaqus_ai_bridge/sessions/ (newest first)."""
    if os.environ.get("ABAQUS_BRIDGE_SESSION"):
        return
    if not os.path.isdir(SESSIONS_DIR):
        return
    entries = []
    for name in os.listdir(SESSIONS_DIR):
        if name.startswith("session_") and name.endswith(".json"):
            fpath = os.path.join(SESSIONS_DIR, name)
            try:
                entries.append((os.path.getmtime(fpath), fpath))
            except Exception:
                pass
    entries.sort(reverse=True)
    for _, fpath in entries:
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                yield fpath, json.load(f)
        except Exception:
            continue


def _probe_and_heal_session(opener):
    """Find a live fallback Abaqus instance after multi-window close or crash."""
    for _, meta in _iter_fallback_sessions():
        host = meta.get("host", "127.0.0.1")
        port = meta.get("port")
        if not port or "token" not in meta:
            continue
        try:
            req = urllib.request.Request(f"http://{host}:{port}/ping", method="GET")
            with opener.open(req, timeout=0.3) as resp:
                ping = json.loads(resp.read().decode("utf-8"))
            if isinstance(ping, dict) and ping.get("ok") and ping.get("plugin") == "abaqus-ai-bridge":
                primary = DEFAULT_SESSION_CANDIDATES[0]
                tmp = f"{primary}.{os.getpid()}.tmp"
                try:
                    os.makedirs(os.path.dirname(primary), exist_ok=True)
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(meta, f, ensure_ascii=False, indent=2)
                    os.replace(tmp, primary)
                except Exception:
                    if os.path.exists(tmp):
                        try:
                            os.remove(tmp)
                        except Exception:
                            pass
                return meta
        except Exception:
            continue
    return None


def _load_active_session(opener):
    try:
        session_path = _find_session_file()
        with open(session_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        healed = _probe_and_heal_session(opener)
        if healed is not None:
            return healed
        raise


def _send_http(opener, sess, method, path, payload, timeout):
    host = sess.get("host", "127.0.0.1")
    port = sess["port"]
    token = sess["token"]
    url = f"http://{host}:{port}{path}"

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"X-Bridge-Token": token}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _bridge_request(method, path, payload=None, timeout=65.0):
    # Force direct loopback connection; completely immune to system/env proxies.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    sess = _load_active_session(opener)
    host = sess.get("host", "127.0.0.1")
    port = sess["port"]

    try:
        return _send_http(opener, sess, method, path, payload, timeout)
    except (TimeoutError, socket.timeout) as exc:
        raise TimeoutError(
            f"Request {method} {path} to Abaqus AI Bridge (http://{host}:{port}) timed out "
            f"after {timeout:.1f}s. Abaqus may still be running a heavy operation; retry with "
            "a larger timeout or check Abaqus/CAE."
        ) from exc
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Bridge HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise TimeoutError(
                f"Request {method} {path} to Abaqus AI Bridge (http://{host}:{port}) timed out "
                f"after {timeout:.1f}s. Abaqus may still be running a heavy operation; retry with "
                "a larger timeout or check Abaqus/CAE."
            ) from exc
        healed = _probe_and_heal_session(opener)
        if healed is not None and (healed.get("port") != port or healed.get("token") != sess.get("token")):
            try:
                return _send_http(opener, healed, method, path, payload, timeout)
            except (TimeoutError, socket.timeout) as texc:
                raise TimeoutError(
                    f"Request {method} {path} to Abaqus AI Bridge timed out after {timeout:.1f}s."
                ) from texc
            except urllib.error.HTTPError as hexc:
                body = hexc.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Bridge HTTP {hexc.code}: {body}") from hexc
            except urllib.error.URLError:
                pass
        raise ConnectionError(
            f"Cannot reach Abaqus AI Bridge at http://{host}:{port} ({exc.reason}). "
            "Abaqus/CAE may be closed or the bridge stopped; open Abaqus/CAE or click "
            "Plug-ins -> AI Bridge -> Start Server."
        ) from exc


TOOLS = [
    {
        "name": "abaqus_ping",
        "description": "Check whether the live Abaqus/CAE AI Bridge plug-in is running and reachable.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "abaqus_status",
        "description": (
            "Inspect the currently open Abaqus/CAE session: models, parts, materials, "
            "sections, steps, assembly instances, jobs, working directory, and active 3D viewport."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "abaqus_exec",
        "description": (
            "Execute Python code (or evaluate an expression) inside the live Abaqus/CAE kernel "
            "main thread (ABQcaeK). Immediately refreshes the 3D Viewport and Model Tree. "
            "Pre-injected globals: mdb, session, abaqus, abaqusConstants (*), caeModules. "
            "Assign structured return values to variable `_result`."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["code"],
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Python code or expression to execute in the Abaqus/CAE kernel.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["exec", "eval"],
                    "default": "exec",
                    "description": "'exec' for statements/scripts (default) or 'eval' for a single expression.",
                },
                "timeout": {
                    "type": "number",
                    "default": 60,
                    "description": "Execution timeout in seconds (1 to 3600, default 60).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "abaqus_screenshot",
        "description": (
            "Capture the active Abaqus/CAE 3D viewport as a PNG image so the AI can visually "
            "inspect geometry, mesh quality, boundary conditions, or stress/displacement contours."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewport": {
                    "type": "string",
                    "description": "Optional viewport name (defaults to current active viewport).",
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional local file path to also save the PNG on disk.",
                },
                "width": {
                    "type": "integer",
                    "description": "Optional PNG width in pixels (200-4096).",
                },
                "height": {
                    "type": "integer",
                    "description": "Optional PNG height in pixels (200-4096).",
                },
                "fit_view": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, fit the model to the viewport before capturing.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "abaqus_job_monitor",
        "description": (
            "Inspect Abaqus analysis jobs in mdb.jobs and optionally read the tail and "
            "multi-line ***ERROR / ***WARNING / Abaqus Error diagnostics from "
            "<job_name>.log, .sta, .msg, and .dat files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_name": {
                    "type": "string",
                    "description": "Optional job name to read .sta/.msg/.dat progress and error logs.",
                },
                "tail_lines": {
                    "type": "integer",
                    "default": 40,
                    "description": "Number of trailing lines to read per log file (1-200, default 40).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "abaqus_reset",
        "description": "Reset custom user variables in the Abaqus bridge namespace while keeping live mdb and session.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


def _handle_tool_call(name, arguments):
    args = arguments if isinstance(arguments, dict) else {}

    if name == "abaqus_ping":
        res = _bridge_request("GET", "/ping", timeout=5.0)
        return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]}

    if name == "abaqus_status":
        res = _bridge_request("GET", "/status", timeout=25.0)
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            "isError": not bool(res.get("ok", False)),
        }

    if name == "abaqus_exec":
        code = args.get("code", "")
        if not isinstance(code, str) or not code.strip():
            return {"content": [{"type": "text", "text": "Error: 'code' must be a non-empty string."}], "isError": True}
        raw_mode = args.get("mode")
        mode = "exec" if raw_mode is None else raw_mode
        raw_timeout = args.get("timeout")
        timeout = 60.0 if raw_timeout is None else float(raw_timeout)
        timeout = max(1.0, min(timeout, 3600.0))
        res = _bridge_request(
            "POST",
            "/exec",
            payload={"code": code, "mode": mode, "timeout": timeout},
            timeout=timeout + 5.0,
        )
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            "isError": not bool(res.get("ok", False)),
        }

    if name == "abaqus_screenshot":
        payload = {
            "viewport": args.get("viewport"),
            "output_path": args.get("output_path"),
            "width": args.get("width"),
            "height": args.get("height"),
            "fit_view": bool(args.get("fit_view") or False),
            "timeout": 30.0,
        }
        res = _bridge_request("POST", "/screenshot", payload=payload, timeout=35.0)
        if not res.get("ok"):
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                "isError": True,
            }
        b64 = res.pop("image_base64", None)
        content = [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]
        if b64:
            content.append({
                "type": "image",
                "data": b64,
                "mimeType": res.get("mime_type", "image/png"),
            })
        return {"content": content}

    if name == "abaqus_job_monitor":
        raw_tail = args.get("tail_lines")
        tail_lines = 40 if raw_tail is None else int(raw_tail)
        payload = {
            "job_name": args.get("job_name"),
            "tail_lines": max(1, min(tail_lines, 200)),
        }
        res = _bridge_request("POST", "/job_status", payload=payload, timeout=25.0)
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            "isError": not bool(res.get("ok", False)),
        }

    if name == "abaqus_reset":
        res = _bridge_request("POST", "/reset", payload={}, timeout=15.0)
        return {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            "isError": not bool(res.get("ok", False)),
        }

    return {
        "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
        "isError": True,
    }


def _write_jsonrpc(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _handle_message(msg):
    if not isinstance(msg, dict):
        return

    req_id = msg.get("id")
    is_notification = "id" not in msg
    method = msg.get("method", "")
    params = msg.get("params") or {}

    # Notifications must never receive a response.
    if is_notification:
        return

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        _write_jsonrpc({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        })
        return

    if method == "ping":
        _write_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        _write_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        return

    if method == "resources/list":
        _write_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
        return

    if method == "prompts/list":
        _write_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
        return

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments", {})
        try:
            result = _handle_tool_call(tool_name, tool_args)
        except Exception as exc:
            result = {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            }
        _write_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": result})
        return

    _write_jsonrpc({
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    })


def main():
    _configure_stdio()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as exc:
            _write_jsonrpc({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            })
            continue
        try:
            _handle_message(msg)
        except Exception as exc:
            if isinstance(msg, dict) and "id" in msg:
                _write_jsonrpc({
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                })


if __name__ == "__main__":
    main()
