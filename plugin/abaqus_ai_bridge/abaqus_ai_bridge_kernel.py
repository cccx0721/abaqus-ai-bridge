# -*- coding: utf-8 -*-
"""
Abaqus/CAE AI Bridge - Kernel Executor (runs inside ABQcaeK main thread).

Invoked by abaqus_ai_bridge_plugin.py via sendCommand(..., writeToReplay=False)
so every command runs safely on the Abaqus kernel main thread and immediately
refreshes the 3D Viewport and Model Tree upon completion.
"""

import base64
import contextlib
import io
import json
import math
import os
import shutil
import sys
import traceback
import uuid

_EXEC_NS = None
MAX_SCREENSHOT_BYTES = 15 * 1024 * 1024   # 15 MB IPC base64 safety limit
MAX_OUTPUT_CHARS = 256 * 1024             # 256 KB stdout/stderr cap
MAX_JSON_DEPTH = 64                       # Max recursion depth for _result sanitization
MAX_NUMPY_ELEMENTS = 10000                # Max ndarray elements to auto-convert to list
MAX_DIAG_SCAN_BYTES = 2 * 1024 * 1024     # Scan up to 2 MB head + 2 MB tail on huge log files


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


def _safe_repr(obj):
    try:
        return repr(obj)
    except BaseException as exc:
        return "<unrepresentable %s: %s>" % (type(obj).__name__, exc)


def _make_json_safe(obj, _seen=None, _depth=0):
    """
    Recursively convert arbitrary Python / Abaqus / NumPy objects into strict
    RFC 8259 JSON-compatible values (handling tuple dict keys, circular refs,
    NaN/Infinity floats, SymbolicConstants, and destroyed C objects).
    """
    if obj is None:
        return None
    t = type(obj)
    if t is bool:
        return obj
    if t is int:
        return obj
    if t is str:
        return obj
    if t is float:
        if math.isnan(obj):
            return "NaN"
        if math.isinf(obj):
            return "Infinity" if obj > 0 else "-Infinity"
        return obj

    # Handle subclasses of primitives (e.g. Abaqus SymbolicConstant, IntEnum, np.float64)
    if isinstance(obj, bool):
        return bool(obj)
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, float):
        val = float(obj)
        if math.isnan(val):
            return "NaN"
        if math.isinf(val):
            return "Infinity" if val > 0 else "-Infinity"
        return val
    if isinstance(obj, str):
        return str(obj)
    if isinstance(obj, (bytes, bytearray)):
        return bytes(obj).decode("utf-8", errors="replace")

    if _depth >= MAX_JSON_DEPTH:
        return "<max_depth_exceeded>"

    # Convert NumPy scalars and small arrays cleanly without hard-depending on numpy
    mod_name = getattr(t, "__module__", "") or ""
    if mod_name.startswith("numpy") and hasattr(obj, "tolist"):
        try:
            size = int(getattr(obj, "size", 1))
            if size <= MAX_NUMPY_ELEMENTS:
                return _make_json_safe(obj.tolist(), _seen, _depth + 1)
        except Exception:
            pass
        return _safe_repr(obj)

    if _seen is None:
        _seen = set()

    if isinstance(obj, dict):
        oid = id(obj)
        if oid in _seen:
            return "<circular_reference>"
        _seen.add(oid)
        try:
            out = {}
            for k, v in obj.items():
                if type(k) is str:
                    sk = k
                elif isinstance(k, str):
                    sk = str(k)
                elif k is None or isinstance(k, (bool, int)):
                    sk = str(k)
                elif isinstance(k, float):
                    fv = float(k)
                    if math.isnan(fv):
                        sk = "NaN"
                    elif math.isinf(fv):
                        sk = "Infinity" if fv > 0 else "-Infinity"
                    else:
                        sk = str(fv)
                else:
                    sk = _safe_repr(k)
                out[sk] = _make_json_safe(v, _seen, _depth + 1)
            return out
        finally:
            _seen.discard(oid)

    if isinstance(obj, (list, tuple, set, frozenset)):
        oid = id(obj)
        if oid in _seen:
            return "<circular_reference>"
        _seen.add(oid)
        try:
            return [_make_json_safe(item, _seen, _depth + 1) for item in obj]
        finally:
            _seen.discard(oid)

    return _safe_repr(obj)


def _wrap_mdb_replacer(fn, ns):
    """
    Wrap Abaqus functions that replace the active Mdb C-object (Mdb, openMdb,
    compressMdb, upgradeMdb) so `mdb` and `session` inside `_EXEC_NS` update
    immediately on the very next line of the same script.
    """
    def _wrapped(*args, **kwargs):
        res = fn(*args, **kwargs)
        try:
            import abaqus as _abq
            ns["mdb"] = _abq.mdb
            ns["session"] = _abq.session
        except Exception:
            pass
        return res

    try:
        _wrapped.__name__ = getattr(fn, "__name__", "mdb_op")
        _wrapped.__doc__ = getattr(fn, "__doc__", None)
    except Exception:
        pass
    return _wrapped


def _init_namespace(force_reset=False):
    global _EXEC_NS
    if _EXEC_NS is None or force_reset:
        ns = {"__name__": "__abaqus_ai_bridge__"}
        # Mirror Abaqus/CAE standard startup order:
        #   1) from abaqus import *
        #   2) from abaqusConstants import *
        #   3) from caeModules import *
        try:
            import abaqus
            ns["abaqus"] = abaqus
            for k, v in vars(abaqus).items():
                if not k.startswith("_"):
                    ns[k] = v
        except Exception:
            pass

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
            for k, v in vars(caeModules).items():
                if not k.startswith("_"):
                    ns[k] = v
        except Exception:
            pass

        _EXEC_NS = ns

    # Always refresh live mdb, session, and Mdb-replacing entrypoints
    # (handles GUI File -> New / Open as well as in-script Mdb() / openMdb()).
    try:
        import abaqus
        _EXEC_NS["abaqus"] = abaqus
        if hasattr(abaqus, "mdb"):
            _EXEC_NS["mdb"] = abaqus.mdb
        if hasattr(abaqus, "session"):
            _EXEC_NS["session"] = abaqus.session
        for fn_name in ("Mdb", "openMdb", "compressMdb", "upgradeMdb"):
            fn = getattr(abaqus, fn_name, None)
            if callable(fn):
                _EXEC_NS[fn_name] = _wrap_mdb_replacer(fn, _EXEC_NS)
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
                info["displayed_object"] = _safe_repr(disp) if disp is not None else None
        except Exception:
            pass

    return info


def _resolve_image_size(vp, raw_width, raw_height):
    """Resolve optional width and/or height (preserving viewport aspect ratio if one is omitted)."""
    if raw_width is None and raw_height is None:
        return None
    w = int(raw_width) if raw_width is not None else None
    h = int(raw_height) if raw_height is not None else None
    if (w is not None and w <= 0) or (h is not None and h <= 0):
        raise ValueError("Screenshot width and height must be positive integers.")

    if w is None or h is None:
        vp_w = getattr(vp, "currentWidth", None) or getattr(vp, "width", None) or 16.0
        vp_h = getattr(vp, "currentHeight", None) or getattr(vp, "height", None) or 9.0
        try:
            aspect = float(vp_w) / float(vp_h) if float(vp_h) > 0 else (16.0 / 9.0)
        except Exception:
            aspect = 16.0 / 9.0
        if aspect <= 0:
            aspect = 16.0 / 9.0
        if w is not None and h is None:
            h = int(round(w / aspect))
        elif h is not None and w is None:
            w = int(round(h * aspect))

    return (max(200, min(w, 4096)), max(200, min(h, 4096)))


def _capture_screenshot(ns, req, ipc_dir):
    session_obj = ns.get("session")
    if session_obj is None:
        return {"ok": False, "error": "Abaqus session object is not available."}

    vp_name = req.get("viewport") or getattr(session_obj, "currentViewportName", None)
    if not vp_name or vp_name not in session_obj.viewports:
        return {"ok": False, "error": "Viewport not found: %r" % (vp_name,)}
    vp = session_obj.viewports[vp_name]

    output_path = req.get("output_path")
    keep_file = bool(output_path)
    final_out = None
    if keep_file:
        abs_out = os.path.abspath(output_path)
        if os.path.isdir(abs_out):
            return {
                "ok": False,
                "error": "output_path must be a file path, not an existing directory: %s" % abs_out,
            }
        parent = os.path.dirname(abs_out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        final_out = abs_out if abs_out.lower().endswith(".png") else (abs_out + ".png")

    try:
        target_size = _resolve_image_size(vp, req.get("width"), req.get("height"))
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": "Invalid screenshot dimensions: %s" % exc}

    if req.get("fit_view"):
        try:
            vp.view.fitView()
        except Exception:
            pass

    png_const = ns.get("PNG")
    if png_const is None:
        try:
            from abaqusConstants import PNG as png_const
        except Exception:
            return {"ok": False, "error": "PNG constant not available in abaqusConstants."}

    os.makedirs(ipc_dir, exist_ok=True)
    # Always capture to a brand-new unique file first so a silent printToFile failure
    # (e.g. minimized OpenGL canvas) can never falsely return a stale pre-existing PNG.
    tmp_base = os.path.join(ipc_dir, "shot_%d_%s" % (os.getpid(), uuid.uuid4().hex))

    saved_png_opts = None
    png_opts = getattr(session_obj, "pngOptions", None)
    if png_opts is not None and target_size is not None:
        try:
            saved_png_opts = getattr(png_opts, "imageSize", None)
            png_opts.setValues(imageSize=target_size)
        except Exception:
            saved_png_opts = None

    tmp_actual = None
    try:
        session_obj.printToFile(fileName=tmp_base, format=png_const, canvasObjects=(vp,))
        for candidate in (tmp_base + ".png", tmp_base):
            if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
                tmp_actual = candidate
                break
        if tmp_actual is None:
            return {
                "ok": False,
                "error": (
                    "Abaqus printToFile did not produce a non-empty PNG file "
                    "(ensure the Abaqus/CAE window is not minimized)."
                ),
            }

        saved_path = None
        if keep_file and final_out:
            dest_tmp = "%s.%s.tmp" % (final_out, uuid.uuid4().hex[:8])
            try:
                shutil.copyfile(tmp_actual, dest_tmp)
                os.replace(dest_tmp, final_out)
                saved_path = final_out
            finally:
                if os.path.exists(dest_tmp):
                    try:
                        os.remove(dest_tmp)
                    except Exception:
                        pass

        size = os.path.getsize(tmp_actual)
        if size > MAX_SCREENSHOT_BYTES:
            return {
                "ok": False,
                "error": "Screenshot size (%d bytes) exceeds %d-byte limit." % (size, MAX_SCREENSHOT_BYTES),
                "path": saved_path,
            }

        with open(tmp_actual, "rb") as f:
            raw = f.read()

        return {
            "ok": True,
            "viewport": vp_name,
            "mime_type": "image/png",
            "size_bytes": len(raw),
            "path": saved_path,
            "image_base64": base64.b64encode(raw).decode("ascii"),
        }
    finally:
        if png_opts is not None and saved_png_opts is not None:
            try:
                png_opts.setValues(imageSize=saved_png_opts)
            except Exception:
                pass
        for candidate in (tmp_actual, tmp_base + ".png", tmp_base):
            if candidate and os.path.exists(candidate):
                try:
                    os.remove(candidate)
                except Exception:
                    pass


def _decode_log_bytes(raw, drop_partial_first_line=False):
    if drop_partial_first_line:
        nl = raw.find(b"\n")
        if 0 <= nl < 512:
            raw = raw[nl + 1:]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("gb18030")
        except Exception:
            return raw.decode("utf-8", errors="replace")


def _tail_text(path, max_lines=40, max_bytes=65536):
    if not os.path.isfile(path):
        return None
    try:
        size = os.path.getsize(path)
        truncated = size > max_bytes
        with open(path, "rb") as f:
            if truncated:
                f.seek(size - max_bytes)
            raw = f.read()
        text = _decode_log_bytes(raw, drop_partial_first_line=truncated)
        lines = text.splitlines()
        return lines[-max_lines:]
    except Exception as exc:
        return ["<failed to read %s: %s>" % (path, exc)]


def _is_diagnostic_header(stripped_line):
    return (
        stripped_line.startswith("***ERROR")
        or stripped_line.startswith("***WARNING")
        or stripped_line.startswith("Abaqus Error:")
        or stripped_line.startswith("Abaqus/Standard Analysis exited with an error")
        or stripped_line.startswith("Abaqus/Explicit Analysis exited with an error")
    )


def _scan_lines_for_diagnostics(lines, hits, max_items, max_cont_lines=4):
    i = 0
    n = len(lines)
    while i < n and len(hits) < max_items:
        s = lines[i].strip()
        if _is_diagnostic_header(s):
            block = [s]
            j = i + 1
            while j < n and (j - i) <= max_cont_lines:
                nxt_raw = lines[j]
                nxt = nxt_raw.strip()
                if not nxt or _is_diagnostic_header(nxt) or nxt.startswith("***") or nxt.startswith("---"):
                    break
                block.append(nxt)
                j += 1
            hits.append("\n  ".join(block))
            i = j
        else:
            i += 1


def _extract_diagnostics(path, max_items=30, max_scan_bytes=MAX_DIAG_SCAN_BYTES):
    """
    Extract multi-line ***ERROR / ***WARNING / Abaqus Error blocks from .log,
    .dat, and .msg files while bounding total disk read on huge solver files.
    """
    if not os.path.isfile(path):
        return []
    hits = []
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size <= max_scan_bytes * 2:
                text = _decode_log_bytes(f.read(), drop_partial_first_line=False)
                _scan_lines_for_diagnostics(text.splitlines(), hits, max_items)
            else:
                head_raw = f.read(max_scan_bytes)
                head_text = _decode_log_bytes(head_raw, drop_partial_first_line=False)
                _scan_lines_for_diagnostics(head_text.splitlines(), hits, max_items)
                if len(hits) < max_items:
                    f.seek(size - max_scan_bytes)
                    tail_raw = f.read(max_scan_bytes)
                    tail_text = _decode_log_bytes(tail_raw, drop_partial_first_line=True)
                    tail_hits = []
                    _scan_lines_for_diagnostics(tail_text.splitlines(), tail_hits, max_items)
                    existing = set(hits)
                    for item in tail_hits:
                        if item not in existing and len(hits) < max_items:
                            hits.append(item)
                            existing.add(item)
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
                    entry["messages"] = [_safe_repr(m) for m in msgs[-10:]]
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
        for ext in (".log", ".sta", ".msg", ".dat"):
            fpath = os.path.join(cwd, job_name + ext)
            if os.path.isfile(fpath):
                files_info[ext] = {
                    "path": fpath,
                    "size_bytes": os.path.getsize(fpath),
                    "tail": _tail_text(fpath, max_lines=tail_lines),
                }
                if ext in (".log", ".msg", ".dat"):
                    files_info[ext]["diagnostics"] = _extract_diagnostics(fpath)
        result["job_name"] = job_name
        result["in_mdb"] = job_name in jobs_summary
        result["files"] = files_info

    return result


def _write_atomic_json(path, payload):
    safe_payload = _make_json_safe(payload)
    tmp_path = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(safe_payload, f, ensure_ascii=False, allow_nan=False)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def _write_guaranteed_response(resp_file, response):
    """Ensure resp_file is ALWAYS created on disk so the GUI bridge never hangs."""
    try:
        _write_atomic_json(resp_file, response)
    except BaseException as exc:
        fallback = {
            "ok": False,
            "stdout": str(response.get("stdout", ""))[:MAX_OUTPUT_CHARS],
            "stderr": str(response.get("stderr", ""))[:MAX_OUTPUT_CHARS],
            "result": None,
            "error": "Failed to serialize kernel response: %s: %s" % (type(exc).__name__, exc),
        }
        tmp_path = "%s.fallback.tmp" % resp_file
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(fallback, f, ensure_ascii=True, allow_nan=False)
            os.replace(tmp_path, resp_file)
        except BaseException:
            try:
                with open(resp_file, "w", encoding="utf-8") as f:
                    f.write('{"ok":false,"stdout":"","stderr":"","result":null,"error":"Fatal IPC write error"}')
            except BaseException:
                pass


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
                response["result"] = _make_json_safe(val)
            except SystemExit as exc:
                # Prevent user/AI scripts calling sys.exit() from killing ABQcaeK.exe
                response["ok"] = False
                response["error"] = "SystemExit intercepted (kernel kept alive): code=%r" % (exc.code,)
            except KeyboardInterrupt:
                response["ok"] = False
                response["error"] = "KeyboardInterrupt: execution interrupted in Abaqus/CAE."
            except Exception:
                response["ok"] = False
                response["error"] = traceback.format_exc()
            response["stdout"] = _truncate_output(buf_out.getvalue())
            response["stderr"] = _truncate_output(buf_err.getvalue())
        else:
            response["error"] = "Unknown action: %s" % action
    except KeyboardInterrupt:
        response["ok"] = False
        response["error"] = "KeyboardInterrupt: request interrupted in Abaqus/CAE."
    except Exception:
        response["ok"] = False
        response["error"] = traceback.format_exc()
    finally:
        _write_guaranteed_response(resp_file, response)
