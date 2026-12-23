# -*- coding: utf-8 -*-
"""
Universal CLI Client for Abaqus/CAE Standard AI Bridge Plug-in.
Zero external dependencies (Python 3 standard library only).
Works with any AI assistant (Antigravity, ChatGPT, Claude, Codex, Cursor, etc.).

Usage:
    python abaqus_ai_client.py ping
    python abaqus_ai_client.py status
    python abaqus_ai_client.py openapi
    python abaqus_ai_client.py [--timeout SEC] exec "print(list(mdb.models.keys()))"
    python abaqus_ai_client.py [--timeout SEC] eval "list(mdb.models.keys())"
    python abaqus_ai_client.py [--timeout SEC] exec-file path/to/script.py
    python abaqus_ai_client.py screenshot [output.png]
    python abaqus_ai_client.py jobs [job_name]
    python abaqus_ai_client.py reset
    python abaqus_ai_client.py stop
"""

import base64
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_SESSION_CANDIDATES = [
    os.path.join(os.path.expanduser("~"), ".abaqus_ai_bridge", "session.json"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bridge_session.json"),
]


def find_session_file():
    env_path = os.environ.get("ABAQUS_BRIDGE_SESSION")
    if env_path and os.path.exists(env_path):
        return env_path
    for path in DEFAULT_SESSION_CANDIDATES:
        if os.path.exists(path):
            return path
    raise FileNotFoundError(
        "Abaqus AI Bridge session file not found. Checked:\n  - "
        + "\n  - ".join(DEFAULT_SESSION_CANDIDATES)
        + "\nPlease make sure Abaqus/CAE is open and Plug-ins -> AI Bridge -> Start Server is active."
    )


def load_session():
    session_path = find_session_file()
    with open(session_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data["_session_path"] = session_path
    return data


def request(method, path, payload=None, timeout=65):
    sess = load_session()
    url = f"http://{sess['host']}:{sess['port']}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"X-Bridge-Token": sess["token"]}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # Bypass system/environment HTTP(S)_PROXY / ALL_PROXY for local loopback calls.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise ConnectionError(
            f"Cannot connect to Abaqus AI Bridge at http://{sess['host']}:{sess['port']} "
            f"({exc.reason}).\n"
            f"Session file '{sess.get('_session_path')}' may be stale (Abaqus/CAE closed or bridge stopped).\n"
            "Please open Abaqus/CAE and ensure Plug-ins -> AI Bridge -> Start Server is running."
        ) from exc


def _parse_args(argv):
    timeout_override = None
    positional = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--timeout", "-t"):
            if i + 1 >= len(argv):
                raise ValueError("Missing value after --timeout")
            try:
                timeout_override = float(argv[i + 1])
            except ValueError as exc:
                raise ValueError(f"Invalid --timeout value: {argv[i + 1]}") from exc
            if timeout_override <= 0:
                raise ValueError("--timeout must be > 0")
            i += 2
            continue
        if arg.startswith("--timeout="):
            raw_val = arg.split("=", 1)[1]
            try:
                timeout_override = float(raw_val)
            except ValueError as exc:
                raise ValueError(f"Invalid --timeout value: {raw_val}") from exc
            if timeout_override <= 0:
                raise ValueError("--timeout must be > 0")
            i += 1
            continue
        positional.append(arg)
        i += 1
    return positional, timeout_override


def _configure_stdio():
    """Avoid UnicodeEncodeError on Windows GBK/CP936 consoles."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main():
    _configure_stdio()
    try:
        args, timeout_override = _parse_args(sys.argv[1:])
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(2)

    if not args:
        print(__doc__)
        sys.exit(1)

    cmd = args[0].lower()
    exec_timeout = timeout_override if timeout_override is not None else 60.0
    http_timeout = max(exec_timeout + 5.0, 10.0)

    try:
        if cmd == "ping":
            res = request("GET", "/ping", timeout=timeout_override or 5)
        elif cmd == "openapi":
            res = request("GET", "/openapi.json", timeout=timeout_override or 5)
        elif cmd == "status":
            res = request("GET", "/status", timeout=timeout_override or 25)
        elif cmd == "reset":
            res = request("POST", "/reset", payload={}, timeout=timeout_override or 15)
        elif cmd == "stop":
            res = request("POST", "/stop", payload={}, timeout=timeout_override or 5)
        elif cmd in ("exec", "eval"):
            if len(args) < 2:
                print(f"Usage: python abaqus_ai_client.py [--timeout SEC] {cmd} \"<python code>\"")
                sys.exit(1)
            res = request(
                "POST",
                "/exec",
                payload={"code": args[1], "mode": cmd, "timeout": exec_timeout},
                timeout=http_timeout,
            )
        elif cmd == "exec-file":
            if len(args) < 2:
                print("Usage: python abaqus_ai_client.py [--timeout SEC] exec-file <path.py>")
                sys.exit(1)
            with open(args[1], "r", encoding="utf-8") as f:
                code = f.read()
            res = request(
                "POST",
                "/exec",
                payload={"code": code, "mode": "exec", "timeout": exec_timeout},
                timeout=http_timeout,
            )
        elif cmd == "screenshot":
            out_path = os.path.abspath(args[1]) if len(args) >= 2 else None
            res = request(
                "POST",
                "/screenshot",
                payload={"output_path": out_path, "timeout": timeout_override or 30.0},
                timeout=max((timeout_override or 30.0) + 5.0, 15.0),
            )
            b64 = res.get("image_base64")
            if res.get("ok") and out_path and b64 and not os.path.isfile(out_path):
                with open(out_path, "wb") as f:
                    f.write(base64.b64decode(b64))
                res["path"] = out_path
            if b64:
                res["image_base64"] = f"<{len(b64)} base64 chars omitted>"
        elif cmd == "jobs":
            job_name = args[1] if len(args) >= 2 else None
            res = request(
                "POST",
                "/job_status",
                payload={"job_name": job_name, "tail_lines": 40},
                timeout=timeout_override or 25.0,
            )
        else:
            sys.stderr.write(f"Unknown command: {cmd}\n")
            sys.exit(1)
    except (FileNotFoundError, ConnectionError, RuntimeError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(1)

    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
