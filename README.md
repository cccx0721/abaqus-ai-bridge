# Abaqus/CAE Standard AI Bridge Plug-in & MCP Server

A model-agnostic, non-blocking **Abaqus/CAE GUI Plug-in** + **zero-dependency MCP Server** that exposes a local HTTP REST API (`127.0.0.1:18765`, OpenAPI 3.0) and standard **Model Context Protocol (MCP)** tools so **any AI assistant** (Antigravity, ChatGPT, Codex, Claude Desktop, Claude Code, Cursor, custom Python scripts) can inspect, model, screenshot, monitor jobs, and drive a live Abaqus/CAE session in real time — **without freezing the GUI**.

## Key Features
- **Real-time Viewport & Model Tree Refresh**: Dispatches discrete commands from `ABQcaeG` (GUI) to `ABQcaeK` (Kernel main thread) via FOX `addTimeout` + `sendCommand(..., writeToReplay=False)`. Every modeling/meshing action immediately updates the 3D Viewport and Model Tree while keeping `abaqus.rpy` clean.
- **Rolling `.cae` Checkpoints & One-Click Undo (`abaqus_checkpoint` & `abaqus_rollback`)**: Abaqus has no `Ctrl+Z` undo for Python operations; save rolling `.cae` snapshots (or pass `checkpoint_before=true` on `abaqus_exec`) and roll back in 1 second without hijacking your original `.cae` file path.
- **Zero-Dependency Standard MCP Server (`abaqus_mcp_server.py`)**: Register once in Antigravity, Cursor, Claude Desktop, Claude Code, or Codex CLI and AI automatically discovers `abaqus_ping`, `abaqus_status`, `abaqus_exec`, `abaqus_checkpoint`, `abaqus_rollback`, `abaqus_screenshot`, `abaqus_job_monitor`, and `abaqus_reset` — no manual handoff prompts needed.
- **Visual Inspection (`POST /screenshot` & `abaqus_screenshot`)**: Captures the active Abaqus 3D Viewport as PNG and returns it as a native MCP image so multimodal AIs can visually verify geometry, mesh quality, and stress contours.
- **Non-blocking Job Monitoring (`POST /job_status` & `abaqus_job_monitor`)**: Reads live `mdb.jobs` status plus trailing lines and multi-line `***ERROR` / `***WARNING` / `Abaqus Error:` diagnostics from `.log`, `.sta`, `.msg`, and `.dat` files (UTF-8/GB18030 compatible, bounded scanning for GB-scale logs).
- **Safe, Non-Intrusive & Proxy-Immune**: Binds strictly to `127.0.0.1`, guards endpoints with a random per-session `X-Bridge-Token` + `Host` check, intercepts `sys.exit()` in user scripts, bypasses system/env proxies (`ProxyHandler({})`), and never touches Windows registry, environment variables, or VPN/proxy settings.

## Repository Structure
```text
abaqus-ai-bridge/
├── plugin/
│   └── abaqus_ai_bridge/
│       ├── abaqus_ai_bridge_plugin.py   # Abaqus GUI plug-in (ABQcaeG, HTTP server + FOX timer)
│       └── abaqus_ai_bridge_kernel.py   # Abaqus Kernel executor (ABQcaeK main thread)
├── mcp/
│   └── abaqus_mcp_server.py             # Zero-dependency standard MCP stdio server
├── client/
│   └── abaqus_ai_client.py              # Zero-dependency universal Python 3 CLI client
├── install.ps1                          # One-click Windows PowerShell installer
├── uninstall.ps1                        # Clean Windows PowerShell uninstaller
├── AI_HANDOFF.md                        # Guide for non-MCP AI assistants
└── README.md
```

## Requirements
- **Abaqus/CAE 2024 or later** (embedded Python 3; tested on Abaqus/CAE 2026 with Python 3.10). Older Abaqus versions (2023 and earlier using Python 2.7) are not supported.
- **Python 3** (standard library only — zero `pip` packages required) for the CLI client and MCP server.

## Quick Install (Windows)
Run in PowerShell:
```powershell
.\install.ps1
```
Then restart **Abaqus/CAE**.
- The bridge auto-starts ~1.5s after Abaqus/CAE launches.
- Manage manually anytime under **`Plug-ins -> AI Bridge`** (`Start Server`, `Stop Server`, `Show Connection Info...`).
- To cleanly remove later, run `.\uninstall.ps1`.

## MCP Setup (Recommended — Configure Once, Works Automatically)
Add this snippet to your MCP client config (Antigravity `~/.gemini/config/mcp_config.json`, Cursor MCP settings, Claude Desktop `claude_desktop_config.json`, etc.):

```json
{
  "mcpServers": {
    "abaqus": {
      "command": "python",
      "args": ["C:\\Users\\<YOUR_USER>\\.abaqus_ai_bridge\\abaqus_mcp_server.py"]
    }
  }
}
```

Available MCP tools:
- `abaqus_ping` — check bridge connectivity
- `abaqus_status` — inspect models, parts, materials, steps, instances, jobs, viewport
- `abaqus_exec` — execute Python on Abaqus kernel main thread with live 3D refresh (+ optional `checkpoint_before=true`)
- `abaqus_checkpoint` — create, list, or delete rolling `.cae` snapshots (auto-prunes beyond `max_keep=5`)
- `abaqus_rollback` — one-click undo: restore the latest (or specified) `.cae` snapshot and refresh 3D viewport
- `abaqus_screenshot` — capture 3D viewport as PNG (returned as native MCP image)
- `abaqus_job_monitor` — inspect jobs and `.log`/`.sta`/`.msg`/`.dat` progress & diagnostics
- `abaqus_reset` — reset custom variables in bridge namespace

## CLI Quick Usage (For Non-MCP Workflows)
```powershell
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" ping
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" status
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" checkpoint "before_partition"
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" --checkpoint exec "print(list(mdb.models.keys()))"
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" rollback
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" --timeout 300 exec-file .\heavy_mesh.py
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" screenshot .\viewport.png
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" jobs Job-1
```

## HTTP REST API
Read `url` and `token` from `%USERPROFILE%\.abaqus_ai_bridge\session.json`, and pass `X-Bridge-Token: <token>` on protected endpoints:

| Method | Endpoint | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/ping` | No | Health check (`gui_pid`, `port`, `running`) |
| `GET` | `/openapi.json` | No | OpenAPI 3.0 specification |
| `GET` | `/status` | Yes | Live `mdb` models, parts, materials, steps, jobs, viewport |
| `GET` | `/jobs` | Yes | Quick list of all `mdb.jobs` and their statuses |
| `GET` | `/checkpoints` | Yes | List rolling `.cae` checkpoints available for rollback |
| `POST` | `/exec` | Yes | Execute Python (`{"code": "...", "mode": "exec"\|"eval", "timeout": 60, "checkpoint_before": false}`) |
| `POST` | `/checkpoint` | Yes | Create/list/delete snapshots (`{"action": "create"\|"list"\|"delete", "label": "...", "max_keep": 5}`) |
| `POST` | `/rollback` | Yes | Restore latest or given snapshot (`{"checkpoint_id": null, "restore_original_path": true}`) |
| `POST` | `/screenshot` | Yes | Capture active 3D viewport as base64 PNG (+ optional `output_path`) |
| `POST` | `/job_status` | Yes | Inspect jobs + `.log`/`.sta`/`.msg`/`.dat` tail and multi-line `***ERROR`/`***WARNING` |
| `POST` | `/reset` | Yes | Reset custom user variables in bridge namespace |
| `POST` | `/stop` | Yes | Stop the bridge server cleanly |

## Using with Non-MCP AI Assistants
Attach or send [`AI_HANDOFF.md`](AI_HANDOFF.md) directly to any AI without MCP support so it immediately knows how to drive your live Abaqus/CAE session via CLI or HTTP.
