# -*- coding: utf-8 -*-
"""
Abaqus/CAE AI Bridge - Kernel Executor (runs inside ABQcaeK main thread).

Invoked by abaqus_ai_bridge_plugin.py via sendCommand(...) so every command
runs safely on the Abaqus kernel main thread and immediately refreshes the
3D Viewport and Model Tree upon completion.
"""

import base64
import contextlib
import io
import json
import os
import sys
import traceback
import uuid

_EXEC_NS = None
MAX_SCREENSHOT_BYTES = 15 * 1024 * 1024  # 15 MB safety limit
MAX_OUTPUT_CHARS = 256 * 1024            # 256 KB stdout/stderr cap


def _truncate_output(text):
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    omitted = len(text) - MAX_OUTPUT_CHARS
    return text[:MAX_OUTPUT_CHARS] + ("\n...[truncated %d chars]" % omitted)


def _is_safe_job_name(name):
    if not isinstance(name, str) or not name or len(name) > 200:
        return False
    if any(ch in name for ch in ("/", "\\", ":", "\x00")) or ".." in name:
        return False
    return os.path.basename(name) == name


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


def _capture_screenshot(ns, req, ipc_dir):
    session_obj = ns.get("session")
    if session_obj is None:
        return {"ok": False, "error": "Abaqus session object is not available."}

    vp_name = req.get("viewport") or getattr(session_obj, "currentViewportName", None)
    if not vp_name or vp_name not in session_obj.viewports:
        return {"ok": False, "error": "Viewport not found: %r" % (vp_name,)}
    vp = session_obj.viewports[vp_name]

    if req.get("fit_view"):
        try:
            vp.view.fitView()
        except Exception:
            pass

    output_path = req.get("output_path")
    keep_file = bool(output_path)
    if output_path:
        abs_out = os.path.abspath(output_path)
        parent = os.path.dirname(abs_out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        base_no_ext = abs_out[:-4] if abs_out.lower().endswith(".png") else abs_out
    else:
        os.makedirs(ipc_dir, exist_ok=True)
        base_no_ext = os.path.join(ipc_dir, "shot_%s" % uuid.uuid4().hex)

    png_const = ns.get("PNG")
    if png_const is None:
        try:
            from abaqusConstants import PNG as png_const
        except Exception:
            return {"ok": False, "error": "PNG constant not available in abaqusConstants."}

    saved_png_opts = None
    width = req.get("width")
    height = req.get("height")
    png_opts = getattr(session_obj, "pngOptions", None)
    if png_opts is not None and width and height:
        try:
            w = max(200, min(int(width), 4096))
            h = max(200, min(int(height), 4096))
            saved_png_opts = getattr(png_opts, "imageSize", None)
            png_opts.setValues(imageSize=(w, h))
        except Exception:
            saved_png_opts = None

    actual_path = None
    try:
        session_obj.printToFile(fileName=base_no_ext, format=png_const, canvasObjects=(vp,))
        for candidate in (base_no_ext + ".png", base_no_ext):
            if os.path.isfile(candidate):
                actual_path = candidate
                break
        if actual_path is None:
            return {"ok": False, "error": "Abaqus printToFile did not produce a PNG file."}

        size = os.path.getsize(actual_path)
        if size > MAX_SCREENSHOT_BYTES:
            return {
                "ok": False,
                "error": "Screenshot size (%d bytes) exceeds %d-byte limit." % (size, MAX_SCREENSHOT_BYTES),
                "path": actual_path if keep_file else None,
            }

        with open(actual_path, "rb") as f:
            raw = f.read()

        return {
            "ok": True,
            "viewport": vp_name,
            "mime_type": "image/png",
            "size_bytes": len(raw),
            "path": actual_path if keep_file else None,
            "image_base64": base64.b64encode(raw).decode("ascii"),
        }
    finally:
        if png_opts is not None and saved_png_opts is not None:
            try:
                png_opts.setValues(imageSize=saved_png_opts)
            except Exception:
                pass
        if not keep_file and actual_path and os.path.exists(actual_path):
            try:
                os.remove(actual_path)
            except Exception:
                pass


def _tail_text(path, max_lines=40, max_bytes=65536):
    if not os.path.isfile(path):
        return None
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            raw = f.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        return lines[-max_lines:]
    except Exception as exc:
        return ["<failed to read %s: %s>" % (path, exc)]


def _extract_diagnostics(path, max_items=30):
    """Extract ***ERROR and ***WARNING blocks from Abaqus .dat / .msg files."""
    if not os.path.isfile(path):
        return []
    hits = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if s.startswith("***ERROR") or s.startswith("***WARNING"):
                    hits.append(s)
                    if len(hits) >= max_items:
                        break
    except Exception:
        pass
    return hits


def _collect_job_status(ns, req):
    mdb_obj = ns.get("mdb")
    cwd = os.getcwd()
    raw_tail = req.get("tail_lines")
    tail_lines = max(1, min(40 if raw_tail is None else int(raw_tail), 200))
    job_name = req.get("job_name")
    if job_name is not None and not _is_safe_job_name(job_name):
        return {
            "ok": False,
            "error": "Invalid job_name: must not contain path separators or '..'.",
        }

    jobs_summary = {}
    if mdb_obj is not None:
        try:
            for name in mdb_obj.jobs.keys():
                j = mdb_obj.jobs[name]
                entry = {"status": None, "messages": []}
                try:
                    entry["status"] = str(j.status)
                except Exception as exc:
                    entry["status_error"] = str(exc)
                try:
                    msgs = getattr(j, "messages", [])
                    entry["messages"] = [repr(m) for m in msgs[-10:]]
                except Exception:
                    pass
                jobs_summary[name] = entry
        except Exception as exc:
            return {"ok": False, "error": "Failed to inspect mdb.jobs: %s" % exc}

    result = {
        "ok": True,
        "cwd": cwd,
        "jobs": jobs_summary,
    }

    if job_name:
        files_info = {}
        for ext in (".sta", ".msg", ".dat"):
            fpath = os.path.join(cwd, job_name + ext)
            if os.path.isfile(fpath):
                files_info[ext] = {
                    "path": fpath,
                    "size_bytes": os.path.getsize(fpath),
                    "tail": _tail_text(fpath, max_lines=tail_lines),
                }
                if ext in (".msg", ".dat"):
                    files_info[ext]["diagnostics"] = _extract_diagnostics(fpath)
        result["job_name"] = job_name
        result["in_mdb"] = job_name in jobs_summary
        result["files"] = files_info

    return result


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
        elif action == "screenshot":
            ns = _init_namespace(force_reset=False)
            shot = _capture_screenshot(ns, req, os.path.dirname(os.path.abspath(resp_file)))
            response.update(shot)
        elif action == "job_status":
            ns = _init_namespace(force_reset=False)
            jstat = _collect_job_status(ns, req)
            response.update(jstat)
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
            response["stdout"] = _truncate_output(buf_out.getvalue())
            response["stderr"] = _truncate_output(buf_err.getvalue())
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
