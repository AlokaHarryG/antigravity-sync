#!/usr/bin/env python3
"""
agy_sync_ui.py (v4.0): Minimal, conservative, zero-dependency local Web UI for Antigravity Sync.
- Supports pluggable backends: SSH server OR Local/Mounted shared directory (NAS/iCloud/OneDrive/Drive/USB)
- Selective push/pull by project or conversation + optional incremental workspace file sync checkbox
- Native macOS Finder / Windows Explorer folder picker on pull & settings, remembered per machine
- Real-time per-session & workspace progress bars with Pause / Resume + single-instance launch
"""

from __future__ import annotations

import json
import os
import platform
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
SYNC_HOME = Path.home() / ".antigravity-sync"
for _p in (str(HERE), str(SYNC_HOME)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agy_sync  # noqa: E402


SESSION_TOKEN = secrets.token_hex(16)
JOB_LOCK = threading.Lock()
JOB_STATE: Dict[str, Any] = {
    "running": False,
    "cancelled": False,
    "action": None,
    "last_options": None,
    "exit_code": None,
    "proc": None,
    "progress": None,
    "lines": [],
}


def _list_backups() -> List[dict]:
    if not agy_sync.BACKUPS_DIR.exists():
        return []
    items = []
    for d in sorted(agy_sync.BACKUPS_DIR.iterdir(), reverse=True):
        if not d.is_dir() or d.name.startswith("ws_"):
            continue
        convs = len(list((d / "conversations").glob("*.db"))) if (d / "conversations").exists() else 0
        total_bytes = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        items.append({"name": d.name, "conversations": convs, "size_mb": round(total_bytes / (1024 * 1024), 2)})
    return items


def collect_overview(include_remote: bool = False) -> dict:
    cfg = agy_sync.load_config()
    backend = agy_sync.get_backend(cfg)
    local_cat = agy_sync.inspect_local_catalog()
    os_key = agy_sync.current_os_key()
    eff_local_projs = agy_sync.load_effective_local_projects(agy_sync.PROJECTS_DIR, os_key)
    staged_manifest = agy_sync.load_json(agy_sync.STAGED_MANIFEST_PATH, {})
    staged_sessions = list((staged_manifest.get("sessions") or {}).values())

    connected = False
    remote_error: Optional[str] = None
    remote_cat: dict = {"projects": {}, "conversations": {}, "workspaces": {}}
    if include_remote:
        ok, msg = backend.check_connection(init_dirs=False, timeout=8)
        connected = ok
        if ok:
            fetched = agy_sync.fetch_remote_catalog(backend, timeout=10)
            if fetched:
                remote_cat = fetched
        else:
            remote_error = msg

    local_projs = local_cat["projects"]
    remote_projs = remote_cat.get("projects") or {}
    local_convs = local_cat["conversations"]
    remote_convs = remote_cat.get("conversations") or {}
    remote_ws = remote_cat.get("workspaces") or {}

    all_cids = sorted(
        set(local_convs.keys()) | set(remote_convs.keys()),
        key=lambda c: max(
            agy_sync._ver_tuple(local_convs.get(c)),
            agy_sync._ver_tuple(remote_convs.get(c)),
        ),
        reverse=True,
    )

    groups: Dict[str, dict] = {}
    for cid in all_cids:
        lc = local_convs.get(cid)
        rc = remote_convs.get(cid)
        pid = (lc or rc).get("project_id") or "_unassigned"
        p_info = local_projs.get(pid) or remote_projs.get(pid) or {}
        p_name = p_info.get("name") or (lc or rc).get("project_name") or "未归类"
        p_uri = p_info.get("folderUri") or (((lc or rc).get("workspace_uris") or [""])[0])

        if pid not in groups:
            lp = str((eff_local_projs.get(pid) or {}).get("local_path", "") or "")
            ws_info = remote_ws.get(pid)
            groups[pid] = {
                "project_id": pid,
                "name": p_name,
                "folder_uri": urllib.parse.unquote(p_uri),
                "local_path": lp,
                "remote_workspace": {
                    "file_count": int(ws_info.get("file_count") or 0),
                    "size_text": agy_sync.fmt_size(int(ws_info.get("total_bytes") or 0)),
                    "updated_at": str(ws_info.get("updated_at") or ""),
                }
                if isinstance(ws_info, dict)
                else None,
                "sessions": [],
            }

        l_ver = agy_sync._ver_tuple(lc)
        r_ver = agy_sync._ver_tuple(rc)
        if lc and not rc:
            sync_state = "local_only"
        elif rc and not lc:
            sync_state = "cloud_only"
        elif l_ver > r_ver:
            sync_state = "local_newer"
        elif r_ver > l_ver:
            sync_state = "cloud_newer"
        else:
            sync_state = "synced"

        best = lc if (lc and l_ver >= r_ver) else (rc or lc)
        groups[pid]["sessions"].append(
            {
                "id": cid,
                "title": best.get("title") or cid[:8],
                "steps": int(best.get("steps") or 0),
                "last_modified_time": str(best.get("last_modified_time") or ""),
                "sync_state": sync_state,
                "has_local": bool(lc),
                "has_cloud": bool(rc),
                "is_active": bool(lc and lc.get("is_active")),
                "cloud_size": agy_sync.fmt_size(int(rc.get("archive_size") or 0)) if rc and rc.get("archive_size") else "",
            }
        )

    grouped_list = sorted(
        groups.values(),
        key=lambda g: max((s["last_modified_time"] for s in g["sessions"]), default=""),
        reverse=True,
    )

    with JOB_LOCK:
        job_summary = {
            "running": JOB_STATE["running"],
            "cancelled": JOB_STATE["cancelled"],
            "action": JOB_STATE["action"],
            "exit_code": JOB_STATE["exit_code"],
            "progress": JOB_STATE["progress"],
            "line_count": len(JOB_STATE["lines"]),
        }

    return {
        "os_key": os_key,
        "platform": "macOS" if platform.system() == "Darwin" else platform.system(),
        "hostname": socket.gethostname(),
        "antigravity_running": local_cat["agy_running"],
        "backend": cfg.get("backend", "ssh"),
        "backend_desc": backend.describe(),
        "ssh_target": cfg.get("ssh_target", ""),
        "ssh_port": int(cfg.get("ssh_port") or 22),
        "ssh_identity": cfg.get("ssh_identity", ""),
        "remote_dir": cfg.get("remote_dir", "~/antigravity-sync-hub"),
        "local_sync_dir": cfg.get("local_sync_dir", ""),
        "workspace_max_mb": int((cfg.get("workspace_sync") or {}).get("max_file_mb") or 50),
        "connected": connected,
        "remote_loaded": include_remote,
        "remote_error": remote_error,
        "groups": grouped_list,
        "counts": {
            "total": len(all_cids),
            "local": len(local_convs),
            "cloud": len(remote_convs),
            "pushable": sum(
                1 for g in grouped_list for s in g["sessions"] if s["sync_state"] in ("local_only", "local_newer")
            ),
            "pullable": sum(
                1 for g in grouped_list for s in g["sessions"] if s["sync_state"] in ("cloud_only", "cloud_newer")
            ),
        },
        "staged": {
            "count": len(staged_sessions),
            "updated_at": staged_manifest.get("updated_at", ""),
            "titles": [s.get("title", s.get("id", "")[:8]) for s in staged_sessions],
        },
        "local_projects": eff_local_projs,
        "backups": _list_backups(),
        "job": job_summary,
    }


def pick_local_folder(prompt_title: str = "选择文件夹") -> dict:
    safe_title = re.sub(r'["\'`\r\n\\]', " ", str(prompt_title or "选择文件夹")).strip()[:80]
    sys_name = platform.system()
    try:
        if sys_name == "Darwin":
            res = subprocess.run(
                ["osascript", "-e", "activate", "-e", f'POSIX path of (choose folder with prompt "{safe_title}")'],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if res.returncode != 0:
                return {"ok": False, "cancelled": True, "path": ""}
            chosen = res.stdout.strip()
            if chosen and chosen != "/":
                chosen = chosen.rstrip("/")
            return {"ok": bool(chosen), "cancelled": not bool(chosen), "path": chosen}

        if sys_name == "Windows":
            ps_script = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$owner = New-Object System.Windows.Forms.Form; "
                "$owner.TopMost = $true; "
                "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                f"$dlg.Description = '{safe_title}'; "
                "$dlg.UseDescriptionForTitle = $true; "
                "$dlg.ShowNewFolderButton = $true; "
                "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }; "
                "$owner.Dispose()"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                **agy_sync._win_no_window_kwargs(),
            )
            chosen = res.stdout.strip()
            if chosen:
                return {"ok": True, "cancelled": False, "path": chosen}
            return {"ok": False, "cancelled": True, "path": ""}

        return {"ok": False, "cancelled": False, "error": "当前系统不支持原生目录选择框，请直接输入路径"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "cancelled": True, "error": "选择目录超时"}
    except Exception as e:
        return {"ok": False, "cancelled": False, "error": f"打开目录选择器失败: {e}"}


def graceful_quit_antigravity() -> dict:
    sys_name = platform.system()
    if sys_name == "Darwin":
        subprocess.run(["osascript", "-e", 'tell application "Antigravity" to quit'], capture_output=True, text=True)
    elif sys_name == "Windows":
        subprocess.run(
            ["taskkill", "/IM", "Antigravity.exe"],
            capture_output=True,
            text=True,
            **agy_sync._win_no_window_kwargs(),
        )
    for _ in range(12):
        if not agy_sync.detect_running_antigravity():
            return {"ok": True, "antigravity_running": False, "message": "Antigravity 已安全关闭。"}
        time.sleep(0.5)
    remaining = agy_sync.detect_running_antigravity()
    return {
        "ok": len(remaining) == 0,
        "antigravity_running": len(remaining) > 0,
        "message": "已发送退出请求，但后台进程尚未完全退出，请手动退出后再刷新。" if remaining else "Antigravity 已关闭。",
    }


def cancel_running_job() -> dict:
    with JOB_LOCK:
        proc: Optional[subprocess.Popen] = JOB_STATE.get("proc")
        if not JOB_STATE["running"] or proc is None:
            return {"ok": False, "message": "当前没有正在运行的任务。"}
        JOB_STATE["cancelled"] = True
        JOB_STATE["lines"].append("[用户操作] 已暂停当前任务（已完成的会话已记入断点，点「▶️ 继续」即可续传）。")
        if JOB_STATE.get("progress") and isinstance(JOB_STATE["progress"], dict):
            JOB_STATE["progress"]["phase"] = "已暂停 · 点击「▶️ 继续 / 续传」即可断点续传"
            for it in JOB_STATE["progress"].get("items", []):
                if it.get("status") in ("pending", "packing", "uploading", "downloading"):
                    it["status"] = "cancelled"
                    it["detail"] = "已暂停 · 可继续"

    def force_terminate(p: subprocess.Popen) -> None:
        try:
            if platform.system() == "Windows":
                subprocess.run(
                    ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                    capture_output=True,
                    **agy_sync._win_no_window_kwargs(),
                )
            else:
                pgid = os.getpgid(p.pid)
                os.killpg(pgid, signal.SIGTERM)
                for _ in range(15):
                    if p.poll() is not None:
                        return
                    time.sleep(0.1)
                os.killpg(pgid, signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

    threading.Thread(target=force_terminate, args=(proc,), daemon=True).start()
    return {"ok": True, "message": "已暂停，可随时点击「▶️ 继续 / 续传」接着传输。"}


def resume_last_job() -> Tuple[bool, str]:
    with JOB_LOCK:
        if JOB_STATE["running"]:
            return False, "当前任务正在运行中。"
        action = JOB_STATE.get("action")
        opts = JOB_STATE.get("last_options")
    if action not in ("push", "pull") or not isinstance(opts, dict):
        return False, "没有可继续的同步任务。"
    return start_sync_job(action, opts)


def start_sync_job(action: str, options: dict) -> Tuple[bool, str]:
    allowed = {"push", "pull", "apply-staged", "clear-staged", "remap", "restore", "test-local"}
    if action not in allowed:
        return False, f"不支持的操作: {action}"

    script_path = HERE / "agy_sync.py"
    if not script_path.exists():
        script_path = SYNC_HOME / "agy_sync.py"

    cmd = [sys.executable, "-u", str(script_path), action]
    if action == "push":
        for cid in options.get("cids") or []:
            c = str(cid).strip()
            if c:
                cmd.extend(["--id", c])
        if options.get("allow_active"):
            cmd.append("--allow-active")
        if options.get("include_workspace"):
            cmd.append("--include-workspace")
    elif action == "pull":
        for cid in options.get("cids") or []:
            c = str(cid).strip()
            if c:
                cmd.extend(["--id", c])
        if options.get("stage"):
            cmd.append("--stage")
        if options.get("include_workspace"):
            cmd.append("--include-workspace")
    elif action == "restore":
        backup_name = str(options.get("backup", "") or "").strip()
        if not backup_name or "/" in backup_name or "\\" in backup_name or ".." in backup_name:
            return False, "无效的备份名称"
        cmd.append(backup_name)

    with JOB_LOCK:
        if JOB_STATE["running"]:
            return False, f"当前任务 ({JOB_STATE['action']}) 正在执行，请先暂停或等待完成。"
        JOB_STATE["running"] = True
        JOB_STATE["cancelled"] = False
        JOB_STATE["action"] = action
        JOB_STATE["last_options"] = dict(options)
        JOB_STATE["exit_code"] = None
        JOB_STATE["proc"] = None
        JOB_STATE["progress"] = None
        JOB_STATE["lines"] = [f"$ agy-sync {' '.join(cmd[3:])}"]

    def worker() -> None:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["AGY_SYNC_PROGRESS"] = "1"
        extra_kw: Dict[str, Any] = dict(agy_sync._win_no_window_kwargs())
        if platform.system() != "Windows":
            extra_kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **extra_kw,
            )
            with JOB_LOCK:
                JOB_STATE["proc"] = proc
            assert proc.stdout is not None
            prefix = agy_sync.PROGRESS_PREFIX
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if line.startswith(prefix):
                    try:
                        p_obj = json.loads(line[len(prefix) :])
                        with JOB_LOCK:
                            if not JOB_STATE["cancelled"]:
                                JOB_STATE["progress"] = p_obj
                    except Exception:
                        pass
                    continue
                with JOB_LOCK:
                    JOB_STATE["lines"].append(line)
                    if len(JOB_STATE["lines"]) > 1200:
                        JOB_STATE["lines"] = JOB_STATE["lines"][-900:]
            rc = proc.wait()
        except Exception as e:
            with JOB_LOCK:
                JOB_STATE["lines"].append(f"[异常] {e}")
            rc = 1
        with JOB_LOCK:
            JOB_STATE["exit_code"] = rc
            JOB_STATE["running"] = False
            JOB_STATE["proc"] = None

    threading.Thread(target=worker, daemon=True).start()
    return True, "任务已启动"


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Antigravity Sync</title>
<style>
  :root {
    --bg: #f6f7f9;
    --card: #ffffff;
    --border: #e5e7eb;
    --hover: #f9fafb;
    --text: #111827;
    --muted: #6b7280;
    --blue: #2563eb;
    --blue-bg: #eff6ff;
    --green: #059669;
    --green-bg: #ecfdf5;
    --amber: #b45309;
    --amber-bg: #fffbeb;
    --red: #dc2626;
    --red-bg: #fef2f2;
    --term-bg: #0f172a;
    --term-fg: #e2e8f0;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0c111d;
      --card: #131926;
      --border: #1f2937;
      --hover: #182032;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --blue: #60a5fa;
      --blue-bg: rgba(59,130,246,0.14);
      --green: #34d399;
      --green-bg: rgba(16,185,129,0.14);
      --amber: #fbbf24;
      --amber-bg: rgba(245,158,11,0.15);
      --red: #f87171;
      --red-bg: rgba(239,68,68,0.14);
      --term-bg: #020617;
      --term-fg: #e2e8f0;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    font-size: 14px;
    line-height: 1.5;
  }
  .wrap { max-width: 880px; margin: 0 auto; padding: 22px 16px 92px; }

  .topbar {
    display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
    margin-bottom: 16px;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .logo {
    width: 34px; height: 34px; border-radius: 10px;
    background: linear-gradient(135deg, #2563eb, #6366f1);
    color: #fff; font-weight: 700; font-size: 14px; display: grid; place-items: center;
  }
  .title { font-size: 17px; font-weight: 700; }
  .os-tag { font-size: 11px; color: var(--muted); background: var(--card); border: 1px solid var(--border); padding: 2px 8px; border-radius: 999px; }

  .status-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .pill {
    display: inline-flex; align-items: center; gap: 5px; font-size: 12px; font-weight: 600;
    padding: 3px 9px; border-radius: 999px; border: 1px solid transparent;
  }
  .pill-ok { background: var(--green-bg); color: var(--green); }
  .pill-warn { background: var(--amber-bg); color: var(--amber); }
  .pill-blue { background: var(--blue-bg); color: var(--blue); }
  .pill-err { background: var(--red-bg); color: var(--red); }
  .pill-gray { background: var(--bg); color: var(--muted); border-color: var(--border); }

  button {
    font-family: inherit; cursor: pointer; border-radius: 9px; border: 1px solid var(--border);
    background: var(--card); color: var(--text); font-size: 13px; font-weight: 600;
    padding: 7px 12px; transition: all 0.14s ease; display: inline-flex; align-items: center; gap: 6px;
  }
  button:hover:not(:disabled) { border-color: var(--blue); color: var(--blue); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary { background: #2563eb; color: #fff; border-color: #2563eb; }
  .btn-primary:hover:not(:disabled) { background: #1d4ed8; border-color: #1d4ed8; color: #fff; }
  .btn-green { background: #059669; color: #fff; border-color: #059669; }
  .btn-green:hover:not(:disabled) { background: #047857; border-color: #047857; color: #fff; }
  .btn-ghost { background: transparent; border-color: transparent; color: var(--muted); padding: 6px 8px; }
  .btn-ghost:hover:not(:disabled) { background: var(--card); color: var(--text); border-color: var(--border); }
  .btn-sm { padding: 4px 9px; font-size: 12px; border-radius: 7px; }
  .btn-danger { color: var(--red); }
  .btn-danger:hover:not(:disabled) { border-color: var(--red); background: var(--red-bg); color: var(--red); }

  .banner {
    display: none; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
    padding: 12px 16px; border-radius: 12px; margin-bottom: 14px; font-size: 13px;
  }
  .banner.show { display: flex; }
  .banner-blue { background: var(--blue-bg); color: var(--blue); border: 1px solid rgba(37,99,235,0.22); }
  .banner-red { background: var(--red-bg); color: var(--red); border: 1px solid rgba(220,38,38,0.22); }

  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 14px;
    overflow: hidden; box-shadow: 0 1px 3px rgba(15,23,42,0.04);
  }

  .progress-card { display: none; margin-bottom: 14px; padding: 14px 16px; }
  .progress-card.show { display: block; }
  .prog-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 10px; }
  .prog-title { font-weight: 700; font-size: 14px; }
  .prog-phase { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .bar-track {
    width: 100%; height: 7px; background: var(--bg); border-radius: 999px; overflow: hidden;
    border: 1px solid var(--border);
  }
  .bar-fill {
    height: 100%; background: linear-gradient(90deg, #2563eb, #10b981); border-radius: 999px;
    transition: width 0.2s ease; width: 0%;
  }
  .bar-fill.err { background: var(--red); }
  .bar-fill.warn { background: var(--amber); }
  .prog-list { margin-top: 12px; display: flex; flex-direction: column; gap: 8px; }
  .prog-item {
    display: grid; grid-template-columns: 1fr 140px 175px; align-items: center; gap: 12px;
    padding: 8px 10px; border-radius: 10px; background: var(--hover); border: 1px solid var(--border);
    font-size: 12.5px;
  }
  @media (max-width: 640px) { .prog-item { grid-template-columns: 1fr; gap: 6px; } }
  .prog-item-name { font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .prog-item-detail { font-size: 11.5px; color: var(--muted); text-align: right; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

  .toolbar {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    padding: 13px 16px; border-bottom: 1px solid var(--border);
  }
  .subbar {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    padding: 9px 16px; background: var(--hover); border-bottom: 1px solid var(--border);
    font-size: 12.5px; color: var(--muted);
  }
  .subbar label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; color: var(--text); font-weight: 500; }
  .filters { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .filter-btn {
    padding: 5px 11px; font-size: 12.5px; border-radius: 999px; border: 1px solid var(--border);
    background: transparent; color: var(--muted);
  }
  .filter-btn.active { background: var(--text); color: var(--card); border-color: var(--text); }
  .sel-links { font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 8px; margin-left: 6px; }
  .sel-links a { color: var(--blue); cursor: pointer; text-decoration: none; font-weight: 600; }
  .sel-links a:hover { text-decoration: underline; }
  .main-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  .project-group { border-bottom: 1px solid var(--border); }
  .project-group:last-child { border-bottom: none; }
  .proj-head {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 11px 16px; background: var(--hover); cursor: pointer; user-select: none;
  }
  .proj-left { display: flex; align-items: center; gap: 10px; min-width: 0; flex-wrap: wrap; }
  .proj-name { font-weight: 700; font-size: 14px; }
  .proj-meta { font-size: 12px; color: var(--muted); }
  .proj-warn { font-size: 11.5px; color: var(--amber); cursor: pointer; text-decoration: underline; }

  .sess-row {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 11px 16px 11px 38px; border-top: 1px solid var(--border);
    transition: background 0.1s;
  }
  .sess-row:hover { background: var(--hover); }
  .sess-left { display: flex; align-items: flex-start; gap: 10px; min-width: 0; flex: 1; }
  .sess-info { min-width: 0; flex: 1; }
  .sess-title {
    font-weight: 600; font-size: 13.5px; color: var(--text);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .sess-sub { font-size: 12px; color: var(--muted); margin-top: 2px; display: flex; gap: 10px; flex-wrap: wrap; }
  .sess-right { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
  input[type="checkbox"] { width: 16px; height: 16px; accent-color: #2563eb; cursor: pointer; margin-top: 2px; flex-shrink: 0; }

  .empty { padding: 40px 20px; text-align: center; color: var(--muted); font-size: 13.5px; }

  .dock {
    position: fixed; left: 0; right: 0; bottom: 0;
    background: var(--card); border-top: 1px solid var(--border);
    box-shadow: 0 -4px 20px rgba(0,0,0,0.06); z-index: 30;
  }
  .dock-inner { max-width: 880px; margin: 0 auto; padding: 10px 16px; }
  .dock-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
  .dock-msg { font-size: 13px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .dock-msg strong { color: var(--text); }
  .log-drawer {
    display: none; margin-top: 10px; background: var(--term-bg); color: var(--term-fg);
    border-radius: 10px; padding: 12px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12px; max-height: 220px; overflow-y: auto; white-space: pre-wrap; word-break: break-word;
  }
  .log-drawer.open { display: block; }

  .modal-mask {
    display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.45);
    z-index: 50; align-items: center; justify-content: center; padding: 16px;
  }
  .modal-mask.open { display: flex; }
  .modal {
    background: var(--card); border: 1px solid var(--border); border-radius: 16px;
    width: 100%; max-width: 660px; max-height: 85vh; overflow-y: auto; padding: 20px 22px;
    box-shadow: 0 20px 50px rgba(0,0,0,0.25);
  }
  .modal-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; }
  .modal-head h2 { margin: 0; font-size: 16px; }
  .sec { padding-top: 14px; margin-top: 14px; border-top: 1px solid var(--border); }
  .sec:first-of-type { border-top: none; margin-top: 0; padding-top: 0; }
  .sec h3 { margin: 0 0 6px; font-size: 14px; }
  .hint { font-size: 12px; color: var(--muted); margin-bottom: 10px; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { padding: 7px 6px; border-bottom: 1px solid var(--border); text-align: left; }
  th { color: var(--muted); font-weight: 600; }
  input[type="text"], input[type="number"], select {
    width: 100%; padding: 7px 9px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
  }
  select { font-family: inherit; font-size: 13px; }
  input:focus, select:focus { outline: none; border-color: var(--blue); }
  .form-grid { display: grid; grid-template-columns: 1fr 110px; gap: 8px; margin-bottom: 8px; }
  .field-lbl { font-size: 11.5px; color: var(--muted); margin-bottom: 3px; }
  .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  .toast {
    position: fixed; right: 18px; bottom: 68px; background: #111827; color: #fff;
    padding: 9px 14px; border-radius: 9px; font-size: 12.5px; box-shadow: 0 8px 24px rgba(0,0,0,0.22);
    opacity: 0; transform: translateY(8px); transition: all 0.18s; pointer-events: none; z-index: 90;
  }
  .toast.show { opacity: 1; transform: translateY(0); }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <div class="logo">AG</div>
      <span class="title">Antigravity Sync</span>
      <span class="os-tag" id="osTag">...</span>
    </div>
    <div class="status-bar">
      <span id="agyPill" class="pill pill-gray">检测中</span>
      <button id="btnQuitAgy" class="btn-sm" style="display:none" onclick="quitAntigravity()">关闭软件</button>
      <span id="hubPill" class="pill pill-gray">连接中...</span>
      <button class="btn-ghost btn-sm" onclick="refreshAll(true)">刷新</button>
      <button class="btn-ghost btn-sm" onclick="openSettings()">⚙️ 设置与备份</button>
      <button class="btn-ghost btn-sm btn-danger" onclick="shutdownServer()">退出</button>
    </div>
  </div>

  <div id="errorBanner" class="banner banner-red">
    <span id="errorBannerText"></span>
    <button class="btn-sm" onclick="openSettings()">去设置同步中心</button>
  </div>
  <div id="stagedBanner" class="banner banner-blue">
    <span id="stagedText"></span>
    <div class="row">
      <button class="btn-primary btn-sm" id="btnApplyStaged" onclick="applyStaged()">一键应用暂存</button>
      <button class="btn-sm" onclick="runSimple('clear-staged')">清空</button>
    </div>
  </div>

  <!-- Per-Session & Workspace Live Progress Card -->
  <div id="progressCard" class="card progress-card">
    <div class="prog-head">
      <div>
        <div class="prog-title" id="progTitle">正在同步...</div>
        <div class="prog-phase" id="progPhase">准备中</div>
      </div>
      <div class="row">
        <button id="btnCancelJob" class="btn-sm btn-danger" style="display:none" onclick="cancelJob()">⏸ 暂停</button>
        <button id="btnResumeJob" class="btn-sm btn-primary" style="display:none" onclick="resumeJob()">▶️ 继续 / 续传</button>
        <button id="btnHideProg" class="btn-ghost btn-sm" style="display:none" onclick="hideProgress()">隐藏</button>
      </div>
    </div>
    <div class="bar-track"><div id="overallBar" class="bar-fill"></div></div>
    <div id="progList" class="prog-list"></div>
  </div>

  <!-- Main Workspace -->
  <div class="card">
    <div class="toolbar">
      <div class="filters">
        <button class="filter-btn active" data-f="all" onclick="setFilter('all', this)">全部 <span id="cntAll"></span></button>
        <button class="filter-btn" data-f="push" onclick="setFilter('push', this)">可推送 <span id="cntPush"></span></button>
        <button class="filter-btn" data-f="pull" onclick="setFilter('pull', this)">可拉取 <span id="cntPull"></span></button>
        <span class="sel-links">
          <a onclick="selectIdle()">全选空闲</a> · <a onclick="clearSelection()">清空</a>
        </span>
      </div>
      <div class="main-actions">
        <button class="btn-primary" id="btnPush" disabled onclick="pushSelected()">⬆️ 推送选中</button>
        <button class="btn-green" id="btnPull" disabled onclick="pullSelected()">⬇️ 拉取选中</button>
      </div>
    </div>
    <div class="subbar">
      <label>
        <input type="checkbox" id="optIncludeWorkspace" />
        同时增量同步工作区文件（可选 · 自动过滤缓存/超大文件，覆盖前自动备份，不删本机独有文件）
      </label>
    </div>
    <div id="groupsContainer"><div class="empty">正在读取本机与同步中心会话...</div></div>
  </div>
</div>

<!-- Compact Bottom Dock -->
<div class="dock">
  <div class="dock-inner">
    <div class="dock-bar">
      <div class="dock-msg" id="dockMsg">空闲会话无需关闭软件即可推送；拉取时若软件运行中会自动安全暂存。</div>
      <div class="row">
        <button class="btn-ghost btn-sm" onclick="toggleLogs()" id="btnToggleLog">查看日志</button>
      </div>
    </div>
    <div id="logDrawer" class="log-drawer"></div>
  </div>
</div>

<!-- Pull Directory Picker Modal -->
<div id="pullDirModal" class="modal-mask" onclick="if(event.target===this) closePullDirModal()">
  <div class="modal" style="max-width:600px">
    <div class="modal-head">
      <h2>📁 选择拉取项目的本机目录</h2>
      <button class="btn-ghost btn-sm" onclick="closePullDirModal()">✕ 取消</button>
    </div>
    <div class="hint">
      为以下项目指定本机文件夹，系统会<b>只保存在当前电脑并自动记住</b>（Mac 与多台 Windows 互传均适用，下次拉取不再询问）。
    </div>
    <div id="pullDirList" style="display:flex; flex-direction:column; gap:10px; margin:12px 0 18px"></div>
    <div class="row" style="justify-content:flex-end">
      <button class="btn-sm" onclick="closePullDirModal()">取消</button>
      <button class="btn-primary" id="btnConfirmPullDir" onclick="confirmPullWithDirs()">保存目录并开始拉取</button>
    </div>
  </div>
</div>

<!-- Settings & Backups Modal -->
<div id="settingsModal" class="modal-mask" onclick="if(event.target===this) closeSettings()">
  <div class="modal">
    <div class="modal-head">
      <h2>⚙️ 设置与备份</h2>
      <button class="btn-ghost btn-sm" onclick="closeSettings()">✕ 关闭</button>
    </div>

    <div class="sec">
      <h3>🔌 同步后端设置</h3>
      <div class="hint">支持免密 SSH 服务器（推荐，内网秒传）或本地/挂载目录（NAS、iCloud、OneDrive、Google Drive 桌面目录、U盘）。</div>
      <div style="margin-bottom:10px">
        <div class="field-lbl">后端类型</div>
        <select id="backendTypeSelect" onchange="toggleBackendFields()">
          <option value="ssh">SSH 服务器（原生 OpenSSH，无需第三方工具）</option>
          <option value="local">本地 / 网盘挂载目录（NAS / iCloud / OneDrive / Drive 桌面目录）</option>
        </select>
      </div>

      <div id="sshFields">
        <div class="form-grid">
          <div>
            <div class="field-lbl">SSH 目标（user@host 或 ~/.ssh/config 别名）</div>
            <input type="text" id="sshTargetInput" placeholder="user@your-server" />
          </div>
          <div>
            <div class="field-lbl">端口</div>
            <input type="number" id="sshPortInput" value="22" />
          </div>
        </div>
        <div class="form-grid" style="grid-template-columns:1fr 1fr">
          <div>
            <div class="field-lbl">服务器存放目录</div>
            <input type="text" id="sshDirInput" placeholder="~/antigravity-sync-hub" />
          </div>
          <div>
            <div class="field-lbl">私钥路径（可选，留空用默认 SSH 配置）</div>
            <input type="text" id="sshKeyInput" placeholder="留空自动使用 ~/.ssh/config" />
          </div>
        </div>
      </div>

      <div id="localFields" style="display:none; margin-bottom:8px">
        <div class="field-lbl">本地 / 共享挂载同步目录</div>
        <div class="row">
          <input type="text" id="localDirInput" placeholder="例如 /Users/you/Library/CloudStorage/OneDrive/antigravity-sync" style="flex:1" />
          <button class="btn-sm" onclick="pickFolderInto(document.getElementById('localDirInput'), '选择用于中转同步的共享文件夹')">📂 选择</button>
        </div>
      </div>

      <div class="row" style="justify-content:space-between; margin-top:8px">
        <div class="row" style="font-size:12px; color:var(--muted)">
          <span>工作区单文件上限 (MB):</span>
          <input type="number" id="wsMaxMbInput" value="50" style="width:76px" />
        </div>
        <button class="btn-primary btn-sm" onclick="saveBackendConfig()">测试连接并保存</button>
      </div>
    </div>

    <div class="sec">
      <h3>📁 本机项目目录（仅保存在当前电脑）</h3>
      <div class="hint">每个项目在当前电脑的文件夹位置（Mac 与多台 Windows 互传均适用）。修改后点「保存目录」自动记住。</div>
      <table>
        <thead><tr><th style="width:24%">项目名称</th><th style="width:62%">本机文件夹路径</th><th style="width:14%"></th></tr></thead>
        <tbody id="localProjectsBody"></tbody>
      </table>
      <div class="row" style="margin-top:10px; justify-content:flex-end">
        <button class="btn-sm" onclick="runSimple('remap'); closeSettings();">立即重映射本机路径</button>
        <button class="btn-primary btn-sm" onclick="saveSettingsProjects()">保存目录</button>
      </div>
    </div>

    <div class="sec">
      <h3>🛟 本地回滚备份（每次导入前自动留档，保留最近 5 份）</h3>
      <table>
        <thead><tr><th>备份时间</th><th>对话数</th><th>大小</th><th></th></tr></thead>
        <tbody id="backupsBody"></tbody>
      </table>
      <div class="row" style="margin-top:10px">
        <button class="btn-sm" onclick="runSimple('test-local'); closeSettings();">🧪 运行离线自检</button>
      </div>
    </div>
  </div>
</div>

<div id="toast" class="toast"></div>

<script>
const TOKEN = "__SESSION_TOKEN__";
let state = null;
let currentFilter = "all";
const selectedIds = new Set();
let pollTimer = null;
let logOffset = 0;
let pendingPull = null;

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(window._t);
  window._t = setTimeout(() => el.classList.remove("show"), 2600);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}

function fmtTime(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso.replace(" ", "T"));
    if (isNaN(d.getTime())) return iso.slice(0, 16);
    const pad = n => String(n).padStart(2, "0");
    return `${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  } catch { return iso.slice(0, 16); }
}

async function apiGet(url) {
  const r = await fetch(url, { cache: "no-store" });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

async function apiPost(url, body = {}) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Sync-Token": TOKEN },
    body: JSON.stringify(body),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || d.message || `HTTP ${r.status}`);
  return d;
}

function allSessions() { return state ? state.groups.flatMap(g => g.sessions) : []; }

function visibleSessions(group) {
  return group.sessions.filter(s => {
    if (currentFilter === "push") return s.has_local && s.sync_state !== "cloud_newer";
    if (currentFilter === "pull") return s.has_cloud && s.sync_state !== "local_newer";
    return true;
  });
}

function stateBadge(s) {
  const map = {
    local_only:  ["仅本机",   "pill-blue"],
    local_newer: ["本机较新", "pill-blue"],
    cloud_only:  ["仅远端",   "pill-ok"],
    cloud_newer: ["远端较新", "pill-ok"],
    synced:      ["已同步",   "pill-gray"],
  };
  const [label, cls] = map[s.sync_state] || ["未知", "pill-gray"];
  let html = `<span class="pill ${cls}">${label}</span>`;
  if (s.is_active) html = `<span class="pill pill-warn" title="该会话正在活跃运行中，建议等空闲后再推送">活跃中</span>` + html;
  return html;
}

function renderProgress(prog, running, cancelled, exitCode) {
  const card = document.getElementById("progressCard");
  if (!prog || !prog.items || !prog.items.length) {
    if (!running) card.classList.remove("show");
    return;
  }
  card.classList.add("show");
  const modeLabel = prog.mode === "push" ? "推送" : (prog.mode === "stage" ? "暂存拉取" : "拉取");
  document.getElementById("progTitle").textContent =
    `${modeLabel}进度 (${prog.done_count} / ${prog.total_count}) · ${prog.overall_pct}%`;
  document.getElementById("progPhase").textContent = prog.phase || "";

  const bar = document.getElementById("overallBar");
  bar.style.width = `${prog.overall_pct}%`;
  bar.className = "bar-fill" + (cancelled ? " warn" : (exitCode && exitCode !== 0 ? " err" : ""));

  const canResume = !running && (cancelled || (exitCode !== null && exitCode !== undefined && exitCode !== 0));
  document.getElementById("btnCancelJob").style.display = running ? "inline-flex" : "none";
  document.getElementById("btnResumeJob").style.display = canResume ? "inline-flex" : "none";
  document.getElementById("btnHideProg").style.display = running ? "none" : "inline-flex";

  document.getElementById("progList").innerHTML = prog.items.map(it => {
    const cls = it.status === "error" ? "err" : (it.status === "cancelled" ? "warn" : "");
    const icon = {
      done: "✓ ", skipped: "⏭ ", error: "✕ ", cancelled: "⏸ ",
      uploading: "⬆️ ", downloading: "⬇️ ", packing: "📦 ", applying: "⚙️ ", pending: "· "
    }[it.status] || "";
    return `
      <div class="prog-item">
        <div class="prog-item-name" title="${esc(it.title)}">${icon}${esc(it.title)}</div>
        <div class="bar-track"><div class="bar-fill ${cls}" style="width:${it.pct}%"></div></div>
        <div class="prog-item-detail" title="${esc(it.detail)}">${esc(it.detail || (it.pct + "%"))}</div>
      </div>
    `;
  }).join("");
}

function hideProgress() { document.getElementById("progressCard").classList.remove("show"); }

function renderOverview(st) {
  state = st;
  document.getElementById("osTag").textContent = `${st.platform} · ${st.hostname}`;

  const agyPill = document.getElementById("agyPill");
  const btnQuit = document.getElementById("btnQuitAgy");
  if (st.antigravity_running) {
    agyPill.className = "pill pill-warn";
    agyPill.textContent = "Antigravity 运行中";
    btnQuit.style.display = "inline-flex";
  } else {
    agyPill.className = "pill pill-ok";
    agyPill.textContent = "Antigravity 已关闭";
    btnQuit.style.display = "none";
  }

  const hubPill = document.getElementById("hubPill");
  const bkTag = st.backend === "local" ? "本地目录" : "SSH";
  if (!st.remote_loaded) {
    hubPill.className = "pill pill-gray";
    hubPill.textContent = `连接 ${bkTag}...`;
  } else if (st.connected) {
    hubPill.className = "pill pill-ok";
    hubPill.textContent = `${bkTag} 已连接 (${st.counts.cloud})`;
  } else {
    hubPill.className = "pill pill-err";
    hubPill.textContent = `${bkTag} 未连接`;
  }

  const errB = document.getElementById("errorBanner");
  if (st.remote_error) {
    document.getElementById("errorBannerText").textContent = st.remote_error;
    errB.classList.add("show");
  } else {
    errB.classList.remove("show");
  }

  const stB = document.getElementById("stagedBanner");
  if (st.staged && st.staged.count > 0) {
    document.getElementById("stagedText").textContent =
      `📦 暂存区已有 ${st.staged.count} 个待导入会话（${st.staged.titles.slice(0,3).join("、")}${st.staged.count > 3 ? " 等" : ""}）`;
    document.getElementById("btnApplyStaged").textContent =
      st.antigravity_running ? "关闭软件后点此应用" : "一键应用暂存";
    stB.classList.add("show");
  } else {
    stB.classList.remove("show");
  }

  document.getElementById("cntAll").textContent = `(${st.counts.total})`;
  document.getElementById("cntPush").textContent = st.counts.pushable ? `(${st.counts.pushable})` : "";
  document.getElementById("cntPull").textContent = st.counts.pullable ? `(${st.counts.pullable})` : "";

  if (st.job && st.job.progress) renderProgress(st.job.progress, st.job.running, st.job.cancelled, st.job.exit_code);
  if (st.job && st.job.running && !pollTimer) startPoll();

  renderGroups();
  renderSettingsData();
  updateActionButtons();
}

function renderGroups() {
  const box = document.getElementById("groupsContainer");
  if (!state || !state.groups.length) {
    box.innerHTML = `<div class="empty">暂无本地或远端会话记录</div>`;
    return;
  }
  const htmlParts = [];
  for (const g of state.groups) {
    const list = visibleSessions(g);
    if (!list.length) continue;
    const idleIds = list.filter(s => !s.is_active).map(s => s.id);
    const allChecked = idleIds.length > 0 && idleIds.every(id => selectedIds.has(id));
    const shortPath = g.local_path
      ? (g.local_path.length > 34 ? "…" + g.local_path.slice(-32) : g.local_path)
      : "";
    const wsBadge = g.remote_workspace
      ? `<span class="pill pill-gray" title="远端已存档工作区文件（更新于 ${esc(g.remote_workspace.updated_at)}）">📦 工作区 ${g.remote_workspace.file_count} 文件 · ${esc(g.remote_workspace.size_text)}</span>`
      : "";
    const pathAction = g.project_id === "_unassigned"
      ? ""
      : (g.local_path
          ? `<span class="proj-meta" title="${esc(g.local_path)}">📂 ${esc(shortPath)}</span> <a class="proj-warn" style="color:var(--blue)" onclick="event.stopPropagation(); quickPickProjectDir('${esc(g.project_id)}', '${esc(g.name)}')">改目录</a>`
          : `<a class="proj-warn" onclick="event.stopPropagation(); quickPickProjectDir('${esc(g.project_id)}', '${esc(g.name)}')">📂 选择本机目录</a>`);
    htmlParts.push(`
      <div class="project-group">
        <div class="proj-head" onclick="toggleProject('${esc(g.project_id)}')">
          <div class="proj-left">
            <input type="checkbox" ${allChecked ? "checked" : ""} onclick="event.stopPropagation(); toggleProject('${esc(g.project_id)}')" />
            <span class="proj-name">📁 ${esc(g.name)}</span>
            <span class="proj-meta">${list.length} 个会话</span>
            ${wsBadge}
          </div>
          <div class="row" style="gap:8px">${pathAction}</div>
        </div>
        ${list.map(s => `
          <div class="sess-row">
            <div class="sess-left">
              <input type="checkbox" ${selectedIds.has(s.id) ? "checked" : ""} onchange="toggleSession('${esc(s.id)}', this.checked)" />
              <div class="sess-info">
                <div class="sess-title" title="${esc(s.title)}">${esc(s.title)}</div>
                <div class="sess-sub">
                  <span>#${esc(s.id.slice(0,8))}</span>
                  <span>${s.steps} 步</span>
                  <span>${fmtTime(s.last_modified_time)}</span>
                  ${s.cloud_size ? `<span>远端 ${esc(s.cloud_size)}</span>` : ""}
                </div>
              </div>
            </div>
            <div class="sess-right">${stateBadge(s)}</div>
          </div>
        `).join("")}
      </div>
    `);
  }
  box.innerHTML = htmlParts.length ? htmlParts.join("") : `<div class="empty">当前筛选条件下没有会话</div>`;
}

function toggleSession(cid, checked) {
  if (checked) selectedIds.add(cid); else selectedIds.delete(cid);
  renderGroups();
  updateActionButtons();
}

function toggleProject(pid) {
  const g = state.groups.find(x => x.project_id === pid);
  if (!g) return;
  const list = visibleSessions(g);
  const safeIds = list.filter(s => !s.is_active).map(s => s.id);
  const targets = safeIds.length ? safeIds : list.map(s => s.id);
  const allOn = targets.every(id => selectedIds.has(id));
  targets.forEach(id => allOn ? selectedIds.delete(id) : selectedIds.add(id));
  renderGroups();
  updateActionButtons();
}

function selectIdle() {
  selectedIds.clear();
  for (const g of state.groups) {
    for (const s of visibleSessions(g)) { if (!s.is_active) selectedIds.add(s.id); }
  }
  renderGroups();
  updateActionButtons();
}

function clearSelection() { selectedIds.clear(); renderGroups(); updateActionButtons(); }

function setFilter(f, btn) {
  currentFilter = f;
  document.querySelectorAll(".filter-btn").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  renderGroups();
  updateActionButtons();
}

function updateActionButtons() {
  const busy = state && state.job && state.job.running;
  const ok = state && (!state.remote_loaded || state.connected);
  const picked = allSessions().filter(s => selectedIds.has(s.id));
  const pushable = picked.filter(s => s.has_local);
  const pullable = picked.filter(s => s.has_cloud);

  const btnPush = document.getElementById("btnPush");
  const btnPull = document.getElementById("btnPull");
  btnPush.disabled = busy || !ok || pushable.length === 0;
  btnPush.textContent = pushable.length ? `⬆️ 推送选中 (${pushable.length})` : "⬆️ 推送选中";

  btnPull.disabled = busy || !ok || pullable.length === 0;
  if (state && state.antigravity_running) {
    btnPull.textContent = pullable.length ? `📦 暂存拉取 (${pullable.length})` : "📦 暂存拉取";
  } else {
    btnPull.textContent = pullable.length ? `⬇️ 拉取选中 (${pullable.length})` : "⬇️ 拉取选中";
  }
}

async function pickFolderInto(inputEl, title) {
  toast("请在弹出的系统窗口中选择文件夹...");
  try {
    const res = await apiPost("/api/pick-folder", { title });
    if (res.ok && res.path) { inputEl.value = res.path; toast("已选择目录"); }
    else if (res.error) { toast(res.error); }
  } catch (e) { toast("打开目录选择器失败: " + e.message); }
}

async function quickPickProjectDir(pid, name) {
  toast(`请在弹窗中为「${name}」选择本机文件夹...`);
  try {
    const res = await apiPost("/api/pick-folder", { title: `选择项目 ${name} 的本机文件夹` });
    if (!res.ok || !res.path) { if (res.error) toast(res.error); return; }
    const projects = {};
    projects[pid] = { name, local_path: res.path };
    await apiPost("/api/local-projects", { projects });
    toast(`已记住「${name}」本机目录`);
    await refreshAll(false);
  } catch (e) { toast("设置目录失败: " + e.message); }
}

async function pushSelected() {
  const picked = allSessions().filter(s => selectedIds.has(s.id) && s.has_local);
  if (!picked.length) return;
  const include_workspace = document.getElementById("optIncludeWorkspace").checked;
  const actives = picked.filter(s => s.is_active);
  let allow_active = false;
  if (actives.length) {
    const names = actives.map(s => s.title).join("、");
    const ok = confirm(
      `注意：你勾选了 ${actives.length} 个正在活跃运行中的会话（${names}）。\n\n` +
      `保守建议：取消勾选它们，只推送空闲会话。\n` +
      `点击「确定」将以只读热快照推送，点击「取消」返回重新选择。`
    );
    if (!ok) return;
    allow_active = true;
  }
  await runJob("push", { cids: picked.map(s => s.id), allow_active, include_workspace });
}

async function pullSelected() {
  const picked = allSessions().filter(s => selectedIds.has(s.id) && s.has_cloud);
  if (!picked.length) return;
  const stage = Boolean(state && state.antigravity_running);
  const include_workspace = document.getElementById("optIncludeWorkspace").checked;
  const cids = picked.map(s => s.id);

  const involvedGroups = [];
  for (const g of state.groups) {
    if (g.project_id === "_unassigned") continue;
    if (g.sessions.some(s => selectedIds.has(s.id) && s.has_cloud)) involvedGroups.push(g);
  }
  if (involvedGroups.some(g => !g.local_path)) {
    openPullDirModal(involvedGroups, { cids, stage, include_workspace });
    return;
  }
  await runJob("pull", { cids, stage, include_workspace });
}

function openPullDirModal(groups, pullOpts) {
  pendingPull = pullOpts;
  document.getElementById("pullDirList").innerHTML = groups.map(g => `
    <div style="padding:10px 12px; border:1px solid var(--border); border-radius:10px; background:var(--hover)" data-pid="${esc(g.project_id)}" data-name="${esc(g.name)}">
      <div style="font-weight:700; font-size:13px; margin-bottom:6px">📁 ${esc(g.name)} ${g.local_path ? '<span class="pill pill-ok">已记住</span>' : '<span class="pill pill-warn">待选择</span>'}</div>
      <div class="row">
        <input type="text" class="pull-dir-input" value="${esc(g.local_path || "")}" placeholder="点击右侧选择文件夹，或粘贴本机路径" style="flex:1" />
        <button class="btn-sm" onclick="pickFolderInto(this.previousElementSibling, '选择项目 ${esc(g.name)} 的本机文件夹')">📂 选择文件夹</button>
      </div>
    </div>
  `).join("");
  document.getElementById("btnConfirmPullDir").textContent = pullOpts.stage ? "保存目录并暂存拉取" : "保存目录并开始拉取";
  document.getElementById("pullDirModal").classList.add("open");
}

function closePullDirModal() { document.getElementById("pullDirModal").classList.remove("open"); pendingPull = null; }

async function confirmPullWithDirs() {
  if (!pendingPull) return;
  const projects = {};
  for (const row of document.querySelectorAll("#pullDirList > div")) {
    const pid = row.getAttribute("data-pid");
    const name = row.getAttribute("data-name");
    const lp = row.querySelector(".pull-dir-input").value.trim();
    if (pid && lp) projects[pid] = { name, local_path: lp };
  }
  const opts = pendingPull;
  closePullDirModal();
  try {
    if (Object.keys(projects).length) {
      await apiPost("/api/local-projects", { projects });
      toast("已记住本机项目目录");
    }
    await runJob("pull", opts);
  } catch (e) { toast("保存目录失败: " + e.message); }
}

async function applyStaged() {
  if (state && state.antigravity_running) {
    toast("请先点击顶部「关闭软件」彻底退出 Antigravity，再一键应用暂存。");
    return;
  }
  await runJob("apply-staged", {});
}

async function cancelJob() {
  try {
    document.getElementById("btnCancelJob").disabled = true;
    const res = await apiPost("/api/cancel");
    toast(res.message);
  } catch (e) { toast("暂停失败: " + e.message); }
  finally { document.getElementById("btnCancelJob").disabled = false; }
}

async function resumeJob() {
  try {
    logOffset = 0;
    document.getElementById("logDrawer").textContent = "";
    document.getElementById("dockMsg").innerHTML = `<strong>正在断点续传...</strong>`;
    await apiPost("/api/resume");
    if (state) state.job.running = true;
    updateActionButtons();
    startPoll();
  } catch (e) { toast("继续失败: " + e.message); }
}

async function runSimple(action, options = {}) { await runJob(action, options); }

async function runJob(action, options = {}) {
  try {
    logOffset = 0;
    document.getElementById("logDrawer").textContent = "";
    document.getElementById("dockMsg").innerHTML = `<strong>正在执行 ${esc(action)} ...</strong>`;
    await apiPost("/api/run", { action, options });
    if (state) state.job.running = true;
    updateActionButtons();
    startPoll();
  } catch (e) { toast("启动失败: " + e.message); }
}

function startPoll() {
  clearInterval(pollTimer);
  const tick = async () => {
    try {
      const d = await apiGet(`/api/job?offset=${logOffset}`);
      const drawer = document.getElementById("logDrawer");
      if (d.lines && d.lines.length) {
        drawer.textContent += d.lines.join("\n") + "\n";
        drawer.scrollTop = drawer.scrollHeight;
        logOffset = d.next_offset;
        const last = d.lines[d.lines.length - 1];
        if (last) document.getElementById("dockMsg").textContent = last;
      }
      if (d.progress) renderProgress(d.progress, d.running, d.cancelled, d.exit_code);
      if (!d.running) {
        clearInterval(pollTimer);
        pollTimer = null;
        if (state && state.job) {
          state.job.running = false;
          state.job.cancelled = d.cancelled;
          state.job.exit_code = d.exit_code;
        }
        updateActionButtons();
        if (d.cancelled) {
          document.getElementById("dockMsg").innerHTML = `<strong style="color:var(--amber)">⏸ 已暂停 · 点上方「▶️ 继续 / 续传」即可接着传</strong>`;
        } else if (d.exit_code === 0) {
          document.getElementById("dockMsg").innerHTML = `<strong>✓ ${esc(d.action)} 已完成</strong>`;
          toast("操作成功完成！");
        } else {
          document.getElementById("dockMsg").innerHTML = `<strong style="color:var(--red)">✕ ${esc(d.action)} 中断或失败 · 点「▶️ 继续 / 续传」重试</strong>`;
          drawer.classList.add("open");
          document.getElementById("btnToggleLog").textContent = "收起日志";
        }
        await refreshAll(true);
      }
    } catch { clearInterval(pollTimer); pollTimer = null; }
  };
  tick();
  pollTimer = setInterval(tick, 300);
}

function toggleLogs() {
  const drawer = document.getElementById("logDrawer");
  const open = drawer.classList.toggle("open");
  document.getElementById("btnToggleLog").textContent = open ? "收起日志" : "查看日志";
}

async function quitAntigravity() {
  if (!confirm("确认关闭 Antigravity？（若里面有未用 tmux 托管的远程任务，关闭会中断它；仅推送空闲会话无需关闭软件。）")) return;
  toast("正在发送优雅关闭指令...");
  try {
    const res = await apiPost("/api/quit-antigravity");
    toast(res.message);
    await refreshAll(false);
  } catch (e) { toast("关闭失败: " + e.message); }
}

function toggleBackendFields() {
  const bk = document.getElementById("backendTypeSelect").value;
  document.getElementById("sshFields").style.display = bk === "ssh" ? "block" : "none";
  document.getElementById("localFields").style.display = bk === "local" ? "block" : "none";
}

function openSettings() { document.getElementById("settingsModal").classList.add("open"); }
function closeSettings() { document.getElementById("settingsModal").classList.remove("open"); }

function renderSettingsData() {
  if (!state) return;
  const modalOpen = document.getElementById("settingsModal").classList.contains("open");
  if (!modalOpen) {
    document.getElementById("backendTypeSelect").value = state.backend || "ssh";
    document.getElementById("sshTargetInput").value = state.ssh_target || "";
    document.getElementById("sshPortInput").value = state.ssh_port || 22;
    document.getElementById("sshDirInput").value = state.remote_dir || "~/antigravity-sync-hub";
    document.getElementById("sshKeyInput").value = state.ssh_identity || "";
    document.getElementById("localDirInput").value = state.local_sync_dir || "";
    document.getElementById("wsMaxMbInput").value = state.workspace_max_mb || 50;
    toggleBackendFields();

    const tbody = document.getElementById("localProjectsBody");
    const projGroups = (state.groups || []).filter(g => g.project_id !== "_unassigned");
    tbody.innerHTML = "";
    if (!projGroups.length) {
      tbody.innerHTML = `<tr><td colspan="3" style="color:var(--muted)">暂无已知项目</td></tr>`;
    } else {
      projGroups.forEach(g => {
        const tr = document.createElement("tr");
        tr.setAttribute("data-pid", g.project_id);
        tr.setAttribute("data-name", g.name);
        tr.innerHTML = `
          <td><strong>${esc(g.name)}</strong></td>
          <td><input type="text" class="lp-input" value="${esc(g.local_path || "")}" placeholder="点击右侧选择文件夹" /></td>
          <td><button class="btn-sm" onclick="pickFolderInto(this.closest('tr').querySelector('.lp-input'), '选择项目 ${esc(g.name)} 的本机文件夹')">📂 选择</button></td>
        `;
        tbody.appendChild(tr);
      });
    }
  }
  const bb = document.getElementById("backupsBody");
  if (!state.backups.length) {
    bb.innerHTML = `<tr><td colspan="4" style="color:var(--muted)">暂无自动备份（首次导入会话时自动生成）</td></tr>`;
  } else {
    bb.innerHTML = state.backups.map(b => `
      <tr>
        <td><code>${esc(b.name)}</code></td>
        <td>${b.conversations}</td>
        <td>${b.size_mb} MB</td>
        <td><button class="btn-sm" onclick="restoreBackup('${esc(b.name)}')">恢复</button></td>
      </tr>`).join("");
  }
}

async function saveBackendConfig() {
  const payload = {
    backend: document.getElementById("backendTypeSelect").value,
    ssh_target: document.getElementById("sshTargetInput").value.trim(),
    ssh_port: parseInt(document.getElementById("sshPortInput").value, 10) || 22,
    remote_dir: document.getElementById("sshDirInput").value.trim(),
    ssh_identity: document.getElementById("sshKeyInput").value.trim(),
    local_sync_dir: document.getElementById("localDirInput").value.trim(),
    workspace_max_mb: parseInt(document.getElementById("wsMaxMbInput").value, 10) || 50,
  };
  toast("正在测试连接...");
  try {
    const res = await apiPost("/api/backend-config", payload);
    toast(res.connected ? "连接成功，配置已保存！" : `已保存，但连接失败: ${res.message}`);
    refreshAll(true);
  } catch (e) { toast("保存失败: " + e.message); }
}

async function saveSettingsProjects() {
  const projects = {};
  for (const tr of document.querySelectorAll("#localProjectsBody tr[data-pid]")) {
    projects[tr.getAttribute("data-pid")] = {
      name: tr.getAttribute("data-name"),
      local_path: tr.querySelector(".lp-input").value.trim(),
    };
  }
  try {
    await apiPost("/api/local-projects", { projects });
    toast("本机项目目录已保存并记住！");
    refreshAll(false);
  } catch (e) { toast("保存失败: " + e.message); }
}

async function restoreBackup(name) {
  if (!confirm(`确认将本机对话恢复到备份 ${name}？请先关闭 Antigravity。`)) return;
  closeSettings();
  await runJob("restore", { backup: name });
}

async function shutdownServer() {
  if (!confirm("关闭本地同步面板服务？")) return;
  try {
    await apiPost("/api/shutdown");
    document.body.innerHTML = `<div style="max-width:420px;margin:90px auto;text-align:center;color:#6b7280">
      <h2 style="color:inherit">面板服务已关闭</h2><p>可以安全关闭此页面了。</p></div>`;
  } catch (e) { toast("关闭失败: " + e.message); }
}

async function refreshAll(includeRemote = true) {
  try {
    const fast = await apiGet("/api/overview?include_remote=0");
    renderOverview(fast);
    if (includeRemote) {
      const full = await apiGet("/api/overview?include_remote=1");
      renderOverview(full);
    }
  } catch (e) { toast("刷新失败: " + e.message); }
}

refreshAll(true);
</script>
</body>
</html>
"""


class SyncUIHandler(BaseHTTPRequestHandler):
    server_port: int = 18765

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _valid_host(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        return host in (f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}")

    def _send_json(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 1024 * 1024:
            return {}
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def _check_csrf(self) -> bool:
        return secrets.compare_digest(self.headers.get("X-Sync-Token", ""), SESSION_TOKEN)

    def do_GET(self) -> None:
        if not self._valid_host():
            self._send_json({"error": "Invalid Host header"}, status=HTTPStatus.FORBIDDEN)
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            html = HTML_TEMPLATE.replace("__SESSION_TOKEN__", SESSION_TOKEN).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/ping":
            self._send_json({"app": "antigravity-sync", "port": self.server_port})
            return

        if parsed.path in ("/api/overview", "/api/status"):
            qs = urllib.parse.parse_qs(parsed.query)
            inc = qs.get("include_remote", ["0"])[0] == "1"
            self._send_json(collect_overview(include_remote=inc))
            return

        if parsed.path == "/api/job":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                offset = max(0, int(qs.get("offset", ["0"])[0]))
            except ValueError:
                offset = 0
            with JOB_LOCK:
                lines = JOB_STATE["lines"][offset:]
                payload = {
                    "running": JOB_STATE["running"],
                    "cancelled": JOB_STATE["cancelled"],
                    "action": JOB_STATE["action"],
                    "exit_code": JOB_STATE["exit_code"],
                    "progress": JOB_STATE["progress"],
                    "lines": lines,
                    "next_offset": offset + len(lines),
                }
            self._send_json(payload)
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._valid_host() or not self._check_csrf():
            self._send_json({"error": "CSRF token validation failed"}, status=HTTPStatus.FORBIDDEN)
            return
        parsed = urllib.parse.urlparse(self.path)
        body = self._read_json_body()

        if parsed.path in ("/api/backend-config", "/api/ssh-config"):
            cfg = agy_sync.load_config()
            bk = str(body.get("backend") or cfg.get("backend") or "ssh").strip().lower()
            if bk not in ("ssh", "local"):
                self._send_json({"error": "不支持的后端类型"}, status=HTTPStatus.BAD_REQUEST)
                return
            cfg["backend"] = bk
            if "ssh_target" in body:
                cfg["ssh_target"] = str(body.get("ssh_target") or "").strip()
            if "ssh_port" in body:
                cfg["ssh_port"] = int(body.get("ssh_port") or 22)
            if "remote_dir" in body:
                cfg["remote_dir"] = str(body.get("remote_dir") or "").strip() or "~/antigravity-sync-hub"
            if "ssh_identity" in body:
                cfg["ssh_identity"] = str(body.get("ssh_identity") or "").strip()
            if "local_sync_dir" in body:
                cfg["local_sync_dir"] = str(body.get("local_sync_dir") or "").strip()
            if "workspace_max_mb" in body:
                cfg.setdefault("workspace_sync", {})["max_file_mb"] = max(1, int(body.get("workspace_max_mb") or 50))
            agy_sync.save_json(agy_sync.CONFIG_PATH, cfg)
            ok, msg = agy_sync.get_backend(cfg).check_connection(init_dirs=True)
            self._send_json({"ok": True, "connected": ok, "message": msg})
            return

        if parsed.path == "/api/pick-folder":
            title = str(body.get("title", "") or "选择项目文件夹")
            self._send_json(pick_local_folder(title))
            return

        if parsed.path == "/api/local-projects":
            projs = body.get("projects")
            if not isinstance(projs, dict):
                self._send_json({"error": "projects 必须为对象"}, status=HTTPStatus.BAD_REQUEST)
                return
            saved = agy_sync.save_local_projects_map(projs)
            self._send_json({"ok": True, "projects": saved})
            return

        if parsed.path == "/api/quit-antigravity":
            self._send_json(graceful_quit_antigravity())
            return

        if parsed.path == "/api/cancel":
            self._send_json(cancel_running_job())
            return

        if parsed.path == "/api/resume":
            ok, msg = resume_last_job()
            self._send_json({"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return

        if parsed.path == "/api/run":
            action = str(body.get("action", "") or "").strip()
            options = body.get("options") if isinstance(body.get("options"), dict) else {}
            ok, msg = start_sync_job(action, options)
            self._send_json({"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
            return

        if parsed.path == "/api/shutdown":
            self._send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)


def _bind_server(preferred_port: int) -> ThreadingHTTPServer:
    ports = [preferred_port] + list(range(preferred_port + 1, preferred_port + 15)) + [0]
    last_err: Optional[Exception] = None
    for p in ports:
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), SyncUIHandler)
            SyncUIHandler.server_port = srv.server_address[1]
            return srv
        except OSError as e:
            last_err = e
    raise RuntimeError(f"无法绑定本地端口: {last_err}")


def _check_existing_instance(port: int) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.6) as r:
            if r.status == 200:
                data = json.loads(r.read().decode("utf-8"))
                return data.get("app") == "antigravity-sync"
    except Exception:
        return False
    return False


def serve(port: int = 18765, open_browser: bool = True) -> None:
    if open_browser and _check_existing_instance(port):
        url = f"http://127.0.0.1:{port}/"
        print(f"Antigravity Sync 前端面板已在运行，直接打开浏览器: {url}")
        webbrowser.open(url)
        return

    srv = _bind_server(port)
    actual_port = srv.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"Antigravity Sync v4.0 前端面板已启动: {url}")
    print("按 Ctrl+C 或在右上角点击「退出」可关闭服务。")
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
    finally:
        srv.server_close()


if __name__ == "__main__":
    serve()
