# -*- coding: utf-8 -*-
"""
Universal CLI Client for Abaqus/CAE Standard AI Bridge Plug-in.
Zero external dependencies (Python 3 standard library only).
Works with any AI assistant (Antigravity, ChatGPT, Claude, Codex, Cursor, etc.).

Usage:
    python abaqus_ai_client.py ping
    python abaqus_ai_client.py status
    python abaqus_ai_client.py openapi
    python abaqus_ai_client.py exec "print(list(mdb.models.keys()))"
    python abaqus_ai_client.py eval "list(mdb.models.keys())"
    python abaqus_ai_client.py exec-file path/to/script.py
    python abaqus_ai_client.py reset
    python abaqus_ai_client.py stop
"""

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
    with open(find_session_file(), "r", encoding="utf-8") as f:
        return json.load(f)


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


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    cmd = sys.argv[1].lower()
    if cmd == "ping":
        res = request("GET", "/ping", timeout=5)
    elif cmd == "openapi":
        res = request("GET", "/openapi.json", timeout=5)
    elif cmd == "status":
        res = request("GET", "/status", timeout=25)
    elif cmd == "reset":
        res = request("POST", "/reset", payload={}, timeout=15)
    elif cmd == "stop":
        res = request("POST", "/stop", payload={}, timeout=5)
    elif cmd in ("exec", "eval"):
        if len(sys.argv) < 3:
            print(f"Usage: python abaqus_ai_client.py {cmd} \"<python code>\"")
            sys.exit(1)
        res = request("POST", "/exec", payload={"code": sys.argv[2], "mode": cmd})
    elif cmd == "exec-file":
        if len(sys.argv) < 3:
            print("Usage: python abaqus_ai_client.py exec-file <path.py>")
            sys.exit(1)
        with open(sys.argv[2], "r", encoding="utf-8") as f:
            code = f.read()
        res = request("POST", "/exec", payload={"code": code, "mode": "exec"})
    else:
        print(f"Unknown command: {cmd}")
        sys.exit(1)

    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
