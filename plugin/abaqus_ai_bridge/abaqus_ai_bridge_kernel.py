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
import time
import traceback
import uuid

_EXEC_NS = None
MAX_SCREENSHOT_BYTES = 15 * 1024 * 1024   # 15 MB IPC base64 safety limit
MAX_OUTPUT_CHARS = 256 * 1024             # 256 KB stdout/stderr cap
MAX_JSON_DEPTH = 64                       # Max recursion depth for _result sanitization
MAX_NUMPY_ELEMENTS = 10000                # Max ndarray elements to auto-convert to list
MAX_DIAG_SCAN_BYTES = 2 * 1024 * 1024     # Scan up to 2 MB head + 2 MB tail on huge log files
DEFAULT_MAX_CHECKPOINTS = 5               # Default rolling .cae snapshots kept on disk
STALE_WORKING_CAE_SEC = 86400             # Clean dead-PID staging .cae files older than 24h

STATE_DIR = os.path.join(os.path.expanduser("~"), ".abaqus_ai_bridge")
CHECKPOINTS_DIR = os.path.join(STATE_DIR, "checkpoints")


def _truncate_output(text):
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    omitted = len(text) - MAX_OUTPUT_CHARS
    return text[:MAX_OUTPUT_CHARS] + ("\n...[truncated %d chars]" % omitted)


def _is_safe_identifier(name):
    if not isinstance(name, str) or not name or len(name) > 200:
        return False
    if any(ch in name for ch in ("/", "\\", ":", "\x00")) or ".." in name:
        return False
    return os.path.basename(name) == name


_is_safe_job_name = _is_safe_identifier


def _safe_repr(obj):
    try:
        return repr(obj)
    except BaseException as exc:
        return "<unrepresentable %s: %s>" % (type(obj).__name__, exc)


def _disabled_input(prompt=""):
    raise EOFError(
        "Interactive input() is disabled in Abaqus AI Bridge to prevent freezing the Abaqus kernel."
    )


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


def _make_mdb_sync_wrapper(fn):
    """
    Idempotently wrap Abaqus functions that replace the active Mdb C-object
    (Mdb, openMdb, compressMdb, upgradeMdb). Installed on the `abaqus` module
    itself as well as `_EXEC_NS`, so even scripts starting with
    `from abaqus import *` keep `_EXEC_NS['mdb']` synchronized mid-script.
    """
    if getattr(fn, "_abaqus_bridge_wrapped", False):
        return fn

    def _wrapped(*args, **kwargs):
        res = fn(*args, **kwargs)
        try:
            import abaqus as _abq
            if _EXEC_NS is not None:
                if hasattr(_abq, "mdb"):
                    _EXEC_NS["mdb"] = _abq.mdb
                if hasattr(_abq, "session"):
                    _EXEC_NS["session"] = _abq.session
        except Exception:
            pass
        return res

    try:
        _wrapped.__name__ = getattr(fn, "__name__", "mdb_op")
        _wrapped.__doc__ = getattr(fn, "__doc__", None)
    except Exception:
        pass
    _wrapped._abaqus_bridge_wrapped = True
    _wrapped._abaqus_bridge_orig = fn
    return _wrapped


def _install_abaqus_mdb_hooks(abq_mod):
    for fn_name in ("Mdb", "openMdb", "compressMdb", "upgradeMdb"):
        fn = getattr(abq_mod, fn_name, None)
        if callable(fn) and not getattr(fn, "_abaqus_bridge_wrapped", False):
            wrapped = _make_mdb_sync_wrapper(fn)
            try:
                setattr(abq_mod, fn_name, wrapped)
            except Exception:
                pass


def _init_namespace(force_reset=False):
    global _EXEC_NS
    try:
        import abaqus as _abq_pre
        _install_abaqus_mdb_hooks(_abq_pre)
    except Exception:
        pass

    if _EXEC_NS is None or force_reset:
        ns = {
            "__name__": "__abaqus_ai_bridge__",
            "input": _disabled_input,
        }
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
    try:
        import abaqus
        _install_abaqus_mdb_hooks(abaqus)
        _EXEC_NS["abaqus"] = abaqus
        if hasattr(abaqus, "mdb"):
            _EXEC_NS["mdb"] = abaqus.mdb
        if hasattr(abaqus, "session"):
            _EXEC_NS["session"] = abaqus.session
        for fn_name in ("Mdb", "openMdb", "compressMdb", "upgradeMdb"):
            fn = getattr(abaqus, fn_name, None)
            if callable(fn):
                _EXEC_NS[fn_name] = _make_mdb_sync_wrapper(fn)
    except Exception:
        pass

    _EXEC_NS["input"] = _disabled_input
    return _EXEC_NS


def _summarize_models(mdb_obj):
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
    return models_summary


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
            info["models"] = _summarize_models(mdb_obj)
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


# ---------------------------------------------------------------------------
# Checkpoint & Rollback ("一键后悔药" / Rolling .cae Snapshot Time-Machine)
# ---------------------------------------------------------------------------

def _is_user_cae_path(path_name):
    """Return True if path_name is a real user .cae path outside CHECKPOINTS_DIR."""
    if not path_name or not isinstance(path_name, str) or path_name == "<unnamed>":
        return False
    try:
        norm_p = os.path.normcase(os.path.abspath(path_name))
        norm_ckpt = os.path.normcase(os.path.abspath(CHECKPOINTS_DIR))
        if norm_p == norm_ckpt or norm_p.startswith(norm_ckpt + os.sep):
            return False
        return True
    except Exception:
        return False


def _find_active_mdb_processes(mdb_obj):
    """Check mdb for running jobs/processes that would be disrupted by saveAs/openMdb."""
    busy = []
    if mdb_obj is None:
        return busy
    active_states = {"SUBMITTED", "RUNNING", "CHECK_SUBMITTED", "CHECK_RUNNING"}
    for attr, kind in (
        ("jobs", "job"),
        ("optimizationProcesses", "optimization"),
        ("coexecutions", "coexecution"),
        ("adaptivityProcesses", "adaptivity"),
    ):
        coll = getattr(mdb_obj, attr, None)
        if coll is None:
            continue
        try:
            for key in list(coll.keys()):
                st = str(getattr(coll[key], "status", ""))
                if st in active_states:
                    busy.append("%s '%s' (%s)" % (kind, key, st))
        except Exception:
            pass
    return busy


def _capture_viewport_state(ns):
    """Record which Part or RootAssembly is currently shown in the active viewport."""
    mdb_obj = ns.get("mdb")
    session_obj = ns.get("session")
    if mdb_obj is None or session_obj is None:
        return None
    try:
        vp_name = getattr(session_obj, "currentViewportName", None)
        if not vp_name or vp_name not in session_obj.viewports:
            return None
        disp = session_obj.viewports[vp_name].displayedObject
        if disp is None:
            return {"kind": "none"}
        for mname in mdb_obj.models.keys():
            m = mdb_obj.models[mname]
            if hasattr(m, "rootAssembly") and disp == m.rootAssembly:
                return {"kind": "assembly", "model": mname}
            for pname in m.parts.keys():
                if disp == m.parts[pname]:
                    return {"kind": "part", "model": mname, "part": pname}
    except Exception:
        pass
    return None


def _restore_viewport_state(ns, vp_state):
    """Restore the 3D viewport display object after openMdb rollback so user sees geometry immediately."""
    mdb_obj = ns.get("mdb")
    session_obj = ns.get("session")
    if mdb_obj is None or session_obj is None:
        return None
    try:
        vp_name = getattr(session_obj, "currentViewportName", None)
        if not vp_name or vp_name not in session_obj.viewports:
            return None
        vp = session_obj.viewports[vp_name]
        target = None

        if isinstance(vp_state, dict):
            kind = vp_state.get("kind")
            mname = vp_state.get("model")
            if kind == "none":
                vp.setValues(displayedObject=None)
                return "None"
            if mname and mname in mdb_obj.models:
                m = mdb_obj.models[mname]
                if kind == "assembly" and hasattr(m, "rootAssembly"):
                    target = m.rootAssembly
                elif kind == "part":
                    pname = vp_state.get("part")
                    if pname and pname in m.parts:
                        target = m.parts[pname]

        # Sensible fallback if prior target wasn't recorded: show assembly instances or first part
        if target is None:
            for mname in mdb_obj.models.keys():
                m = mdb_obj.models[mname]
                if hasattr(m, "rootAssembly") and len(m.rootAssembly.instances) > 0:
                    target = m.rootAssembly
                    break
                if len(m.parts) > 0:
                    first_part = list(m.parts.keys())[0]
                    target = m.parts[first_part]
                    break

        vp.setValues(displayedObject=target)
        if target is not None:
            try:
                vp.view.fitView()
            except Exception:
                pass
        return _safe_repr(target) if target is not None else "None"
    except Exception:
        return None


def _list_checkpoint_records():
    """Return valid checkpoint metadata dicts sorted newest-first."""
    if not os.path.isdir(CHECKPOINTS_DIR):
        return []
    records = []
    for name in os.listdir(CHECKPOINTS_DIR):
        if not (name.startswith("ckpt_") and name.endswith(".json")):
            continue
        meta_path = os.path.join(CHECKPOINTS_DIR, name)
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            cae_path = meta.get("cae_path") or os.path.join(CHECKPOINTS_DIR, meta["id"] + ".cae")
            if not os.path.isfile(cae_path):
                try:
                    os.remove(meta_path)
                except Exception:
                    pass
                continue
            meta["cae_path"] = cae_path
            meta["size_bytes"] = os.path.getsize(cae_path)
            records.append(meta)
        except Exception:
            continue
    records.sort(key=lambda r: (r.get("timestamp", 0.0), r.get("id", "")), reverse=True)
    return records


def _remove_checkpoint_files(ckpt_id):
    removed = False
    for ext in (".cae", ".jnl", ".json", ".rec", ".lck"):
        p = os.path.join(CHECKPOINTS_DIR, ckpt_id + ext)
        if os.path.exists(p):
            try:
                os.remove(p)
                if ext in (".cae", ".json"):
                    removed = True
            except Exception:
                pass
    return removed


def _prune_checkpoints(max_keep):
    keep = max(1, min(int(max_keep), 50))
    my_pid = os.getpid()
    records = _list_checkpoint_records()
    own_records = [r for r in records if r.get("kernel_pid") == my_pid]
    other_records = [r for r in records if r.get("kernel_pid") != my_pid]

    pruned_ids = []
    # Prune current session's checkpoints beyond `keep`
    for stale in own_records[keep:]:
        cid = stale.get("id")
        if cid and _remove_checkpoint_files(cid):
            pruned_ids.append(cid)

    # Cap historical/other-session checkpoints so total disk usage stays bounded
    global_other_cap = max(keep * 2, 10)
    for stale in other_records[global_other_cap:]:
        cid = stale.get("id")
        if cid and _remove_checkpoint_files(cid):
            pruned_ids.append(cid)

    # Also clean stale _working_session_<dead_pid>.* older than 24h
    if os.path.isdir(CHECKPOINTS_DIR):
        now = time.time()
        my_prefix = "_working_session_%d." % my_pid
        for name in os.listdir(CHECKPOINTS_DIR):
            if name.startswith("_working_session_") and not name.startswith(my_prefix):
                fpath = os.path.join(CHECKPOINTS_DIR, name)
                try:
                    if (now - os.path.getmtime(fpath)) > STALE_WORKING_CAE_SEC:
                        os.remove(fpath)
                except Exception:
                    pass
    return pruned_ids


def _create_checkpoint(ns, req):
    mdb_obj = ns.get("mdb")
    if mdb_obj is None or not hasattr(mdb_obj, "saveAs"):
        return {"ok": False, "error": "Abaqus mdb object is not available."}

    force = bool(req.get("force") or False)
    if not force:
        busy = _find_active_mdb_processes(mdb_obj)
        if busy:
            return {
                "ok": False,
                "error": (
                    "Cannot create checkpoint while analysis is running: %s. "
                    "Wait for completion or pass force=True." % ", ".join(busy)
                ),
            }

    raw_label = req.get("label")
    if raw_label is not None and not isinstance(raw_label, str):
        return {"ok": False, "error": "'label' must be a string."}
    label = (raw_label or "").strip()[:120] or "manual_checkpoint"

    raw_keep = req.get("max_keep")
    if isinstance(raw_keep, bool):
        return {"ok": False, "error": "'max_keep' must be an integer, not a boolean."}
    try:
        max_keep = DEFAULT_MAX_CHECKPOINTS if raw_keep is None else max(1, min(int(raw_keep), 50))
    except (TypeError, ValueError):
        return {"ok": False, "error": "'max_keep' must be an integer."}

    os.makedirs(CHECKPOINTS_DIR, exist_ok=True)
    cur_path = getattr(mdb_obj, "pathName", None) or "<unnamed>"
    is_user_path = _is_user_cae_path(cur_path)
    orig_mdb_path = os.path.abspath(cur_path) if is_user_path else "<unnamed>"
    vp_state = _capture_viewport_state(ns)
    models_summary = {}
    try:
        models_summary = _summarize_models(mdb_obj)
    except Exception:
        pass

    now_ts = time.time()
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now_ts))
    ckpt_id = "ckpt_%s_%s" % (stamp, uuid.uuid4().hex[:6])
    ckpt_base = os.path.join(CHECKPOINTS_DIR, ckpt_id)
    ckpt_cae = ckpt_base + ".cae"
    working_base = os.path.join(CHECKPOINTS_DIR, "_working_session_%d" % os.getpid())

    try:
        # 1. Save immutable snapshot to ckpt_base (.cae)
        mdb_obj.saveAs(pathName=ckpt_base)
        if not os.path.isfile(ckpt_cae) and os.path.isfile(ckpt_base):
            os.replace(ckpt_base, ckpt_cae)
        if not os.path.isfile(ckpt_cae):
            return {"ok": False, "error": "mdb.saveAs did not produce checkpoint file: %s" % ckpt_cae}

        # 2. Immediately switch active mdb away from ckpt_cae so ckpt_cae is unlocked,
        #    never mutated by future edits or Ctrl+S, and user's original .cae path is preserved.
        if is_user_path:
            try:
                mdb_obj.saveAs(pathName=orig_mdb_path)
            except Exception:
                # Fallback if original user path is temporarily read-only/locked: still unlock ckpt_cae!
                mdb_obj.saveAs(pathName=working_base)
        else:
            mdb_obj.saveAs(pathName=working_base)

        # Remove sidecar .jnl next to immutable ckpt_cae
        if os.path.exists(ckpt_base + ".jnl"):
            try:
                os.remove(ckpt_base + ".jnl")
            except Exception:
                pass
    except Exception as exc:
        _remove_checkpoint_files(ckpt_id)
        return {"ok": False, "error": "Failed to save checkpoint: %s" % exc}

    meta = {
        "id": ckpt_id,
        "label": label,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts)),
        "timestamp": now_ts,
        "cae_path": ckpt_cae,
        "size_bytes": os.path.getsize(ckpt_cae),
        "orig_mdb_path": orig_mdb_path,
        "kernel_pid": os.getpid(),
        "models": models_summary,
        "viewport_state": vp_state,
    }
    _write_atomic_json(os.path.join(CHECKPOINTS_DIR, ckpt_id + ".json"), meta)
    pruned = _prune_checkpoints(max_keep)

    return {
        "ok": True,
        "checkpoint": meta,
        "pruned_ids": pruned,
        "total_checkpoints": len(_list_checkpoint_records()),
    }


def _handle_checkpoint_action(ns, req):
    raw_action = req.get("checkpoint_action") or req.get("op") or "create"
    if not isinstance(raw_action, str):
        return {"ok": False, "error": "checkpoint_action must be a string."}
    op = raw_action.strip().lower()

    if op == "create":
        return _create_checkpoint(ns, req)

    if op == "list":
        records = _list_checkpoint_records()
        total_bytes = sum(r.get("size_bytes", 0) for r in records)
        return {
            "ok": True,
            "checkpoints": records,
            "count": len(records),
            "total_size_bytes": total_bytes,
        }

    if op == "delete":
        target_id = req.get("checkpoint_id")
        if not isinstance(target_id, str) or not target_id.strip():
            return {"ok": False, "error": "'checkpoint_id' (or 'all') is required for delete."}
        target_id = target_id.strip()
        if target_id.lower() == "all":
            records = _list_checkpoint_records()
            deleted = []
            for r in records:
                cid = r.get("id")
                if cid and _remove_checkpoint_files(cid):
                    deleted.append(cid)
            return {"ok": True, "deleted_ids": deleted, "remaining": 0}

        if not _is_safe_identifier(target_id) or not target_id.startswith("ckpt_"):
            return {"ok": False, "error": "Invalid checkpoint_id: %r" % (target_id,)}
        removed = _remove_checkpoint_files(target_id)
        if not removed:
            return {"ok": False, "error": "Checkpoint not found: %s" % target_id}
        return {
            "ok": True,
            "deleted_ids": [target_id],
            "remaining": len(_list_checkpoint_records()),
        }

    return {"ok": False, "error": "Unknown checkpoint action: %r (expected 'create', 'list', or 'delete')" % (op,)}


def _rollback_checkpoint(ns, req):
    mdb_obj = ns.get("mdb")
    open_mdb_fn = ns.get("openMdb")
    if not callable(open_mdb_fn):
        try:
            import abaqus as _abq
            open_mdb_fn = getattr(_abq, "openMdb", None)
        except Exception:
            open_mdb_fn = None
    if not callable(open_mdb_fn):
        return {"ok": False, "error": "Abaqus openMdb() function is not available."}

    force = bool(req.get("force") or False)
    if not force:
        busy = _find_active_mdb_processes(mdb_obj)
        if busy:
            return {
                "ok": False,
                "error": (
                    "Cannot roll back while analysis is running: %s. "
                    "Terminate or wait for the job, or pass force=True." % ", ".join(busy)
                ),
            }

    records = _list_checkpoint_records()
    if not records:
        return {
            "ok": False,
            "error": "No checkpoints available to roll back to. Create a checkpoint first.",
        }

    req_id = req.get("checkpoint_id")
    target_meta = None
    if req_id is None or (isinstance(req_id, str) and not req_id.strip()):
        # Prefer the most recent checkpoint created by THIS kernel session (multi-window safe),
        # falling back to global latest if recovering after an Abaqus restart/crash.
        my_pid = os.getpid()
        own_records = [r for r in records if r.get("kernel_pid") == my_pid]
        target_meta = own_records[0] if own_records else records[0]
    else:
        if not isinstance(req_id, str) or not _is_safe_identifier(req_id):
            return {"ok": False, "error": "Invalid checkpoint_id: %r" % (req_id,)}
        for r in records:
            if r.get("id") == req_id:
                target_meta = r
                break
        if target_meta is None:
            return {
                "ok": False,
                "error": "Checkpoint '%s' not found. Available: %s"
                % (req_id, [r.get("id") for r in records]),
            }

    ckpt_cae = target_meta["cae_path"]
    if not os.path.isfile(ckpt_cae):
        return {"ok": False, "error": "Checkpoint .cae file is missing on disk: %s" % ckpt_cae}

    # Copy immutable ckpt_cae into a working staging .cae before calling openMdb(),
    # so ckpt_cae remains 100% untouched and can be rolled back to again repeatedly!
    os.makedirs(CHECKPOINTS_DIR, exist_ok=True)
    working_base = os.path.join(CHECKPOINTS_DIR, "_working_session_%d" % os.getpid())
    working_cae = working_base + ".cae"
    staging_copy = os.path.join(
        CHECKPOINTS_DIR, "_rollback_stage_%d_%s.cae" % (os.getpid(), uuid.uuid4().hex[:6])
    )

    try:
        shutil.copyfile(ckpt_cae, staging_copy)
        open_mdb_fn(pathName=staging_copy)
        ns = _init_namespace(force_reset=False)
        live_mdb = ns.get("mdb")

        orig_path = target_meta.get("orig_mdb_path")
        raw_restore = req.get("restore_original_path")
        restore_orig = True if raw_restore is None else bool(raw_restore)
        if live_mdb is not None and hasattr(live_mdb, "saveAs"):
            if restore_orig and _is_user_cae_path(orig_path):
                try:
                    orig_parent = os.path.dirname(os.path.abspath(orig_path))
                    if orig_parent:
                        os.makedirs(orig_parent, exist_ok=True)
                    live_mdb.saveAs(pathName=orig_path)
                except Exception:
                    live_mdb.saveAs(pathName=working_base)
            else:
                live_mdb.saveAs(pathName=working_base)
    except Exception as exc:
        return {"ok": False, "error": "Failed to roll back checkpoint '%s': %s" % (target_meta.get("id"), exc)}
    finally:
        for ext in ("", ".jnl", ".lck"):
            p = (staging_copy[:-4] + ext) if ext else staging_copy
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

    displayed = _restore_viewport_state(ns, target_meta.get("viewport_state"))
    return {
        "ok": True,
        "restored_checkpoint": {
            "id": target_meta.get("id"),
            "label": target_meta.get("label"),
            "created_at": target_meta.get("created_at"),
            "orig_mdb_path": target_meta.get("orig_mdb_path"),
        },
        "displayed_object": displayed,
        "status": _collect_status(ns),
    }


# ---------------------------------------------------------------------------
# Screenshot & Job Monitoring
# ---------------------------------------------------------------------------

def _resolve_image_size(vp, raw_width, raw_height):
    """Resolve optional width and/or height (preserving viewport aspect ratio if one is omitted)."""
    if raw_width is None and raw_height is None:
        return None
    if isinstance(raw_width, bool) or isinstance(raw_height, bool):
        raise ValueError("Screenshot width and height must be integers, not booleans.")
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

    raw_vp = req.get("viewport")
    if raw_vp is not None and not isinstance(raw_vp, str):
        return {"ok": False, "error": "'viewport' must be a string."}
    vp_name = raw_vp or getattr(session_obj, "currentViewportName", None)
    if not vp_name or vp_name not in session_obj.viewports:
        return {"ok": False, "error": "Viewport not found: %r" % (vp_name,)}
    vp = session_obj.viewports[vp_name]

    output_path = req.get("output_path")
    if output_path is not None and not isinstance(output_path, str):
        return {"ok": False, "error": "'output_path' must be a string file path."}
    keep_file = bool(output_path and output_path.strip())
    final_out = None
    if keep_file:
        abs_out = os.path.abspath(output_path.strip())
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


def _format_job_message(m):
    """Extract real Abaqus JobMessage type & data instead of path repr `mdb.jobs[...].messages[i]`."""
    m_type = getattr(m, "type", None)
    m_data = getattr(m, "data", None)
    if m_type is not None or m_data is not None:
        return {
            "type": str(m_type) if m_type is not None else None,
            "data": _make_json_safe(m_data),
        }
    return _safe_repr(m)


def _collect_job_status(ns, req):
    mdb_obj = ns.get("mdb")
    raw_wdir = req.get("work_dir")
    if raw_wdir is not None:
        if not isinstance(raw_wdir, str) or not raw_wdir.strip():
            return {"ok": False, "error": "'work_dir' must be a non-empty directory path string."}
        search_dir = os.path.abspath(raw_wdir.strip())
    else:
        search_dir = os.getcwd()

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
                    entry["messages"] = [_format_job_message(m) for m in msgs[-10:]]
                except Exception:
                    pass
                jobs_summary[name] = entry
        except Exception as exc:
            return {"ok": False, "error": "Failed to inspect mdb.jobs: %s" % exc}

    result = {
        "ok": True,
        "cwd": search_dir,
        "jobs": jobs_summary,
    }

    if job_name:
        files_info = {}
        for ext in (".log", ".sta", ".msg", ".dat"):
            fpath = os.path.join(search_dir, job_name + ext)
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
    tmp_path = "%s.%d.%s.tmp" % (path, os.getpid(), uuid.uuid4().hex[:6])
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
        elif action == "checkpoint":
            ns = _init_namespace(force_reset=False)
            cres = _handle_checkpoint_action(ns, req)
            response.update(cres)
        elif action == "rollback":
            ns = _init_namespace(force_reset=False)
            rres = _rollback_checkpoint(ns, req)
            response.update(rres)
        elif action in ("exec", "eval"):
            code = req.get("code", "")
            ns = _init_namespace(force_reset=False)

            if req.get("checkpoint_before"):
                auto_ckpt = _create_checkpoint(
                    ns,
                    {
                        "label": req.get("checkpoint_label") or "auto_before_exec",
                        "max_keep": req.get("max_keep"),
                    },
                )
                if not auto_ckpt.get("ok"):
                    response["ok"] = False
                    response["error"] = "Pre-execution checkpoint failed: %s" % auto_ckpt.get("error")
                    response["checkpoint"] = auto_ckpt
                    return
                response["checkpoint"] = auto_ckpt.get("checkpoint")
                ns = _init_namespace(force_reset=False)

            ns.pop("_result", None)
            buf_out = io.StringIO()
            buf_err = io.StringIO()
            old_stdin = sys.stdin
            try:
                sys.stdin = io.StringIO("")
                with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                    if action == "eval":
                        val = eval(code.strip(), ns, ns)
                    else:
                        exec(compile(code, "<abaqus_ai_bridge>", "exec"), ns, ns)
                        val = ns.get("_result", None)
                response["ok"] = True
                response["result"] = _make_json_safe(val)
            except SystemExit as exc:
                response["ok"] = False
                response["error"] = "SystemExit intercepted (kernel kept alive): code=%r" % (exc.code,)
            except KeyboardInterrupt:
                response["ok"] = False
                response["error"] = "KeyboardInterrupt: execution interrupted in Abaqus/CAE."
            except Exception:
                response["ok"] = False
                response["error"] = traceback.format_exc()
            finally:
                sys.stdin = old_stdin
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
