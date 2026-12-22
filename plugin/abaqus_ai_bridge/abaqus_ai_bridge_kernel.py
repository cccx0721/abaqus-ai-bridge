# -*- coding: utf-8 -*-
"""
Abaqus/CAE AI Bridge - Kernel Executor (runs inside ABQcaeK main thread).

Invoked by abaqus_ai_bridge_plugin.py via sendCommand(...) so every command
runs safely on the Abaqus kernel main thread and immediately refreshes the
3D Viewport and Model Tree upon completion.
"""

import contextlib
import io
import json
import os
import sys
import traceback

_EXEC_NS = None


def _init_namespace(force_reset=False):
    global _EXEC_NS
    if _EXEC_NS is None or force_reset:
        ns = {"__name__": "__abaqus_ai_bridge__"}
        try:
            import abaqusConstants
            ns["abaqusConstants"] = abaqusConstants
            for k, v in vars(abaqusConstants).items():
                if not k.startswith("_"):
                    ns[k] = v
        except Exception:
            pass
        try:
            import caeModules
            ns["caeModules"] = caeModules
        except Exception:
            pass
        _EXEC_NS = ns

    # Always refresh live mdb & session (handles File -> New / File -> Open)
    try:
        import abaqus
        _EXEC_NS["abaqus"] = abaqus
        _EXEC_NS["mdb"] = abaqus.mdb
        _EXEC_NS["session"] = abaqus.session
    except Exception:
        pass

    return _EXEC_NS


def _collect_status(ns):
    info = {
        "kernel_pid": os.getpid(),
        "cwd": os.getcwd(),
        "python": sys.version.split()[0],
        "mdb_path": None,
        "models": {},
        "jobs": [],
        "viewports": [],
        "active_viewport": None,
        "displayed_object": None,
    }
    mdb_obj = ns.get("mdb")
    if mdb_obj is not None:
        try:
            info["mdb_path"] = getattr(mdb_obj, "pathName", None)
        except Exception:
            pass
        try:
            info["jobs"] = list(mdb_obj.jobs.keys())
        except Exception:
            pass
        try:
            models_summary = {}
            for mname in mdb_obj.models.keys():
                m = mdb_obj.models[mname]
                models_summary[mname] = {
                    "parts": list(m.parts.keys()),
                    "materials": list(m.materials.keys()),
                    "sections": list(m.sections.keys()),
                    "steps": list(m.steps.keys()),
                    "instances": list(m.rootAssembly.instances.keys()) if hasattr(m, "rootAssembly") else [],
                }
            info["models"] = models_summary
        except Exception as exc:
            info["models_error"] = str(exc)

    session_obj = ns.get("session")
    if session_obj is not None:
        try:
            info["viewports"] = list(session_obj.viewports.keys())
        except Exception:
            pass
        try:
            vp_name = session_obj.currentViewportName
            info["active_viewport"] = vp_name
            if vp_name and vp_name in session_obj.viewports:
                disp = session_obj.viewports[vp_name].displayedObject
                info["displayed_object"] = repr(disp) if disp is not None else None
        except Exception:
            pass

    return info


def _write_atomic_json(path, payload):
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, default=repr)
    os.replace(tmp_path, path)


def handle_request(req_file, resp_file):
    """Execute one IPC request from the GUI bridge and write atomic JSON response."""
    response = {
        "ok": False,
        "stdout": "",
        "stderr": "",
        "result": None,
        "error": None,
    }
    try:
        with open(req_file, "r", encoding="utf-8") as f:
            req = json.load(f)

        action = req.get("action", "exec")

        if action == "status":
            ns = _init_namespace(force_reset=False)
            response["ok"] = True
            response["status"] = _collect_status(ns)
        elif action == "reset":
            _init_namespace(force_reset=True)
            response["ok"] = True
            response["message"] = "Kernel execution namespace reset."
        elif action in ("exec", "eval"):
            code = req.get("code", "")
            ns = _init_namespace(force_reset=False)
            ns.pop("_result", None)
            buf_out = io.StringIO()
            buf_err = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                    if action == "eval":
                        val = eval(code, ns, ns)
                    else:
                        exec(compile(code, "<abaqus_ai_bridge>", "exec"), ns, ns)
                        val = ns.get("_result", None)
                response["ok"] = True
                response["result"] = val
            except SystemExit as exc:
                # Prevent user/AI scripts calling sys.exit() from killing ABQcaeK.exe
                response["ok"] = False
                response["error"] = "SystemExit intercepted (kernel kept alive): code=%r" % (exc.code,)
            except Exception:
                response["ok"] = False
                response["error"] = traceback.format_exc()
            response["stdout"] = buf_out.getvalue()
            response["stderr"] = buf_err.getvalue()
        else:
            response["error"] = "Unknown action: %s" % action
    except Exception:
        response["ok"] = False
        response["error"] = traceback.format_exc()
    finally:
        try:
            _write_atomic_json(resp_file, response)
        except Exception:
            pass
