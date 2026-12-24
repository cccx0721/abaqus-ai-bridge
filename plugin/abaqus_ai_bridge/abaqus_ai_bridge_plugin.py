# -*- coding: utf-8 -*-
"""
Abaqus/CAE Standard AI Bridge GUI Plug-in.

Installed in:
    %USERPROFILE%/abaqus_plugins/abaqus_ai_bridge/abaqus_ai_bridge_plugin.py

Features:
    - Model-agnostic local REST API (http://127.0.0.1:18765) usable by any AI
      assistant (Antigravity, ChatGPT, Claude, Codex, Cursor, custom Python).
    - Non-blocking GUI between commands: background HTTP thread + FOX main-thread
      timer dispatching discrete commands via sendCommand(..., writeToReplay=False)
      so the 3D Viewport and Model Tree update immediately and abaqus.rpy stays clean.
    - Rolling .cae checkpoints & one-click rollback (/checkpoint, /checkpoints, /rollback).
    - Multi-instance safe: per-instance session tracking in ~/.abaqus_ai_bridge/sessions/
      with automatic session.json failover when closing one of multiple Abaqus windows.
    - Self-describing OpenAPI 3.0 spec at GET /openapi.json.
"""

import atexit
import inspect
import json
import os
import queue
import secrets
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from abaqusConstants import ALL
from abaqusGui import *

PLUGIN_NAME = "Abaqus AI Bridge"
PLUGIN_VERSION = "1.4.0"
HOST = "127.0.0.1"
PORT_RANGE = range(18765, 18776)
POLL_INTERVAL_MS = 50
AUTOSTART_DELAY_MS = 1500
MAX_BODY_BYTES = 10 * 1024 * 1024  # 10 MB request body cap
MAX_LOG_BYTES = 1 * 1024 * 1024    # 1 MB log rotation threshold
STALE_IPC_AGE_SEC = 3600           # Clean foreign-PID crashed IPC leftovers older than 1h

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(os.path.expanduser("~"), ".abaqus_ai_bridge")
SESSIONS_DIR = os.path.join(STATE_DIR, "sessions")
IPC_DIR = os.path.join(STATE_DIR, "ipc")
SESSION_FILE = os.path.join(STATE_DIR, "session.json")
CLIENT_SCRIPT = os.path.join(STATE_DIR, "abaqus_ai_client.py")
LOG_FILE = os.path.join(STATE_DIR, "plugin.log")

# Optional extra session mirror path via environment variable
MIRROR_SESSION_FILE = os.environ.get("ABAQUS_BRIDGE_MIRROR_SESSION", "").strip()


def _log_file(text):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) >= MAX_LOG_BYTES:
            try:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            except Exception:
                pass
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:
        pass


def _write_msg(text):
    line = "[AbaqusAIBridge] " + str(text)
    _log_file(line)
    try:
        mw = getAFXApp().getAFXMainWindow()
        if mw is not None:
            mw.writeToMessageArea(line)
            return
    except Exception:
        pass
    try:
        print(line)
    except Exception:
        pass


def _write_atomic_json(path, payload):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = "%s.%d.%s.tmp" % (path, os.getpid(), uuid.uuid4().hex[:8])
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def _probe_bridge_alive(host, port, expected_pid=None, timeout=0.25):
    """Verify whether another local Abaqus AI Bridge instance is still alive on host:port."""
    url = "http://%s:%s/ping" % (host, port)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not (isinstance(data, dict) and data.get("ok") and data.get("plugin") == "abaqus-ai-bridge"):
            return False
        if expected_pid is not None and data.get("gui_pid") != expected_pid:
            return False
        return True
    except Exception:
        return False


def _call_send_command(cmd):
    """
    Dispatch a kernel Python command without polluting abaqus.rpy (writeToReplay=False),
    while staying compatible with single-argument test mocks.
    """
    supports_replay_kw = True
    try:
        sig = inspect.signature(sendCommand)
        params = sig.parameters
        supports_replay_kw = (
            "writeToReplay" in params
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        )
    except (TypeError, ValueError):
        supports_replay_kw = True

    if supports_replay_kw:
        sendCommand(cmd, writeToReplay=False)
    else:
        sendCommand(cmd)


def _build_openapi_spec(port):
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "Abaqus/CAE Local AI Bridge API",
            "version": PLUGIN_VERSION,
            "description": (
                "Model-agnostic local HTTP bridge for controlling a live Abaqus/CAE GUI session. "
                "Protected endpoints require the X-Bridge-Token header found in ~/.abaqus_ai_bridge/session.json."
            ),
        },
        "servers": [{"url": "http://%s:%d" % (HOST, port)}],
        "components": {
            "securitySchemes": {
                "BridgeToken": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-Bridge-Token",
                }
            }
        },
        "paths": {
            "/ping": {
                "get": {
                    "summary": "Health check (no auth required)",
                    "responses": {"200": {"description": "Bridge is reachable"}},
                }
            },
            "/openapi.json": {
                "get": {
                    "summary": "OpenAPI 3.0 specification",
                    "responses": {"200": {"description": "OpenAPI JSON"}},
                }
            },
            "/status": {
                "get": {
                    "summary": "Inspect live Abaqus/CAE models, parts, steps, jobs, and active viewport",
                    "security": [{"BridgeToken": []}],
                    "responses": {"200": {"description": "Live Abaqus status JSON"}},
                }
            },
            "/jobs": {
                "get": {
                    "summary": "Quick list of all mdb.jobs and their statuses",
                    "security": [{"BridgeToken": []}],
                    "responses": {"200": {"description": "Jobs summary JSON"}},
                }
            },
            "/checkpoints": {
                "get": {
                    "summary": "List rolling .cae snapshots available for instant rollback",
                    "security": [{"BridgeToken": []}],
                    "responses": {"200": {"description": "Checkpoint list JSON"}},
                }
            },
            "/exec": {
                "post": {
                    "summary": "Execute Python code in the live Abaqus/CAE kernel main thread",
                    "security": [{"BridgeToken": []}],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["code"],
                                    "properties": {
                                        "code": {"type": "string", "description": "Python code to run in Abaqus kernel"},
                                        "mode": {"type": "string", "enum": ["exec", "eval"], "default": "exec"},
                                        "timeout": {"type": "number", "default": 60},
                                        "checkpoint_before": {
                                            "type": "boolean",
                                            "default": False,
                                            "description": "Save a rolling .cae snapshot automatically right before executing code",
                                        },
                                        "checkpoint_label": {
                                            "type": "string",
                                            "description": "Optional label when checkpoint_before is true",
                                        },
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Execution result with stdout, stderr, result, error"}},
                }
            },
            "/checkpoint": {
                "post": {
                    "summary": "Create, list, or delete rolling .cae model snapshots",
                    "security": [{"BridgeToken": []}],
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "action": {"type": "string", "enum": ["create", "list", "delete"], "default": "create"},
                                        "label": {"type": "string", "description": "Optional description of the snapshot"},
                                        "checkpoint_id": {"type": "string", "description": "Checkpoint ID (or 'all') when action='delete'"},
                                        "max_keep": {"type": "integer", "default": 5},
                                        "force": {"type": "boolean", "default": False},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Checkpoint metadata JSON"}},
                }
            },
            "/rollback": {
                "post": {
                    "summary": "Roll back the live Abaqus session to the latest (or specified) .cae checkpoint",
                    "security": [{"BridgeToken": []}],
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "checkpoint_id": {"type": "string", "description": "Optional checkpoint ID (defaults to latest)"},
                                        "restore_original_path": {"type": "boolean", "default": True},
                                        "force": {"type": "boolean", "default": False},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Restored checkpoint and live status JSON"}},
                }
            },
            "/reset": {
                "post": {
                    "summary": "Reset custom variables in the kernel execution namespace",
                    "security": [{"BridgeToken": []}],
                    "responses": {"200": {"description": "Namespace reset"}},
                }
            },
            "/screenshot": {
                "post": {
                    "summary": "Capture the active Abaqus/CAE 3D viewport as PNG (base64 + optional file save)",
                    "security": [{"BridgeToken": []}],
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "viewport": {"type": "string", "description": "Viewport name (defaults to current viewport)"},
                                        "output_path": {"type": "string", "description": "Optional local PNG output path"},
                                        "width": {"type": "integer", "description": "Optional PNG width (200-4096)"},
                                        "height": {"type": "integer", "description": "Optional PNG height (200-4096)"},
                                        "fit_view": {"type": "boolean", "default": False},
                                        "timeout": {"type": "number", "default": 30},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Base64 PNG image and metadata"}},
                }
            },
            "/job_status": {
                "post": {
                    "summary": "Inspect Abaqus jobs, statuses, .log/.sta progress, and .log/.msg/.dat diagnostics",
                    "security": [{"BridgeToken": []}],
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "job_name": {"type": "string", "description": "Optional job name to inspect .log/.sta/.msg/.dat files"},
                                        "work_dir": {"type": "string", "description": "Optional directory containing solver log files"},
                                        "tail_lines": {"type": "integer", "default": 40},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "Job status and log diagnostics JSON"}},
                }
            },
            "/stop": {
                "post": {
                    "summary": "Stop the local bridge HTTP server",
                    "security": [{"BridgeToken": []}],
                    "responses": {"200": {"description": "Bridge stopping"}},
                }
            },
        },
    }


class _RequestError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class _BridgeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = (os.name != "nt")
    daemon_threads = True

    def __init__(self, server_address, controller):
        super().__init__(server_address, _BridgeHTTPHandler)
        self.controller = controller


class _BridgeHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False, default=repr).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _normalized_path(self):
        raw = urllib.parse.urlsplit(self.path).path or "/"
        if len(raw) > 1 and raw.endswith("/"):
            raw = raw.rstrip("/")
        return raw

    def _check_host(self):
        """Reject missing or non-loopback Host headers to prevent browser DNS rebinding."""
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        port = self.server.controller.port
        allowed = {
            "127.0.0.1",
            "localhost",
            "[::1]",
            "127.0.0.1:%s" % port,
            "localhost:%s" % port,
            "[::1]:%s" % port,
        }
        if host_hdr not in allowed:
            self._send_json(403, {"ok": False, "error": "Forbidden Host header: %r" % (host_hdr,)})
            return False
        return True

    def _check_auth(self):
        token = self.headers.get("X-Bridge-Token", "")
        if not secrets.compare_digest(token, self.server.controller.token):
            self._send_json(403, {"ok": False, "error": "Invalid or missing X-Bridge-Token"})
            return False
        return True

    def _read_chunked(self):
        chunks = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                raise _RequestError(400, "Unexpected EOF in chunked request body")
            semi = line.find(b";")
            hex_part = line[:semi] if semi != -1 else line
            try:
                chunk_len = int(hex_part.strip(), 16)
            except ValueError:
                raise _RequestError(400, "Invalid chunk size in chunked request body")
            if chunk_len < 0:
                raise _RequestError(400, "Negative chunk size")
            if chunk_len == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            total += chunk_len
            if total > MAX_BODY_BYTES:
                raise _RequestError(413, "Request body exceeds maximum allowed size (%d bytes)" % MAX_BODY_BYTES)
            data = self.rfile.read(chunk_len)
            if len(data) < chunk_len:
                raise _RequestError(400, "Truncated chunk in request body")
            chunks.append(data)
            crlf = self.rfile.readline(16)
            if crlf not in (b"\r\n", b"\n"):
                raise _RequestError(400, "Missing CRLF after chunk")
        return b"".join(chunks)

    def _read_json(self):
        te = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        if te:
            if te != "chunked":
                raise _RequestError(400, "Unsupported Transfer-Encoding: %s" % te)
            raw = self._read_chunked() or b"{}"
        else:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len or "0")
            except (TypeError, ValueError):
                raise _RequestError(400, "Invalid Content-Length header")
            if length < 0:
                raise _RequestError(400, "Negative Content-Length header")
            if length > MAX_BODY_BYTES:
                raise _RequestError(413, "Request body exceeds maximum allowed size (%d bytes)" % MAX_BODY_BYTES)
            raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise _RequestError(400, "Invalid JSON body: %s" % exc)
        if not isinstance(parsed, dict):
            raise _RequestError(400, "JSON body must be an object")
        return parsed

    def do_GET(self):
        if not self._check_host():
            return
        ctrl = self.server.controller
        path = self._normalized_path()
        if path == "/ping":
            self._send_json(200, {
                "ok": True,
                "plugin": "abaqus-ai-bridge",
                "version": PLUGIN_VERSION,
                "gui_pid": os.getpid(),
                "port": ctrl.port,
                "running": ctrl.running,
            })
            return

        if path == "/openapi.json":
            self._send_json(200, _build_openapi_spec(ctrl.port))
            return

        if path == "/status":
            if not self._check_auth():
                return
            resp = ctrl.submit_kernel_job({"action": "status"}, timeout=20.0)
            self._send_json(200, resp)
            return

        if path == "/jobs":
            if not self._check_auth():
                return
            resp = ctrl.submit_kernel_job({"action": "job_status"}, timeout=20.0)
            self._send_json(200, resp)
            return

        if path == "/checkpoints":
            if not self._check_auth():
                return
            resp = ctrl.submit_kernel_job({"action": "checkpoint", "checkpoint_action": "list"}, timeout=15.0)
            self._send_json(200, resp)
            return

        self._send_json(404, {"ok": False, "error": "Not found: %s" % path})

    def do_POST(self):
        if not self._check_host():
            return
        if not self._check_auth():
            return
        ctrl = self.server.controller
        path = self._normalized_path()

        if path == "/stop":
            ctrl.request_stop()
            self._send_json(200, {"ok": True, "message": "Bridge stopping"})
            return

        if path == "/reset":
            resp = ctrl.submit_kernel_job({"action": "reset"}, timeout=15.0)
            self._send_json(200, resp)
            return

        if path == "/checkpoint":
            try:
                body = self._read_json()
            except _RequestError as exc:
                self._send_json(exc.status_code, {"ok": False, "error": exc.message})
                return
            raw_act = body.get("action")
            ckpt_act = "create" if raw_act is None else raw_act
            if not isinstance(ckpt_act, str) or ckpt_act.strip().lower() not in ("create", "list", "delete"):
                self._send_json(400, {"ok": False, "error": "action must be 'create', 'list', or 'delete'"})
                return
            raw_keep = body.get("max_keep")
            if raw_keep is not None:
                if isinstance(raw_keep, bool):
                    self._send_json(400, {"ok": False, "error": "Invalid 'max_keep': must be an integer"})
                    return
                try:
                    raw_keep = int(raw_keep)
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "Invalid 'max_keep': must be an integer"})
                    return
            raw_to = body.get("timeout")
            try:
                timeout = 60.0 if raw_to is None else float(raw_to)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid 'timeout': must be a number"})
                return
            if not (timeout > 0):
                self._send_json(400, {"ok": False, "error": "Invalid 'timeout': must be > 0"})
                return
            payload = {
                "action": "checkpoint",
                "checkpoint_action": ckpt_act.strip().lower(),
                "label": body.get("label"),
                "checkpoint_id": body.get("checkpoint_id"),
                "max_keep": raw_keep,
                "force": bool(body.get("force") or False),
            }
            resp = ctrl.submit_kernel_job(payload, timeout=max(5.0, min(timeout, 600.0)))
            self._send_json(200, resp)
            return

        if path == "/rollback":
            try:
                body = self._read_json()
            except _RequestError as exc:
                self._send_json(exc.status_code, {"ok": False, "error": exc.message})
                return
            raw_to = body.get("timeout")
            try:
                timeout = 60.0 if raw_to is None else float(raw_to)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid 'timeout': must be a number"})
                return
            if not (timeout > 0):
                self._send_json(400, {"ok": False, "error": "Invalid 'timeout': must be > 0"})
                return
            restore_orig = body.get("restore_original_path")
            payload = {
                "action": "rollback",
                "checkpoint_id": body.get("checkpoint_id"),
                "restore_original_path": True if restore_orig is None else bool(restore_orig),
                "force": bool(body.get("force") or False),
            }
            resp = ctrl.submit_kernel_job(payload, timeout=max(5.0, min(timeout, 600.0)))
            self._send_json(200, resp)
            return

        if path == "/screenshot":
            try:
                body = self._read_json()
            except _RequestError as exc:
                self._send_json(exc.status_code, {"ok": False, "error": exc.message})
                return
            raw_to = body.get("timeout")
            try:
                timeout = 30.0 if raw_to is None else float(raw_to)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid 'timeout': must be a number"})
                return
            if not (timeout > 0):
                self._send_json(400, {"ok": False, "error": "Invalid 'timeout': must be > 0"})
                return
            payload = {
                "action": "screenshot",
                "viewport": body.get("viewport"),
                "output_path": body.get("output_path"),
                "width": body.get("width"),
                "height": body.get("height"),
                "fit_view": bool(body.get("fit_view") or False),
            }
            resp = ctrl.submit_kernel_job(payload, timeout=max(5.0, min(timeout, 300.0)))
            self._send_json(200, resp)
            return

        if path == "/job_status":
            try:
                body = self._read_json()
            except _RequestError as exc:
                self._send_json(exc.status_code, {"ok": False, "error": exc.message})
                return
            raw_tl = body.get("tail_lines")
            try:
                tail_lines = 40 if raw_tl is None else int(raw_tl)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid 'tail_lines': must be an integer"})
                return
            payload = {
                "action": "job_status",
                "job_name": body.get("job_name"),
                "work_dir": body.get("work_dir"),
                "tail_lines": max(1, min(tail_lines, 200)),
            }
            resp = ctrl.submit_kernel_job(payload, timeout=20.0)
            self._send_json(200, resp)
            return

        if path == "/exec":
            try:
                body = self._read_json()
            except _RequestError as exc:
                self._send_json(exc.status_code, {"ok": False, "error": exc.message})
                return

            code = body.get("code", "")
            raw_mode = body.get("mode")
            mode = "exec" if raw_mode is None else raw_mode
            raw_to = body.get("timeout")
            try:
                timeout = 60.0 if raw_to is None else float(raw_to)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "Invalid 'timeout': must be a number"})
                return
            if not (timeout > 0):
                self._send_json(400, {"ok": False, "error": "Invalid 'timeout': must be > 0"})
                return
            if mode not in ("exec", "eval"):
                self._send_json(400, {"ok": False, "error": "mode must be 'exec' or 'eval'"})
                return
            if not isinstance(code, str) or not code.strip():
                self._send_json(400, {"ok": False, "error": "Missing non-empty 'code'"})
                return

            resp = ctrl.submit_kernel_job(
                {
                    "action": mode,
                    "code": code,
                    "checkpoint_before": bool(body.get("checkpoint_before") or False),
                    "checkpoint_label": body.get("checkpoint_label"),
                    "max_keep": body.get("max_keep"),
                },
                timeout=max(1.0, min(timeout, 3600.0)),
            )
            self._send_json(200, resp)
            return

        self._send_json(404, {"ok": False, "error": "Not found: %s" % path})


class _PendingJob(object):
    def __init__(self, req_id, payload, timeout):
        my_pid = os.getpid()
        self.req_id = req_id
        self.payload = payload
        self.timeout = timeout
        self.created_at = time.time()
        self.req_file = os.path.join(IPC_DIR, "req_%d_%s.json" % (my_pid, req_id))
        self.resp_file = os.path.join(IPC_DIR, "resp_%d_%s.json" % (my_pid, req_id))
        self.event = threading.Event()
        self.response = None
        self.dispatched_at = None
        self.cancelled = False
        self.timed_out = False


class AIBridgeController(FXObject):
    _BASE_ID = getattr(FXObject, "ID_LAST", 1000)
    [
        ID_START,
        ID_STOP,
        ID_INFO,
        ID_POLL,
        ID_AUTOSTART,
    ] = list(range(_BASE_ID, _BASE_ID + 5))

    def __init__(self):
        FXObject.__init__(self)
        FXMAPFUNC(self, SEL_COMMAND, self.ID_START, AIBridgeController.onCmdStart)
        FXMAPFUNC(self, SEL_COMMAND, self.ID_STOP, AIBridgeController.onCmdStop)
        FXMAPFUNC(self, SEL_COMMAND, self.ID_INFO, AIBridgeController.onCmdInfo)
        FXMAPFUNC(self, SEL_TIMEOUT, self.ID_POLL, AIBridgeController.onTimeoutPoll)
        FXMAPFUNC(self, SEL_TIMEOUT, self.ID_AUTOSTART, AIBridgeController.onTimeoutAutoStart)

        self.running = False
        self.port = None
        self.token = ""
        self._httpd = None
        self._thread = None
        self._poll_timer = None
        self._autostart_timer = None
        self._stop_requested = False
        self._job_lock = threading.Lock()
        self._job_queue = queue.Queue()
        self._inflight = None
        self._active_job = None
        self._stale_jobs = []
        self._instance_session_file = None
        self._started_at = None

    def schedule_autostart(self):
        try:
            self._autostart_timer = getAFXApp().addTimeout(
                AUTOSTART_DELAY_MS, self, self.ID_AUTOSTART
            )
        except Exception as exc:
            _write_msg("Autostart timer failed: %s" % exc)

    def onTimeoutAutoStart(self, sender, sel, ptr):
        self._autostart_timer = None
        if not self.running:
            self.start_server(silent=True)
        return 1

    def onCmdStart(self, sender, sel, ptr):
        if self.running:
            self.show_info_dialog("AI Bridge is already running.")
        else:
            ok, msg = self.start_server(silent=False)
            if not ok:
                try:
                    showAFXErrorDialog(getAFXApp().getAFXMainWindow(), msg)
                except Exception:
                    _write_msg(msg)
        return 1

    def onCmdStop(self, sender, sel, ptr):
        if not self.running:
            _write_msg("Bridge is not running.")
        else:
            self.stop_server()
        return 1

    def onCmdInfo(self, sender, sel, ptr):
        self.show_info_dialog()
        return 1

    def show_info_dialog(self, header=None):
        lines = []
        if header:
            lines.append(header)
            lines.append("")
        if self.running:
            lines.append("Status: RUNNING (Non-blocking GUI Plugin v%s)" % PLUGIN_VERSION)
            lines.append("URL: http://%s:%d" % (HOST, self.port))
            lines.append("OpenAPI: http://%s:%d/openapi.json" % (HOST, self.port))
            lines.append("Session file: %s" % SESSION_FILE)
            lines.append("Client CLI: %s" % CLIENT_SCRIPT)
            lines.append("Started at: %s" % self._started_at)
        else:
            lines.append("Status: STOPPED")
            lines.append("Click Plug-ins -> AI Bridge -> Start Server to start.")
        text = "\n".join(lines)
        _write_msg(text.replace("\n", " | "))
        try:
            showAFXInformationDialog(getAFXApp().getAFXMainWindow(), text)
        except Exception:
            pass

    def _find_other_live_session(self):
        """Scan ~/.abaqus_ai_bridge/sessions/ for another live Abaqus window and prune dead entries."""
        if not os.path.isdir(SESSIONS_DIR):
            return None
        my_pid = os.getpid()
        candidates = []
        for name in os.listdir(SESSIONS_DIR):
            if not (name.startswith("session_") and name.endswith(".json")):
                continue
            fpath = os.path.join(SESSIONS_DIR, name)
            try:
                mtime = os.path.getmtime(fpath)
                candidates.append((mtime, fpath))
            except Exception:
                pass
        candidates.sort(reverse=True)

        live_meta = None
        for _, fpath in candidates:
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                try:
                    os.remove(fpath)
                except Exception:
                    pass
                continue

            pid = meta.get("gui_pid")
            port = meta.get("port")
            host = meta.get("host", HOST)
            if pid == my_pid and port == self.port:
                continue
            if port and _probe_bridge_alive(host, port, expected_pid=pid):
                if live_meta is None:
                    live_meta = meta
            else:
                try:
                    os.remove(fpath)
                except Exception:
                    pass
        return live_meta

    def _write_session_files(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        os.makedirs(IPC_DIR, exist_ok=True)
        my_pid = os.getpid()
        meta = {
            "plugin": "abaqus-ai-bridge",
            "version": PLUGIN_VERSION,
            "mode": "gui_plugin",
            "host": HOST,
            "port": self.port,
            "url": "http://%s:%d" % (HOST, self.port),
            "openapi_url": "http://%s:%d/openapi.json" % (HOST, self.port),
            "token": self.token,
            "gui_pid": my_pid,
            "started_at": self._started_at,
            "client_script": CLIENT_SCRIPT,
            "endpoints": [
                "/ping",
                "/openapi.json",
                "/status",
                "/exec",
                "/checkpoint",
                "/checkpoints",
                "/rollback",
                "/screenshot",
                "/job_status",
                "/jobs",
                "/reset",
                "/stop",
            ],
        }
        self._find_other_live_session()

        self._instance_session_file = os.path.join(
            SESSIONS_DIR, "session_%d_%d.json" % (self.port, my_pid)
        )
        _write_atomic_json(self._instance_session_file, meta)
        _write_atomic_json(SESSION_FILE, meta)
        if MIRROR_SESSION_FILE:
            try:
                _write_atomic_json(MIRROR_SESSION_FILE, meta)
            except Exception:
                pass

    def _remove_session_files(self):
        my_pid = os.getpid()
        if self._instance_session_file and os.path.exists(self._instance_session_file):
            try:
                os.remove(self._instance_session_file)
            except Exception:
                pass
        self._instance_session_file = None

        if os.path.isdir(SESSIONS_DIR):
            for name in os.listdir(SESSIONS_DIR):
                if name.endswith("_%d.json" % my_pid):
                    try:
                        os.remove(os.path.join(SESSIONS_DIR, name))
                    except Exception:
                        pass

        fallback_meta = self._find_other_live_session()

        targets = [SESSION_FILE]
        if MIRROR_SESSION_FILE:
            targets.append(MIRROR_SESSION_FILE)

        for p in targets:
            try:
                if fallback_meta is not None:
                    _write_atomic_json(p, fallback_meta)
                    continue
                if not os.path.exists(p):
                    continue
                owner_pid = None
                owner_port = None
                owner_host = HOST
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        cur = json.load(f)
                        owner_pid = cur.get("gui_pid")
                        owner_port = cur.get("port")
                        owner_host = cur.get("host", HOST)
                except Exception:
                    owner_pid = my_pid
                if owner_pid in (None, my_pid) or not (
                    owner_port and _probe_bridge_alive(owner_host, owner_port, expected_pid=owner_pid)
                ):
                    os.remove(p)
            except Exception:
                pass

    def _cleanup_ipc_dir(self):
        """Clean only this GUI PID's IPC files (plus crashed foreign leftovers older than 1h)."""
        if not os.path.isdir(IPC_DIR):
            return
        my_pid = os.getpid()
        own_prefixes = (
            "req_%d_" % my_pid,
            "resp_%d_" % my_pid,
            "shot_%d_" % my_pid,
        )
        now = time.time()
        for name in os.listdir(IPC_DIR):
            if not name.startswith(("req_", "resp_", "shot_")):
                continue
            fpath = os.path.join(IPC_DIR, name)
            try:
                if name.startswith(own_prefixes):
                    os.remove(fpath)
                elif (now - os.path.getmtime(fpath)) > STALE_IPC_AGE_SEC:
                    os.remove(fpath)
            except Exception:
                pass

    def start_server(self, silent=False):
        if self.running:
            return True, "Already running"

        os.makedirs(STATE_DIR, exist_ok=True)
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        os.makedirs(IPC_DIR, exist_ok=True)
        self._cleanup_ipc_dir()

        self.token = secrets.token_hex(16)
        self._stop_requested = False
        with self._job_lock:
            self._inflight = None
            self._active_job = None
            self._stale_jobs = []

        httpd = None
        bound_port = None
        last_err = None
        for port in PORT_RANGE:
            try:
                httpd = _BridgeHTTPServer((HOST, port), self)
                bound_port = port
                break
            except OSError as exc:
                last_err = exc

        if httpd is None:
            msg = "Failed to bind any port in %s: %s" % (list(PORT_RANGE), last_err)
            _write_msg(msg)
            return False, msg

        self._httpd = httpd
        self.port = bound_port
        self.running = True
        self._started_at = time.strftime("%Y-%m-%d %H:%M:%S")
        self._write_session_files()

        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="AbaqusAIBridgeHTTP",
            daemon=True,
        )
        self._thread.start()

        self._poll_timer = getAFXApp().addTimeout(POLL_INTERVAL_MS, self, self.ID_POLL)

        _write_msg(
            "Started at http://%s:%d (non-blocking GUI plugin v%s). Session: %s"
            % (HOST, self.port, PLUGIN_VERSION, SESSION_FILE)
        )
        if not silent:
            self.show_info_dialog("AI Bridge started successfully.")
        return True, "Started"

    def request_stop(self):
        self._stop_requested = True

    def stop_server(self, *args, **kwargs):
        if not self.running:
            self._remove_session_files()
            return
        self.running = False
        self._stop_requested = False

        if self._poll_timer is not None:
            try:
                getAFXApp().removeTimeout(self._poll_timer)
            except Exception:
                pass
            self._poll_timer = None

        with self._job_lock:
            if self._inflight is not None:
                self._inflight.cancelled = True
                self._inflight.response = {"ok": False, "error": "Bridge stopped before job completed"}
                self._inflight.event.set()
                self._inflight = None

            self._active_job = None
            self._stale_jobs = []

            while not self._job_queue.empty():
                try:
                    job = self._job_queue.get_nowait()
                    job.cancelled = True
                    job.response = {"ok": False, "error": "Bridge stopped before job started"}
                    job.event.set()
                except queue.Empty:
                    break

        # Clean session and IPC files BEFORE shutting down HTTP thread so atexit
        # during Python interpreter finalization can never abort prior to cleanup.
        self._remove_session_files()
        self._cleanup_ipc_dir()

        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            def _close_srv(srv):
                try:
                    srv.shutdown()
                except Exception:
                    pass
                try:
                    srv.server_close()
                except Exception:
                    pass

            try:
                t = threading.Thread(target=_close_srv, args=(httpd,), daemon=True)
                t.start()
                t.join(timeout=0.35)
            except RuntimeError:
                # Python 3.10+ interpreter shutdown forbids Thread.start(); close socket directly.
                try:
                    httpd.server_close()
                except Exception:
                    pass

        _write_msg("Bridge stopped cleanly.")

    def submit_kernel_job(self, payload, timeout=60.0):
        if not self.running:
            return {"ok": False, "error": "Bridge is not running"}
        req_id = uuid.uuid4().hex
        job = _PendingJob(req_id, payload, timeout)
        try:
            _write_atomic_json(job.req_file, payload)
        except Exception as exc:
            return {"ok": False, "error": "Failed to write IPC request: %s" % exc}

        self._job_queue.put(job)
        wait_margin = min(0.25, max(0.05, timeout * 0.25))
        finished = job.event.wait(timeout=timeout + wait_margin)
        if not finished:
            cleanup_now = False
            busy_sec = None
            with self._job_lock:
                if job.response is not None:
                    return job.response
                job.timed_out = True
                job.cancelled = True
                if job.dispatched_at is None:
                    cleanup_now = True
                    active = self._active_job
                    if active is not None and active.dispatched_at is not None:
                        busy_sec = max(0.0, time.time() - active.dispatched_at)

            if cleanup_now:
                self._cleanup_job_files(job)
                if busy_sec is not None:
                    return {
                        "ok": False,
                        "error": (
                            "Timed out waiting in queue (%.1fs): Abaqus kernel is still busy "
                            "executing a previous command (running for %.1fs)." % (timeout, busy_sec)
                        ),
                    }
                return {"ok": False, "error": "Timed out waiting in queue for Abaqus kernel (%.1fs)" % timeout}
            return {
                "ok": False,
                "error": "Timed out waiting for Abaqus kernel response (%.1fs)" % timeout,
            }
        return job.response or {"ok": False, "error": "Empty response from kernel"}

    def _cleanup_job_files(self, job):
        for p in (
            job.req_file,
            job.resp_file,
            "%s.%d.tmp" % (job.resp_file, os.getpid()),
            job.resp_file + ".tmp",
            job.resp_file + ".fallback.tmp",
        ):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass

    def _finalize_job_from_file(self, job):
        try:
            with open(job.resp_file, "r", encoding="utf-8") as f:
                resp = json.load(f)
        except Exception as exc:
            resp = {"ok": False, "error": "Failed to read kernel response: %s" % exc}
        with self._job_lock:
            job.response = resp
        self._cleanup_job_files(job)
        job.event.set()

    def _try_claim_job_for_dispatch(self, job):
        """Atomically verify a queued job has not timed out or been cancelled before dispatch."""
        now = time.time()
        with self._job_lock:
            if job.cancelled:
                return "cancelled"
            if (now - job.created_at) > job.timeout:
                job.timed_out = True
                job.cancelled = True
                job.response = {
                    "ok": False,
                    "error": "Timed out waiting in queue for Abaqus kernel (%.1fs)" % job.timeout,
                }
                return "expired"
            job.dispatched_at = now
            self._active_job = job
            return "claimed"

    def _dispatch_to_kernel(self, job):
        cmd = (
            "import sys; "
            "sys.path.insert(0, %r) if %r not in sys.path else None; "
            "import abaqus_ai_bridge_kernel; "
            "abaqus_ai_bridge_kernel.handle_request(%r, %r)"
        ) % (PLUGIN_DIR, PLUGIN_DIR, job.req_file, job.resp_file)

        action = job.payload.get("action", "exec")
        if action in ("exec", "eval"):
            lines = job.payload.get("code", "").strip().splitlines()
            preview = lines[0][:70] if lines else ""
            _write_msg("Kernel %s: %s" % (action, preview))
        elif action in ("checkpoint", "rollback"):
            _write_msg("Kernel %s" % action)

        try:
            _call_send_command(cmd)
        except BaseException as exc:
            if os.path.exists(job.resp_file):
                self._finalize_job_from_file(job)
            else:
                with self._job_lock:
                    job.response = {
                        "ok": False,
                        "error": "sendCommand failed (%s): %s" % (type(exc).__name__, exc),
                    }
                self._cleanup_job_files(job)
                job.event.set()
            with self._job_lock:
                self._active_job = None
            return "done"

        if os.path.exists(job.resp_file):
            self._finalize_job_from_file(job)
            with self._job_lock:
                self._active_job = None
            return "done"

        return "inflight"

    def onTimeoutPoll(self, sender, sel, ptr):
        self._poll_timer = None
        if self._stop_requested:
            self.stop_server()
            return 1
        if not self.running:
            return 1

        try:
            if self._stale_jobs:
                still_stale = []
                now = time.time()
                for sjob in self._stale_jobs:
                    if os.path.exists(sjob.resp_file):
                        self._cleanup_job_files(sjob)
                    elif (now - (sjob.dispatched_at or now)) < max(sjob.timeout * 10.0, 600.0):
                        still_stale.append(sjob)
                    else:
                        self._cleanup_job_files(sjob)
                self._stale_jobs = still_stale

            if self._inflight is not None:
                job = self._inflight
                if os.path.exists(job.resp_file):
                    self._finalize_job_from_file(job)
                    with self._job_lock:
                        self._inflight = None
                        self._active_job = None
                elif (time.time() - job.dispatched_at) > job.timeout:
                    with self._job_lock:
                        job.timed_out = True
                        job.cancelled = True
                        job.response = {
                            "ok": False,
                            "error": "Kernel execution exceeded timeout (%.1fs)" % job.timeout,
                        }
                        self._stale_jobs.append(job)
                        self._inflight = None
                        self._active_job = None
                    job.event.set()

            while self._inflight is None and not self._job_queue.empty():
                try:
                    next_job = self._job_queue.get_nowait()
                except queue.Empty:
                    break
                claim = self._try_claim_job_for_dispatch(next_job)
                if claim == "cancelled":
                    self._cleanup_job_files(next_job)
                    continue
                if claim == "expired":
                    self._cleanup_job_files(next_job)
                    next_job.event.set()
                    continue
                state = self._dispatch_to_kernel(next_job)
                if state == "inflight":
                    with self._job_lock:
                        self._inflight = next_job
                    break
        except Exception as exc:
            _write_msg("Poll error: %s" % exc)
        finally:
            if self.running and not self._stop_requested:
                self._poll_timer = getAFXApp().addTimeout(POLL_INTERVAL_MS, self, self.ID_POLL)

        return 1


# Keep module-level global reference so FXObject C++ pointer is never garbage-collected.
_BRIDGE_CONTROLLER = AIBridgeController()

toolset = getAFXApp().getAFXMainWindow().getPluginToolset()

toolset.registerGuiMenuButton(
    object=_BRIDGE_CONTROLLER,
    messageId=AIBridgeController.ID_START,
    buttonText="AI Bridge|Start Server",
    applicableModules=ALL,
    version=PLUGIN_VERSION,
    author="Abaqus AI Bridge",
    description="Start the model-agnostic local HTTP AI Bridge server (127.0.0.1:18765).",
)

toolset.registerGuiMenuButton(
    object=_BRIDGE_CONTROLLER,
    messageId=AIBridgeController.ID_STOP,
    buttonText="AI Bridge|Stop Server",
    applicableModules=ALL,
    version=PLUGIN_VERSION,
    author="Abaqus AI Bridge",
    description="Stop the local HTTP AI Bridge server.",
)

toolset.registerGuiMenuButton(
    object=_BRIDGE_CONTROLLER,
    messageId=AIBridgeController.ID_INFO,
    buttonText="AI Bridge|Show Connection Info...",
    applicableModules=ALL,
    version=PLUGIN_VERSION,
    author="Abaqus AI Bridge",
    description="Show current AI Bridge connection URL, session file path, and status.",
)

_log_file("Plugin registered successfully (GUI PID=%d)." % os.getpid())
_BRIDGE_CONTROLLER.schedule_autostart()

atexit.register(_BRIDGE_CONTROLLER.stop_server)
try:
    addExitCallback(lambda *args, **kwargs: _BRIDGE_CONTROLLER.stop_server())
except Exception:
    pass
