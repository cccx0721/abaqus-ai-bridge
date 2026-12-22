# Abaqus/CAE Standard AI Bridge Plug-in

A model-agnostic, non-blocking **Abaqus/CAE GUI Plug-in** that exposes a local HTTP REST API (`127.0.0.1:18765`, OpenAPI 3.0) so **any AI assistant** (Antigravity, ChatGPT, Codex, Claude Code, Cursor, custom Python scripts) can inspect and drive a live Abaqus/CAE session in real time — **without freezing the GUI**.

## Key Features
- **Real-time Viewport & Model Tree Refresh**: Dispatches discrete commands from `ABQcaeG` (GUI process) to `ABQcaeK` (Kernel main thread) via FOX `addTimeout` + `sendCommand`. Every modeling/meshing action immediately renders in the 3D Viewport and updates the Model Tree.
- **Non-blocking Interactive GUI**: Rotate, zoom, click, and inspect your model freely while an AI assistant remains connected.
- **Model-Agnostic Standard Interface**: Self-describing `GET /openapi.json`, predictable session discovery file (`~/.abaqus_ai_bridge/session.json`), and a zero-dependency Python 3 CLI client (`abaqus_ai_client.py`).
- **Thread-Safe & Session-Safe**: Executes strictly on the Abaqus kernel main thread and refreshes `mdb` / `session` references on every request (survives `File -> New` and `File -> Open`).
- **Local-Only Security**: Binds exclusively to `127.0.0.1` and guards state-reading/execution endpoints with a random per-session `X-Bridge-Token`.

## Repository Structure
```text
abaqus-ai-bridge/
├── plugin/
│   └── abaqus_ai_bridge/
│       ├── abaqus_ai_bridge_plugin.py   # Abaqus GUI plug-in (ABQcaeG, HTTP server + FOX timer)
│       └── abaqus_ai_bridge_kernel.py   # Abaqus Kernel executor (ABQcaeK main thread)
├── client/
│   └── abaqus_ai_client.py              # Zero-dependency universal Python 3 CLI client
├── install.ps1                          # One-click Windows PowerShell installer
├── AI_HANDOFF.md                        # Copy-pasteable / attachable guide for any AI model
└── README.md
```

## Requirements
- **Abaqus/CAE 2024 or later** (embedded Python 3; tested on Abaqus/CAE 2026 with Python 3.10). Older Abaqus versions (2023 and earlier using Python 2.7) are not supported.
- **Python 3** (standard library only) for running the CLI client.

## Quick Install (Windows)
Run in PowerShell:
```powershell
.\install.ps1
```
Then restart **Abaqus/CAE**.
- The bridge auto-starts ~1.5s after Abaqus/CAE launches.
- Manage manually anytime under **`Plug-ins -> AI Bridge`** (`Start Server`, `Stop Server`, `Show Connection Info...`).

## Quick Usage
```powershell
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" ping
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" status
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" exec "print(list(mdb.models.keys()))"
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" exec-file .\my_model.py
# Custom timeout (seconds) for heavy meshing or boolean operations:
python "$env:USERPROFILE\.abaqus_ai_bridge\abaqus_ai_client.py" --timeout 300 exec-file .\heavy_mesh.py
```

## HTTP REST API
Read `url` and `token` from `%USERPROFILE%\.abaqus_ai_bridge\session.json`, and pass `X-Bridge-Token: <token>` on protected endpoints:

| Method | Endpoint | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/ping` | No | Health check (`gui_pid`, `port`, `running`) |
| `GET` | `/openapi.json` | No | OpenAPI 3.0 specification |
| `GET` | `/status` | Yes | Live `mdb` models, parts, materials, steps, jobs, viewport |
| `POST` | `/exec` | Yes | Execute Python (`{"code": "...", "mode": "exec"\|"eval", "timeout": 60}`) |
| `POST` | `/reset` | Yes | Reset custom user variables in bridge namespace |
| `POST` | `/stop` | Yes | Stop the bridge server cleanly |

## Using with Any AI Assistant
Attach or send [`AI_HANDOFF.md`](AI_HANDOFF.md) directly to ChatGPT, Claude, Codex, Cursor, or any agent so it immediately knows how to connect and drive your live Abaqus/CAE session.
