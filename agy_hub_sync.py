#!/usr/bin/env python3
"""Inspect, safely reload, and roll back Antigravity Hub session sync and context state."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

LOCAL_TZ = datetime.now().astimezone().tzinfo or timezone.utc
UUID_RE = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TITLE_RE = re.compile(r'title:"((?:[^"\\]|\\.)*)"')
VIEW_SEC_RE = re.compile(r"last_user_view_time:\{[^}]*seconds:(\d+)")
SIDE_Q_RE = re.compile(r'side_question_cascade_ids:"([^"]+)"')
DRIFT_LAG_SECONDS = 120.0


def fmt_ts(ts: float | str | None) -> str:
    """Format an epoch or ISO timestamp into local time YYYY-MM-DD HH:MM:SS."""
    if ts is None or ts == "":
        return ""
    if isinstance(ts, (int, float)):
        if ts <= 0:
            return ""
        return datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    s = str(ts).strip()
    if s.startswith("0001-"):
        return ""
    epoch = parse_iso_epoch(s)
    if epoch is None:
        return s
    return datetime.fromtimestamp(epoch, LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def parse_iso_epoch(ts: str | None) -> float | None:
    """Parse an RFC3339 / SQLite datetime string into UTC epoch seconds."""
    if not ts or ts.startswith("0001-"):
        return None
    s = ts.strip().replace("Z", "+00:00").replace(" ", "T")
    if "." in s:
        head, rest = s.split(".", 1)
        if "+" in rest:
            frac, tz = rest.split("+", 1)
            s = f"{head}.{frac[:6]}+{tz}"
        elif "-" in rest:
            frac, tz = rest.split("-", 1)
            s = f"{head}.{frac[:6]}-{tz}"
        else:
            s = f"{head}.{rest[:6]}"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


# --- Minimal lossless Protobuf wire-format helpers ---

def encode_varint(n: int) -> bytes:
    """Encode a non-negative integer as a protobuf varint."""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Decode a protobuf varint starting at pos."""
    res, shift = 0, 0
    while True:
        b = buf[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, pos
        shift += 7


def parse_wire(buf: bytes) -> list[tuple[int, int, bytes | int]]:
    """Parse a raw protobuf message into (field_number, wire_type, value) tuples."""
    pos = 0
    fields: list[tuple[int, int, bytes | int]] = []
    while pos < len(buf):
        tag, pos = read_varint(buf, pos)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            val, pos = read_varint(buf, pos)
        elif wt == 2:
            ln, pos = read_varint(buf, pos)
            if pos + ln > len(buf):
                raise ValueError("Truncated length-delimited field")
            val = buf[pos : pos + ln]
            pos += ln
        elif wt == 1:
            if pos + 8 > len(buf):
                raise ValueError("Truncated 64-bit field")
            val = buf[pos : pos + 8]
            pos += 8
        elif wt == 5:
            if pos + 4 > len(buf):
                raise ValueError("Truncated 32-bit field")
            val = buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type: {wt}")
        fields.append((fn, wt, val))
    return fields


def encode_wire(fields: list[tuple[int, int, bytes | int]]) -> bytes:
    """Serialize (field_number, wire_type, value) tuples back to protobuf bytes."""
    out = bytearray()
    for fn, wt, val in fields:
        out.extend(encode_varint((fn << 3) | wt))
        if wt == 0:
            assert isinstance(val, int)
            out.extend(encode_varint(val))
        elif wt == 2:
            assert isinstance(val, bytes)
            out.extend(encode_varint(len(val)))
            out.extend(val)
        elif wt in (1, 5):
            assert isinstance(val, bytes)
            out.extend(val)
        else:
            raise ValueError(f"Unsupported protobuf wire type: {wt}")
    return bytes(out)


def filter_agyhub_pb(pb_bytes: bytes, target_ids: set[str]) -> tuple[bytes, int]:
    """Remove field-1 summary map entries for target_ids with round-trip verification."""
    fields = parse_wire(pb_bytes)
    if encode_wire(fields) != pb_bytes:
        raise ValueError("Lossless protobuf round-trip check failed on input")
    kept: list[tuple[int, int, bytes | int]] = []
    removed = 0
    for fn, wt, val in fields:
        if fn == 1 and wt == 2:
            assert isinstance(val, bytes)
            entry = parse_wire(val)
            key_bytes = next((v for f, w, v in entry if f == 1 and w == 2), None)
            cid = key_bytes.decode("utf-8", errors="ignore") if isinstance(key_bytes, bytes) else ""
            if cid in target_ids:
                removed += 1
                continue
        kept.append((fn, wt, val))
    out = encode_wire(kept)
    if encode_wire(parse_wire(out)) != out:
        raise ValueError("Lossless protobuf round-trip check failed on output")
    return out, removed


# --- Process & daemon discovery ---

def pid_alive(pid: int | None) -> bool:
    """Return True if a local process with pid exists."""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def list_user_antigravity_processes(app_dir_name: str = "antigravity") -> dict[str, list[dict[str, Any]]]:
    """Inspect current user's language_server, agy-keeper, and ide-server processes."""
    uid = str(os.getuid())
    ls_procs: list[dict[str, Any]] = []
    keeper_procs: list[dict[str, Any]] = []
    ide_procs: list[dict[str, Any]] = []
    try:
        out = subprocess.check_output(["ps", "-u", uid, "-o", "pid=,etime=,args="], text=True)
    except Exception:
        return {"ls": [], "keeper": [], "ide": []}

    for raw_line in out.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        pid = int(parts[0])
        etime = parts[1]
        cmd = parts[2]
        if "language_server" in cmd and f"--app_data_dir {app_dir_name}" in cmd and "antigravity-cli" not in cmd:
            ws_id = "agy-hub-ssh" if "--workspace_id agy-hub-ssh" in cmd else "other"
            ls_procs.append({"pid": pid, "etime": etime, "workspace_id": ws_id, "cmd": cmd})
        elif "agy-keeper" in cmd and f"{app_dir_name}/daemon/" in cmd:
            keeper_procs.append({"pid": pid, "etime": etime, "cmd": cmd})
        elif "antigravity-ide-server" in cmd and "server-main.js" in cmd:
            ide_procs.append({"pid": pid, "etime": etime, "cmd": cmd})
    return {"ls": ls_procs, "keeper": keeper_procs, "ide": ide_procs}


def read_daemon_files(app_dir: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read primary Hub (ls_*.json) and secondary (hub_*.json) discovery files."""
    daemon_dir = os.path.join(app_dir, "daemon")
    hubs: list[dict[str, Any]] = []
    side_hubs: list[dict[str, Any]] = []
    if not os.path.isdir(daemon_dir):
        return hubs, side_hubs
    for fn in sorted(os.listdir(daemon_dir)):
        if not fn.endswith(".json"):
            continue
        full = os.path.join(daemon_dir, fn)
        try:
            with open(full, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        data["_file"] = fn
        data["_path"] = full
        data["alive"] = pid_alive(data.get("pid"))
        if fn.startswith("ls_"):
            hubs.append(data)
        elif fn.startswith("hub_"):
            side_hubs.append(data)
    return hubs, side_hubs


def list_conversations_rpc(port: int, token: str, timeout: float = 3.0) -> list[dict[str, Any]]:
    """Call ConversationService/ListConversations across all pages."""
    convs: list[dict[str, Any]] = []
    page_token = ""
    while True:
        body: dict[str, Any] = {"pageSize": 100, "includeArchived": True}
        if page_token:
            body["pageToken"] = page_token
        req = urllib.request.Request(
            f"http://localhost:{port}/product.v1.ConversationService/ListConversations",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": token,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        convs.extend(payload.get("conversations", []))
        page_token = payload.get("nextPageToken", "")
        if not page_token:
            break
    return convs


# --- Transcript, annotation & SQLite scanning ---

def load_projects(projects_dir: str) -> dict[str, dict[str, Any]]:
    """Load project metadata keyed by project_id."""
    out: dict[str, dict[str, Any]] = {}
    if not os.path.isdir(projects_dir):
        return out
    for fn in os.listdir(projects_dir):
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(projects_dir, fn), "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue
        pid = d.get("id")
        if not pid:
            continue
        uris = [
            r.get("folderUri", "")
            for r in d.get("projectResources", {}).get("resources", [])
            if r.get("folderUri")
        ]
        out[pid] = {"name": d.get("name", pid), "uris": uris}
    return out


def parse_annotation(pbtxt_path: str) -> dict[str, Any]:
    """Parse title, last_user_view_time, and side_question_cascade_ids from a .pbtxt file."""
    if not os.path.exists(pbtxt_path):
        return {"title": "", "last_view_ts": 0.0, "side_questions": []}
    try:
        with open(pbtxt_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except Exception:
        return {"title": "", "last_view_ts": 0.0, "side_questions": []}
    title = ""
    tm = TITLE_RE.search(text)
    if tm:
        try:
            title = bytes(tm.group(1), "utf-8").decode("unicode_escape")
        except Exception:
            title = tm.group(1)
    vm = VIEW_SEC_RE.search(text)
    view_ts = float(int(vm.group(1))) if vm else 0.0
    side_qs = SIDE_Q_RE.findall(text)
    return {"title": title, "last_view_ts": view_ts, "side_questions": side_qs}


def inspect_transcript(transcript_path: str) -> dict[str, Any]:
    """Extract latest PLANNER_RESPONSE token usage and CHECKPOINT compaction count."""
    empty = {
        "exists": False,
        "mtime": None,
        "model": "",
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "context_tokens": 0,
        "cache_hit_ratio": 0.0,
        "last_event_ts": None,
        "compaction_count": 0,
    }
    if not os.path.exists(transcript_path):
        return empty
    try:
        st = os.stat(transcript_path)
    except OSError:
        return empty

    compaction_count = 0
    latest_planner: dict[str, Any] | None = None
    try:
        with open(transcript_path, "rb") as f:
            for raw_line in f:
                if b'"CHECKPOINT"' in raw_line:
                    try:
                        ev = json.loads(raw_line)
                        if ev.get("type") == "CHECKPOINT":
                            compaction_count += 1
                    except Exception:
                        pass
            # Tail read for the last PLANNER_RESPONSE
            f.seek(0, os.SEEK_END)
            size = f.tell()
            chunk_size = 65536
            offset = size
            carry = b""
            while offset > 0 and latest_planner is None:
                read_len = min(chunk_size, offset)
                offset -= read_len
                f.seek(offset)
                buf = f.read(read_len) + carry
                lines = buf.split(b"\n")
                if offset > 0:
                    carry = lines[0]
                    lines = lines[1:]
                for raw_line in reversed(lines):
                    if b'"PLANNER_RESPONSE"' not in raw_line:
                        continue
                    try:
                        ev = json.loads(raw_line)
                    except Exception:
                        continue
                    if ev.get("type") == "PLANNER_RESPONSE":
                        latest_planner = ev
                        break
                chunk_size = min(chunk_size * 2, 1048576)
    except OSError:
        return empty

    inp = int(latest_planner.get("input_tokens") or 0) if latest_planner else 0
    cache = int(latest_planner.get("cache_read_tokens") or 0) if latest_planner else 0
    out_tok = int(latest_planner.get("output_tokens") or 0) if latest_planner else 0
    ctx = inp + cache
    hit_ratio = (cache / ctx) if ctx > 0 else 0.0
    ev_ts = parse_iso_epoch(latest_planner.get("created_at")) if latest_planner else None
    return {
        "exists": True,
        "mtime": st.st_mtime,
        "model": str(latest_planner.get("model") or "") if latest_planner else "",
        "input_tokens": inp,
        "cache_read_tokens": cache,
        "output_tokens": out_tok,
        "context_tokens": ctx,
        "cache_hit_ratio": round(hit_ratio, 4),
        "last_event_ts": ev_ts,
        "compaction_count": compaction_count,
    }


def list_brain_artifacts(brain_dir: str) -> list[dict[str, Any]]:
    """List top-level artifact files under brain/<id>/ for quick open in IDE."""
    if not os.path.isdir(brain_dir):
        return []
    items: list[dict[str, Any]] = []
    try:
        for entry in os.scandir(brain_dir):
            if entry.name.startswith(".") or entry.name.endswith(".metadata.json"):
                continue
            if entry.is_file():
                st = entry.stat()
                items.append({"name": entry.name, "path": entry.path, "mtime": st.st_mtime, "size": st.st_size})
    except OSError:
        return []
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def dir_size_bytes(path: str) -> int:
    """Compute total regular-file bytes under a directory quickly."""
    if not os.path.isdir(path):
        return 0
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def normalize_workspace_uri(workspace: str | None) -> str | None:
    """Normalize a local path or file:// URI to file:// URI without trailing slash."""
    if not workspace:
        return None
    w = workspace.strip().rstrip("/")
    if not w:
        return None
    if not w.startswith("file://"):
        w = "file://" + os.path.abspath(os.path.expanduser(w))
    return w


def collect_state(
    app_dir: str,
    projects_dir: str,
    workspace_filter: str | None = None,
    skip_live_rpc: bool = False,
) -> dict[str, Any]:
    """Collect Hub status, running sessions, drifted sessions, context usage, and storage."""
    app_dir = os.path.abspath(os.path.expanduser(app_dir))
    projects_dir = os.path.abspath(os.path.expanduser(projects_dir))
    ws_uri = normalize_workspace_uri(workspace_filter)
    projects = load_projects(projects_dir)

    hubs, side_hubs = read_daemon_files(app_dir)
    primary_hub = next((h for h in hubs if h.get("alive")), hubs[0] if hubs else None)
    procs = list_user_antigravity_processes(os.path.basename(app_dir))

    live_by_id: dict[str, dict[str, Any]] = {}
    all_running: list[dict[str, Any]] = []
    rpc_error: str | None = None

    if not skip_live_rpc:
        # Query primary Hub
        if primary_hub and primary_hub.get("alive"):
            try:
                convs = list_conversations_rpc(int(primary_hub["httpPort"]), primary_hub["csrfToken"])
                for c in convs:
                    live_by_id[c["id"]] = c
                    rs = c.get("state", {}).get("runState", "")
                    if rs and rs != "RUN_STATE_IDLE":
                        pid = c.get("metadata", {}).get("projectId", "")
                        all_running.append({
                            "id": c["id"],
                            "title": c.get("annotations", {}).get("title") or c.get("state", {}).get("summary", "")[:60],
                            "project_id": pid,
                            "project": projects.get(pid, {}).get("name", pid),
                            "run_state": rs,
                            "source_daemon": primary_hub.get("_file", "hub"),
                        })
            except Exception as exc:
                rpc_error = str(exc)

        # Also check any live secondary hub_*.json (IDE backend) for running tasks
        for sh in side_hubs:
            if not sh.get("alive"):
                continue
            try:
                convs = list_conversations_rpc(int(sh["httpPort"]), sh["csrfToken"], timeout=2.0)
                for c in convs:
                    rs = c.get("state", {}).get("runState", "")
                    if rs and rs != "RUN_STATE_IDLE":
                        pid = c.get("metadata", {}).get("projectId", "")
                        all_running.append({
                            "id": c["id"],
                            "title": c.get("annotations", {}).get("title") or c.get("state", {}).get("summary", "")[:60],
                            "project_id": pid,
                            "project": projects.get(pid, {}).get("name", pid),
                            "run_state": rs,
                            "source_daemon": sh.get("_file", "ide"),
                        })
            except Exception:
                pass

    # Load summary DB
    summaries: dict[str, dict[str, Any]] = {}
    sum_db_path = os.path.join(app_dir, "conversation_summaries.db")
    if os.path.exists(sum_db_path):
        sconn = sqlite3.connect(f"file:{sum_db_path}?mode=ro", uri=True)
        sconn.row_factory = sqlite3.Row
        for r in sconn.execute(
            "SELECT conversation_id, title, step_count, last_modified_time, workspace_uris, "
            "status, source, project_id, parent_conversation_id, raw_summary "
            "FROM conversation_summaries"
        ):
            summaries[r["conversation_id"]] = dict(r)
        sconn.close()

    # Parse all annotations to collect side_question IDs and titles
    ann_dir = os.path.join(app_dir, "annotations")
    annotations: dict[str, dict[str, Any]] = {}
    side_question_ids: set[str] = set()
    if os.path.isdir(ann_dir):
        for fn in os.listdir(ann_dir):
            if fn.endswith(".pbtxt"):
                cid = fn[:-6]
                info = parse_annotation(os.path.join(ann_dir, fn))
                annotations[cid] = info
                side_question_ids.update(info["side_questions"])

    # Scan conversations/*.db
    conv_dir = os.path.join(app_dir, "conversations")
    sessions: list[dict[str, Any]] = []
    if os.path.isdir(conv_dir):
        for fn in sorted(os.listdir(conv_dir)):
            if not fn.endswith(".db"):
                continue
            cid = fn[:-3]
            s = summaries.get(cid)
            if s and s.get("parent_conversation_id"):
                continue
            if cid in side_question_ids:
                continue

            db_path = os.path.join(conv_dir, fn)
            st = os.stat(db_path)
            disk_steps = 0
            disk_tid = None
            tmb_project_id = ""
            tmb_wuris: list[str] = []
            try:
                c2 = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                disk_steps = int(c2.execute("SELECT COUNT(*) FROM steps").fetchone()[0])
                tm = c2.execute("SELECT trajectory_id FROM trajectory_meta LIMIT 1").fetchone()
                disk_tid = tm[0] if tm else None
                tmb = c2.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()
                if tmb and tmb[0]:
                    for fn_pb, wt_pb, val_pb in parse_wire(tmb[0]):
                        if fn_pb == 18 and wt_pb == 2 and isinstance(val_pb, bytes):
                            tmb_project_id = val_pb.decode("utf-8", errors="ignore")
                        elif fn_pb == 7 and wt_pb == 2 and isinstance(val_pb, bytes):
                            tmb_wuris.append(val_pb.decode("utf-8", errors="ignore"))
                c2.close()
            except Exception:
                continue

            lv = live_by_id.get(cid)
            ann = annotations.get(cid, {"title": "", "last_view_ts": 0.0, "side_questions": []})

            # Also skip orphan subagent DBs that have neither title nor summary row
            if s is None and not ann.get("title") and lv is None:
                continue

            sum_tid = None
            if s and s.get("raw_summary"):
                uuids = UUID_RE.findall(s["raw_summary"])
                if uuids:
                    sum_tid = uuids[0].decode("ascii")

            sum_steps = int(s["step_count"]) if s and s["step_count"] is not None else None
            sum_ts = parse_iso_epoch(s["last_modified_time"]) if s else None
            live_ts = parse_iso_epoch(lv.get("state", {}).get("updateTime")) if lv else None
            ref_sum_ts = live_ts or sum_ts

            run_state = (lv.get("state", {}).get("runState") if lv else None) or (s.get("status") if s else "") or "CASCADE_RUN_STATUS_IDLE"
            is_running = run_state in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING", "CASCADE_RUN_STATUS_RUNNING")

            brain_dir = os.path.join(app_dir, "brain", cid)
            transcript_path = os.path.join(brain_dir, ".system_generated", "logs", "transcript.jsonl")
            tr = inspect_transcript(transcript_path)
            artifacts = list_brain_artifacts(brain_dir)

            # Determine effective disk activity timestamp
            tr_mtime = tr["mtime"] or 0.0
            disk_activity_ts = max(st.st_mtime, tr_mtime)

            tid_mismatch = bool(disk_tid and sum_tid and disk_tid != sum_tid)
            tr_ahead = bool(ref_sum_ts and tr_mtime and (tr_mtime - ref_sum_ts > DRIFT_LAG_SECONDS))
            db_ahead = bool(
                ref_sum_ts
                and sum_steps is not None
                and (st.st_mtime - ref_sum_ts > DRIFT_LAG_SECONDS)
                and (disk_steps > sum_steps)
            )
            missing_in_live = bool(primary_hub and primary_hub.get("alive") and not skip_live_rpc and lv is None and (s is None or s.get("source") != "CORTEX_TRAJECTORY_SOURCE_CLI"))

            drifted = False
            drift_reasons: list[str] = []
            if not is_running:
                if tid_mismatch:
                    drifted = True
                    drift_reasons.append("trajectory_id_mismatch")
                if tr_ahead:
                    drifted = True
                    drift_reasons.append("transcript_newer_than_hub")
                if db_ahead:
                    drifted = True
                    drift_reasons.append("disk_steps_ahead")
                if missing_in_live:
                    drifted = True
                    drift_reasons.append("missing_in_live_hub")

            pid = (lv.get("metadata", {}).get("projectId") if lv else None) or (s.get("project_id") if s else "") or tmb_project_id
            wuris: list[str] = []
            if s and s.get("workspace_uris"):
                try:
                    wuris = json.loads(s["workspace_uris"])
                except Exception:
                    wuris = []
            if not wuris:
                wuris = tmb_wuris or projects.get(pid, {}).get("uris", [])

            ws_match = False
            if ws_uri:
                for u in wuris:
                    nu = u.rstrip("/")
                    if nu == ws_uri or nu.startswith(ws_uri + "/") or ws_uri.startswith(nu + "/"):
                        ws_match = True
                        break

            title = (
                (lv.get("annotations", {}).get("title") if lv else None)
                or ann.get("title")
                or (s.get("title") if s else "")
                or cid[:8]
            )
            last_activity_ts = max(disk_activity_ts, ann.get("last_view_ts") or 0.0, ref_sum_ts or 0.0)

            sessions.append({
                "id": cid,
                "title": title,
                "project_id": pid,
                "project": projects.get(pid, {}).get("name", pid or "(none)"),
                "workspace_uris": wuris,
                "workspace_match": ws_match,
                "run_state": run_state,
                "is_running": is_running,
                "disk_steps": disk_steps,
                "summary_steps": sum_steps,
                "db_size_bytes": st.st_size,
                "db_mtime": fmt_ts(st.st_mtime),
                "db_mtime_ts": st.st_mtime,
                "transcript_mtime": fmt_ts(tr["mtime"]),
                "transcript_mtime_ts": tr["mtime"],
                "summary_time": fmt_ts(ref_sum_ts),
                "summary_time_ts": ref_sum_ts,
                "last_view_ts": ann.get("last_view_ts") or 0.0,
                "last_activity_ts": last_activity_ts,
                "last_activity": fmt_ts(last_activity_ts),
                "drifted": drifted,
                "drift_reasons": drift_reasons,
                "model": tr["model"],
                "input_tokens": tr["input_tokens"],
                "cache_read_tokens": tr["cache_read_tokens"],
                "output_tokens": tr["output_tokens"],
                "context_tokens": tr["context_tokens"],
                "cache_hit_ratio": tr["cache_hit_ratio"],
                "compaction_count": tr["compaction_count"],
                "transcript_path": transcript_path if tr["exists"] else "",
                "brain_dir": brain_dir if os.path.isdir(brain_dir) else "",
                "artifacts": artifacts[:10],
            })

    # Sort: workspace match first (if specified), then latest activity descending
    sessions.sort(key=lambda x: (1 if x["workspace_match"] else 0, x["last_activity_ts"]), reverse=True)
    drifted_sessions = [x for x in sessions if x["drifted"]]

    hub_uptime = ""
    if primary_hub and primary_hub.get("alive"):
        for p in procs["ls"]:
            if p["pid"] == primary_hub.get("pid"):
                hub_uptime = p["etime"]
                break

    live_ls_pids = [p["pid"] for p in procs["ls"]]
    live_side_hubs = [h for h in side_hubs if h.get("alive")]
    multi_ls_warning = len(live_ls_pids) > 1 or len(live_side_hubs) > 0

    return {
        "checked_at": datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S %Z").strip(),
        "app_dir": app_dir,
        "hub": {
            "alive": bool(primary_hub and primary_hub.get("alive")),
            "pid": primary_hub.get("pid") if primary_hub else None,
            "uptime": hub_uptime,
            "ls_version": primary_hub.get("lsVersion") if primary_hub else "",
            "http_port": primary_hub.get("httpPort") if primary_hub else None,
            "daemon_file": primary_hub.get("_file") if primary_hub else "",
            "concurrent_ls_count": len(live_ls_pids),
            "live_side_hub_count": len(live_side_hubs),
            "multi_ls_warning": multi_ls_warning,
            "processes": procs["ls"],
            "rpc_error": rpc_error,
        },
        "running_sessions": all_running,
        "drifted_sessions": drifted_sessions,
        "sessions": sessions,
        "storage": {
            "conversations_bytes": dir_size_bytes(conv_dir),
            "brain_bytes": dir_size_bytes(os.path.join(app_dir, "brain")),
        },
    }


def fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{round(n / 1_000)}k"
    return str(n)


def print_check_report(state: dict[str, Any]) -> None:
    """Print a concise human-readable report for agy-hub-sync check."""
    hub = state["hub"]
    st_str = f"ALIVE pid={hub['pid']} v={hub['ls_version']} uptime={hub['uptime'] or '?'}" if hub["alive"] else "OFFLINE"
    print(f"Hub: {st_str} | concurrent_ls={hub['concurrent_ls_count']} | side_hubs={hub['live_side_hub_count']}")
    if hub["multi_ls_warning"]:
        print("WARN: Multiple language_server / side hub instances detected; avoid editing the same session in two windows.")
    if hub["rpc_error"]:
        print(f"WARN: Hub RPC query failed: {hub['rpc_error']}")

    running = state["running_sessions"]
    if running:
        print(f"\nRunning sessions ({len(running)}):")
        for r in running:
            print(f"  * {r['id']} | {r['project']} | {r['title']} | {r['run_state']} ({r['source_daemon']})")

    drifted = state["drifted_sessions"]
    print(f"\nDrifted sessions ({len(drifted)}):")
    if not drifted:
        print("  (none - all synced)")
    else:
        for d in drifted:
            reasons = ",".join(d["drift_reasons"])
            print(
                f"  ! {d['id']} | {d['project']} | {d['title']} | "
                f"disk={d['disk_steps']} vs hub={d['summary_steps']} | "
                f"disk_t={d['transcript_mtime'] or d['db_mtime']} vs hub_t={d['summary_time']} | {reasons}"
            )

    print(f"\nTop-level sessions ({len(state['sessions'])}):")
    for s in state["sessions"]:
        flag = "DRIFT" if s["drifted"] else ("RUN" if s["is_running"] else "OK")
        ctx = fmt_tokens(s["context_tokens"]) if s["context_tokens"] else "-"
        model = s["model"] or "-"
        comp = f"x{s['compaction_count']}" if s["compaction_count"] else "x0"
        print(
            f"  [{flag:5s}] {s['id'][:8]} | {s['project']:14s} | {s['title'][:28]:28s} | "
            f"ctx={ctx:>6s} ({model}) | steps={s['disk_steps']:4d} | {fmt_mb(s['db_size_bytes']):>7s} | {comp}"
        )

    stor = state["storage"]
    total_mb = (stor["conversations_bytes"] + stor["brain_bytes"]) / (1024 * 1024)
    print(
        f"\nStorage: conversations={fmt_mb(stor['conversations_bytes'])}, "
        f"brain={fmt_mb(stor['brain_bytes'])}, total={total_mb:.1f} MB"
    )


# --- Reload & Rollback ---

def terminate_and_wait(pids: list[int], label: str, timeout: float = 15.0) -> None:
    """Send SIGTERM to pids and wait until they exit."""
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            print(f"Sent SIGTERM to {label} pid={pid}")
        except ProcessLookupError:
            pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        if all(not pid_alive(p) for p in pids):
            return
        time.sleep(0.25)
    still = [p for p in pids if pid_alive(p)]
    if still:
        raise RuntimeError(f"{label} PIDs did not exit within {timeout}s: {still}")


def cmd_check(args: argparse.Namespace) -> int:
    state = collect_state(
        app_dir=args.app_dir,
        projects_dir=args.projects_dir,
        workspace_filter=args.workspace,
        skip_live_rpc=args.offline,
    )
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print_check_report(state)
    return 2 if state["drifted_sessions"] else 0


def cmd_reload(args: argparse.Namespace) -> int:
    app_dir = os.path.abspath(os.path.expanduser(args.app_dir))
    projects_dir = os.path.abspath(os.path.expanduser(args.projects_dir))
    state = collect_state(app_dir=app_dir, projects_dir=projects_dir, skip_live_rpc=args.offline)

    running = state["running_sessions"]
    if running and not args.force:
        print("ABORT: Active non-IDLE agent sessions detected (use --force to override):", file=sys.stderr)
        for r in running:
            print(f"  - {r['id']} ({r['title']}) [{r['run_state']}]", file=sys.stderr)
        return 1

    if args.ids:
        target_ids = [x.strip() for x in args.ids.split(",") if x.strip()]
    else:
        target_ids = [s["id"] for s in state["drifted_sessions"]]

    if not target_ids:
        print("No drifted sessions found. Nothing to reload.")
        return 0

    conv_dir = os.path.join(app_dir, "conversations")
    for cid in target_ids:
        p = os.path.join(conv_dir, f"{cid}.db")
        if not os.path.exists(p):
            print(f"ABORT: Conversation DB not found: {p}", file=sys.stderr)
            return 1

    pb_path = os.path.join(app_dir, "agyhub_summaries_proto.pb")
    sum_db_path = os.path.join(app_dir, "conversation_summaries.db")
    target_set = set(target_ids)

    # Validate protobuf filtering in-memory before touching anything
    pb_info = "missing"
    if os.path.exists(pb_path):
        with open(pb_path, "rb") as f:
            pb_bytes = f.read()
        new_pb, removed = filter_agyhub_pb(pb_bytes, target_set)
        pb_info = f"valid round-trip; would remove {removed}/{len(target_set)} entries ({len(pb_bytes)} -> {len(new_pb)} bytes)"

    hub = state["hub"]
    if args.dry_run:
        print("DRY-RUN mode (no process killed, no disk writes):")
        print(f"  app_dir: {app_dir}")
        print(f"  target_ids ({len(target_ids)}): {', '.join(target_ids)}")
        print(f"  hub_ls_pid: {hub['pid']} (alive={hub['alive']})")
        print(f"  agyhub_summaries_proto.pb: {pb_info}")
        return 0

    if not args.yes:
        print(f"About to reload {len(target_ids)} session(s): {', '.join(target_ids)}")
        print("This will briefly restart antigravity-hub-server (App 2.0 / Web Remote Control will reconnect).")
        ans = input("Proceed? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("Cancelled.")
            return 1

    # 1. Create timestamped backup and verify integrity
    ts = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
    backup_dir = os.path.join(os.path.dirname(app_dir), f"{os.path.basename(app_dir)}_backup_{ts}")
    os.makedirs(backup_dir, exist_ok=True)
    for cid in target_ids:
        shutil.copy2(os.path.join(conv_dir, f"{cid}.db"), os.path.join(backup_dir, f"{cid}.db"))
    for p in glob.glob(os.path.join(app_dir, "conversation_summaries.db*")):
        shutil.copy2(p, os.path.join(backup_dir, os.path.basename(p)))
    if os.path.exists(pb_path):
        shutil.copy2(pb_path, os.path.join(backup_dir, "agyhub_summaries_proto.pb"))
    manifest = {
        "created_at": datetime.now(LOCAL_TZ).isoformat(),
        "app_dir": app_dir,
        "target_ids": target_ids,
    }
    with open(os.path.join(backup_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    for fn in sorted(os.listdir(backup_dir)):
        if fn.endswith(".db"):
            c = sqlite3.connect(f"file:{os.path.join(backup_dir, fn)}?mode=ro", uri=True)
            res = c.execute("PRAGMA integrity_check").fetchone()
            c.close()
            if res != ("ok",):
                raise RuntimeError(f"Backup integrity_check failed for {fn}: {res}")
    print(f"Backup verified at: {backup_dir}")

    # 2. Stop ONLY the Hub agy-keeper and Hub language_server (never IDE server)
    if not args.no_process_control:
        procs = list_user_antigravity_processes(os.path.basename(app_dir))
        hub_daemon_file = hub.get("daemon_file") or "ls_"
        keeper_pids = [p["pid"] for p in procs["keeper"] if hub_daemon_file in p["cmd"]]
        ls_pids: list[int] = []
        if hub.get("pid") and pid_alive(hub["pid"]):
            ls_pids.append(int(hub["pid"]))
        for p in procs["ls"]:
            if p["workspace_id"] == "agy-hub-ssh" and p["pid"] not in ls_pids:
                ls_pids.append(p["pid"])

        if keeper_pids:
            terminate_and_wait(keeper_pids, "agy-keeper", timeout=10.0)
        if ls_pids:
            terminate_and_wait(ls_pids, "antigravity-hub-server", timeout=15.0)

    # 3. Clean stale summary rows in SQLite and Protobuf cache
    if os.path.exists(sum_db_path):
        conn = sqlite3.connect(sum_db_path)
        placeholders = ", ".join(["?"] * len(target_ids))
        cur = conn.execute(
            f"DELETE FROM conversation_summaries WHERE conversation_id IN ({placeholders})",
            tuple(target_ids),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        conn.close()
        if integrity != ("ok",):
            raise RuntimeError(f"conversation_summaries.db integrity_check failed: {integrity}")
        print(f"Removed {cur.rowcount} stale row(s) from conversation_summaries.db")

    if os.path.exists(pb_path):
        with open(pb_path, "rb") as f:
            pb_bytes = f.read()
        new_pb, removed = filter_agyhub_pb(pb_bytes, target_set)
        tmp_pb = pb_path + ".tmp"
        with open(tmp_pb, "wb") as f:
            f.write(new_pb)
        os.replace(tmp_pb, pb_path)
        print(f"Removed {removed} stale entry(ies) from agyhub_summaries_proto.pb")

    print("Reload preparation complete. Reconnect your Antigravity App / Web Remote Control client to rebuild from disk.")
    print(f"Rollback command if needed: agy-hub-sync rollback {backup_dir}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    app_dir = os.path.abspath(os.path.expanduser(args.app_dir))
    backup_dir = os.path.abspath(os.path.expanduser(args.backup_dir))
    if not os.path.isdir(backup_dir):
        print(f"ABORT: Backup directory does not exist: {backup_dir}", file=sys.stderr)
        return 1

    if not args.no_process_control:
        hubs, _ = read_daemon_files(app_dir)
        alive_hubs = [h for h in hubs if h.get("alive")]
        if alive_hubs:
            print(
                f"ABORT: Hub language_server is still running (pid={alive_hubs[0].get('pid')}). Stop it before rollback.",
                file=sys.stderr,
            )
            return 1

    # Validate backup files
    pb_bak = os.path.join(backup_dir, "agyhub_summaries_proto.pb")
    if os.path.exists(pb_bak):
        with open(pb_bak, "rb") as f:
            pb_bytes = f.read()
        if encode_wire(parse_wire(pb_bytes)) != pb_bytes:
            print("ABORT: Backup agyhub_summaries_proto.pb failed protobuf validation.", file=sys.stderr)
            return 1

    db_files = [fn for fn in sorted(os.listdir(backup_dir)) if fn.endswith(".db")]
    for fn in db_files:
        c = sqlite3.connect(f"file:{os.path.join(backup_dir, fn)}?mode=ro", uri=True)
        res = c.execute("PRAGMA integrity_check").fetchone()
        c.close()
        if res != ("ok",):
            print(f"ABORT: Backup {fn} failed integrity_check: {res}", file=sys.stderr)
            return 1

    if not args.yes:
        ans = input(f"Restore backup from {backup_dir} into {app_dir}? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("Cancelled.")
            return 1

    # Remove current WAL/SHM before restoring summary DB
    for extra in glob.glob(os.path.join(app_dir, "conversation_summaries.db*")):
        os.remove(extra)
    for fn in os.listdir(backup_dir):
        src = os.path.join(backup_dir, fn)
        if fn.startswith("conversation_summaries.db") or fn == "agyhub_summaries_proto.pb":
            shutil.copy2(src, os.path.join(app_dir, fn))
        elif fn.endswith(".db"):
            os.makedirs(os.path.join(app_dir, "conversations"), exist_ok=True)
            for wal in glob.glob(os.path.join(app_dir, "conversations", f"{fn}-*")):
                os.remove(wal)
            shutil.copy2(src, os.path.join(app_dir, "conversations", fn))

    print(f"Rollback complete from: {backup_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-hub-sync",
        description="Inspect session drift & context window usage, and safely reload Antigravity Hub.",
    )
    parser.add_argument("--app-dir", default="~/.gemini/antigravity", help="Antigravity app data directory")
    parser.add_argument("--projects-dir", default="~/.gemini/config/projects", help="Projects config directory")
    parser.add_argument("--offline", action="store_true", help="Skip live Hub RPC calls (for offline/unit testing)")

    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Check session drift, context window usage, and backend health")
    p_check.add_argument("--json", action="store_true", help="Emit JSON output")
    p_check.add_argument("--workspace", help="Workspace path or file:// URI to prioritize in output")
    p_check.set_defaults(func=cmd_check)

    p_reload = sub.add_parser("reload", help="Backup, stop Hub server, and clear drifted summary caches")
    p_reload.add_argument("--ids", help="Comma-separated session IDs to reload (defaults to all drifted)")
    p_reload.add_argument("--dry-run", action="store_true", help="Verify pre-checks and protobuf parsing without writing")
    p_reload.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_reload.add_argument("--force", action="store_true", help="Proceed even if running agent sessions are detected")
    p_reload.add_argument("--no-process-control", action="store_true", help=argparse.SUPPRESS)
    p_reload.set_defaults(func=cmd_reload)

    p_rb = sub.add_parser("rollback", help="Restore summary DB, protobuf cache, and session DBs from backup")
    p_rb.add_argument("backup_dir", help="Path to ~/.gemini/antigravity_backup_<TS>")
    p_rb.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_rb.add_argument("--no-process-control", action="store_true", help=argparse.SUPPRESS)
    p_rb.set_defaults(func=cmd_rollback)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
