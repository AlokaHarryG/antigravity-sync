#!/usr/bin/env python3
"""
antigravity-sync (agy-sync v4.0): Zero-dependency, cross-platform (macOS <-> Windows <-> Linux)
selective conversation & optional workspace file sync for Google Antigravity 2.0.

Key capabilities:
- Pluggable zero-dependency storage backends:
  1) Native OpenSSH server (`backend: "ssh"`) — fast LAN/intranet streaming, atomic writes
  2) Local or mounted shared directory (`backend: "local"`) — NAS, iCloud, OneDrive, Google Drive Desktop, USB
- Selective push/pull by single or multiple projects / conversations (`.tar.gz` per session)
- Optional incremental workspace file sync (`--include-workspace` or `push-workspace` / `pull-workspace`):
  - Content-hashed delta transfers (only changed files sent/fetched in a single compressed stream)
  - Built-in exclusion patterns (`.git`, `node_modules`, `.venv`, large weights, `.agysyncignore`)
  - Conservative safety: backs up overwritten local files, never deletes local-only files
- Per-machine local project directory registry (`local_projects.json`) with lossless recursive
  Protocol Buffers wire-format URI rewriting across arbitrary Mac & Windows folder layouts
- Conservative defaults: idle sessions hot-push safely while Antigravity runs; live pulls auto-stage;
  automatic rolling backups before every local write
"""

from __future__ import annotations

import argparse
import base64
import datetime
import fnmatch
import hashlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


SYNC_HOME = Path.home() / ".antigravity-sync"
CONFIG_PATH = SYNC_HOME / "config.json"
PATH_MAP_PATH = SYNC_HOME / "path_map.json"
LAST_SYNC_PATH = SYNC_HOME / "last_sync.json"
LOCAL_PROJECTS_PATH = SYNC_HOME / "local_projects.json"
DEVICE_ID_PATH = SYNC_HOME / "device_id"
BACKUPS_DIR = SYNC_HOME / "backups"
STAGED_DIR = SYNC_HOME / "staged"
STAGED_MANIFEST_PATH = STAGED_DIR / "staged_manifest.json"
CACHE_DIR = SYNC_HOME / "cache"
DOWNLOAD_CACHE_DIR = CACHE_DIR / "downloads"
PUSH_CHECKPOINT_PATH = CACHE_DIR / "push_checkpoint.json"

GEMINI_DIR = Path.home() / ".gemini"
AGY_DIR = GEMINI_DIR / "antigravity"
PROJECTS_DIR = GEMINI_DIR / "config" / "projects"

DEFAULT_EXCLUDE_PATTERNS = [
    ".git",
    ".DS_Store",
    "Thumbs.db",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    ".conda",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "*.pyc",
    "*.pyo",
    "*.so",
    "*.dylib",
    "*.dll",
    "*.exe",
    "*.pt",
    "*.pth",
    "*.ckpt",
    "*.safetensors",
    "*.onnx",
    "*.bin",
    "*.h5",
    "*.parquet",
    "*.tar",
    "*.tar.gz",
    "*.tgz",
    "*.zip",
    "*.rar",
    "*.7z",
]

DEFAULT_CONFIG: Dict[str, Any] = {
    "backend": "ssh",
    "ssh_target": "",
    "ssh_port": 22,
    "ssh_identity": "",
    "remote_dir": "~/antigravity-sync-hub",
    "local_sync_dir": "",
    "sync_projects": True,
    "sync_tools": True,
    "keep_backups": 5,
    "windows_uri_style": "auto",
    "workspace_sync": {
        "max_file_mb": 50,
        "include_git": False,
        "exclude_patterns": list(DEFAULT_EXCLUDE_PATTERNS),
    },
}

TOOL_FILES = [
    "agy_sync.py",
    "agy_sync_ui.py",
    "config.json",
    "agy-sync.bat",
    "Antigravity-Sync-Mac.command",
    "Antigravity-Sync-Win.vbs",
    "install-windows.ps1",
    "install-mac.sh",
    "agy-sync.ico",
    "AppIcon.icns",
    "README.md",
]

PROGRESS_PREFIX = "@@AGY_PROGRESS@@"
PROGRESS_ENABLED = os.environ.get("AGY_SYNC_PROGRESS", "") == "1"


def emit_progress(state: dict) -> None:
    if not PROGRESS_ENABLED:
        return
    try:
        sys.stdout.write(PROGRESS_PREFIX + json.dumps(state, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def fmt_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 256)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def current_os_key() -> str:
    sys_name = platform.system()
    if sys_name == "Darwin":
        return "mac"
    if sys_name == "Windows":
        return "windows"
    return "linux"


def get_device_id() -> str:
    SYNC_HOME.mkdir(parents=True, exist_ok=True)
    if DEVICE_ID_PATH.exists():
        val = DEVICE_ID_PATH.read_text(encoding="utf-8").strip()
        if val:
            return val
    val = f"{current_os_key()}-{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
    DEVICE_ID_PATH.write_text(val + "\n", encoding="utf-8")
    return val


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception as e:
        print(f"[警告] 读取 {path} 失败 ({e})，使用默认值。", file=sys.stderr)
    return json.loads(json.dumps(default))


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_config() -> dict:
    cfg = load_json(CONFIG_PATH, DEFAULT_CONFIG)
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in cfg.items():
        if k == "workspace_sync" and isinstance(v, dict):
            merged["workspace_sync"].update(v)
        else:
            merged[k] = v
    return merged


def _win_no_window_kwargs() -> dict:
    if platform.system() == "Windows":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


# ---------------------------------------------------------------------------
# Process detection
# ---------------------------------------------------------------------------

def detect_running_antigravity() -> List[str]:
    found: List[str] = []
    sys_name = platform.system()
    my_pid = os.getpid()
    parent_pid = os.getppid()

    if sys_name == "Darwin":
        try:
            out = subprocess.check_output(
                ["ps", "-ax", "-o", "pid=,command="],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            for line in out.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if len(parts) < 2:
                    continue
                pid_s, cmd = parts
                try:
                    pid = int(pid_s)
                except ValueError:
                    continue
                if pid in (my_pid, parent_pid):
                    continue
                if "agy_sync.py" in cmd or "agy-sync" in cmd or "agy_sync_ui.py" in cmd:
                    continue
                if (
                    "/Applications/Antigravity.app/" in cmd
                    or ".gemini/antigravity/bin/language_server" in cmd
                    or "Antigravity.app/Contents/MacOS/Antigravity" in cmd
                ):
                    found.append(f"PID {pid}: {cmd[:90]}")
        except Exception:
            pass
    elif sys_name == "Windows":
        try:
            out = subprocess.check_output(
                ["tasklist", "/NH", "/FO", "CSV"],
                text=True,
                stderr=subprocess.DEVNULL,
                **_win_no_window_kwargs(),
            )
            targets = {
                "antigravity.exe",
                "language_server_windows_x64.exe",
                "language_server_windows_arm64.exe",
            }
            for line in out.splitlines():
                cols = [c.strip().strip('"') for c in line.split(",")]
                if len(cols) >= 2 and cols[0].lower() in targets:
                    found.append(f"PID {cols[1]}: {cols[0]}")
        except Exception:
            pass
    else:
        try:
            out = subprocess.check_output(["ps", "-ax", "-o", "pid=,command="], text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) < 2:
                    continue
                pid = int(parts[0])
                cmd = parts[1]
                if pid in (my_pid, parent_pid) or "agy_sync" in cmd:
                    continue
                if ".gemini/antigravity/bin/language_server" in cmd or "/antigravity" in cmd.lower():
                    found.append(f"PID {pid}: {cmd[:90]}")
        except Exception:
            pass
    return found


def ensure_antigravity_closed() -> None:
    procs = detect_running_antigravity()
    if not procs:
        return
    print("[错误] 检测到 Antigravity 仍在运行，为保护本地数据库安全，已中止写入操作！", file=sys.stderr)
    for p in procs[:5]:
        print(f"  - {p}", file=sys.stderr)
    print("请先彻底退出 Antigravity，或使用 `agy-sync pull --stage` 先下载到暂存区。", file=sys.stderr)
    sys.exit(2)


# ---------------------------------------------------------------------------
# Protobuf wire-format lossless recursive URI rewriter
# ---------------------------------------------------------------------------

def _decode_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("EOF in varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _parse_pb_fields(buf: bytes) -> List[Tuple[int, int, object]]:
    pos = 0
    fields: List[Tuple[int, int, object]] = []
    n = len(buf)
    while pos < n:
        tag, pos = _decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 7
        if field_num == 0:
            raise ValueError("invalid field number 0")
        if wire_type == 0:
            val, pos = _decode_varint(buf, pos)
            fields.append((tag, wire_type, val))
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("EOF fixed64")
            fields.append((tag, wire_type, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            length, pos = _decode_varint(buf, pos)
            if pos + length > n:
                raise ValueError("EOF length-delimited")
            fields.append((tag, wire_type, buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("EOF fixed32")
            fields.append((tag, wire_type, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire_type}")
    return fields


def rewrite_protobuf_uris(buf: bytes, replacer: Callable[[str], str], depth: int = 0) -> Tuple[bytes, bool]:
    if not buf or depth > 12:
        return buf, False
    try:
        fields = _parse_pb_fields(buf)
    except ValueError:
        return buf, False

    out = bytearray()
    changed = False
    for tag, wt, val in fields:
        out.extend(_encode_varint(tag))
        if wt == 0:
            out.extend(_encode_varint(int(val)))
        elif wt in (1, 5):
            out.extend(val)  # type: ignore[arg-type]
        elif wt == 2:
            raw_bytes: bytes = val  # type: ignore[assignment]
            new_bytes = raw_bytes
            sub_changed = False
            try:
                text = raw_bytes.decode("utf-8")
                if "file:///" in text and all(ord(c) >= 32 or c in "\r\n\t" for c in text):
                    new_text = replacer(text)
                    if new_text != text:
                        new_bytes = new_text.encode("utf-8")
                        sub_changed = True
            except UnicodeDecodeError:
                pass
            if not sub_changed and len(raw_bytes) >= 2:
                rewritten, nested_changed = rewrite_protobuf_uris(raw_bytes, replacer, depth + 1)
                if nested_changed:
                    new_bytes = rewritten
                    sub_changed = True
            if sub_changed:
                changed = True
            out.extend(_encode_varint(len(new_bytes)))
            out.extend(new_bytes)

    return (bytes(out), True) if changed else (buf, False)


# ---------------------------------------------------------------------------
# Path <-> file:/// URI conversion & per-machine project directory registry
# ---------------------------------------------------------------------------

def detect_windows_uri_style(cfg: dict, projects_dir: Path) -> str:
    style = str(cfg.get("windows_uri_style", "auto")).lower()
    if style in ("colon", "encoded"):
        return style
    if projects_dir.exists():
        for fp in projects_dir.glob("*.json"):
            try:
                txt = fp.read_text(encoding="utf-8")
                if re.search(r"file:///[a-zA-Z]%3[aA]/", txt):
                    return "encoded"
                if re.search(r"file:///[a-zA-Z]:/", txt):
                    return "colon"
            except Exception:
                continue
    return "colon"


def path_to_uri(raw_path: str, os_kind: str, win_style: str = "colon") -> str:
    p = raw_path.strip()
    if not p:
        return ""
    if p.startswith("file:///"):
        return p.rstrip("/")

    if os_kind in ("mac", "linux"):
        norm = p.replace("\\", "/").rstrip("/")
        if not norm.startswith("/"):
            norm = "/" + norm
        return "file://" + urllib.parse.quote(norm, safe="/~-._")

    if os_kind == "windows":
        norm = p.replace("\\", "/").rstrip("/")
        m = re.match(r"^([a-zA-Z]):(.*)$", norm)
        if m:
            drive = m.group(1)
            rest = m.group(2)
            encoded_rest = urllib.parse.quote(rest, safe="/~-._")
            if win_style == "encoded":
                return f"file:///{drive.lower()}%3A{encoded_rest}"
            return f"file:///{drive.upper()}:{encoded_rest}"
        return "file:///" + urllib.parse.quote(norm.lstrip("/"), safe="/~-._")

    norm = p.rstrip("/")
    return "file://" + urllib.parse.quote(norm, safe="/~-._")


def windows_uri_variants(win_path: str) -> List[str]:
    p = win_path.strip()
    if not p:
        return []
    if p.startswith("file:///"):
        return [p.rstrip("/")]
    norm = p.replace("\\", "/").rstrip("/")
    m = re.match(r"^([a-zA-Z]):(.*)$", norm)
    if not m:
        return ["file:///" + urllib.parse.quote(norm.lstrip("/"), safe="/~-._")]
    drive = m.group(1)
    rest = urllib.parse.quote(m.group(2), safe="/~-._")
    variants = [
        f"file:///{drive.upper()}:{rest}",
        f"file:///{drive.lower()}:{rest}",
        f"file:///{drive.lower()}%3A{rest}",
        f"file:///{drive.lower()}%3a{rest}",
        f"file:///{drive.upper()}%3A{rest}",
    ]
    seen = set()
    out = []
    for v in variants:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def uri_to_local_path(uri: str, os_kind: str) -> str:
    u = str(uri or "").strip()
    if not u.startswith("file:///"):
        return ""
    decoded = urllib.parse.unquote(u[len("file://") :])
    if os_kind == "windows":
        m = re.match(r"^/([a-zA-Z]):(.*)$", decoded)
        if not m:
            return ""
        drive = m.group(1).upper()
        rest = m.group(2).replace("/", "\\")
        return f"{drive}:{rest}" if rest else f"{drive}:\\"
    if re.match(r"^/[a-zA-Z]:", decoded):
        return ""
    return decoded.rstrip("/") or "/"


def uri_all_variants(uri: str) -> List[str]:
    u = str(uri or "").strip().rstrip("/")
    if not u:
        return []
    win_p = uri_to_local_path(u, "windows")
    if win_p:
        variants = [u] + windows_uri_variants(win_p)
        seen = set()
        out = []
        for v in variants:
            if v not in seen:
                seen.add(v)
                out.append(v)
        return out
    return [u]


def load_effective_local_projects(
    projects_dir: Path = PROJECTS_DIR,
    os_kind: Optional[str] = None,
    local_projects_path: Path = LOCAL_PROJECTS_PATH,
) -> Dict[str, dict]:
    os_k = os_kind or current_os_key()
    stored = load_json(local_projects_path, {"projects": {}}).get("projects", {})
    result: Dict[str, dict] = {}
    if isinstance(stored, dict):
        for pid, entry in stored.items():
            if not isinstance(entry, dict):
                continue
            lp = str(entry.get("local_path", "") or "").strip()
            if lp:
                result[str(pid)] = {"name": str(entry.get("name", "") or ""), "local_path": lp}

    if projects_dir.exists():
        for fp in sorted(projects_dir.glob("*.json")):
            if not is_syncable_project_file(fp):
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                pid = str(data.get("id") or fp.stem)
                if pid in result and result[pid].get("local_path"):
                    continue
                resources = data.get("projectResources", {}).get("resources", [])
                uri = resources[0].get("folderUri", "") if resources else ""
                lp = uri_to_local_path(uri, os_k)
                if lp and os.path.exists(lp):
                    result[pid] = {"name": str(data.get("name") or fp.stem), "local_path": lp}
            except Exception:
                continue
    return result


def save_local_projects_map(
    updates: Dict[str, dict],
    local_projects_path: Path = LOCAL_PROJECTS_PATH,
) -> Dict[str, dict]:
    data = load_json(local_projects_path, {"projects": {}})
    projs = data.setdefault("projects", {})
    if not isinstance(projs, dict):
        projs = {}
        data["projects"] = projs
    for pid, entry in updates.items():
        if not isinstance(entry, dict):
            continue
        lp = str(entry.get("local_path", "") or "").strip()
        name = str(entry.get("name", "") or "").strip()
        if lp:
            projs[str(pid)] = {"name": name, "local_path": lp}
        elif str(pid) in projs and "local_path" in entry:
            projs.pop(str(pid), None)
    save_json(local_projects_path, data)
    return projs


def build_uri_replacer(path_map: dict, target_os: str, win_style: str = "colon") -> Callable[[str], str]:
    rules: List[Tuple[str, str]] = []
    for item in (path_map or {}).get("mappings", []):
        if not isinstance(item, dict):
            continue
        mac_p = str(item.get("mac", "") or "").strip()
        win_p = str(item.get("windows", "") or "").strip()
        if not mac_p or not win_p:
            continue
        mac_uri = path_to_uri(mac_p, "mac")
        win_target_uri = path_to_uri(win_p, "windows", win_style=win_style)
        if target_os == "windows":
            rules.append((mac_uri, win_target_uri))
        elif target_os == "mac":
            for wv in windows_uri_variants(win_p):
                rules.append((wv, mac_uri))
    rules.sort(key=lambda kv: len(kv[0]), reverse=True)

    def replace_uri(text: str) -> str:
        if not rules or "file:///" not in text:
            return text
        for src_prefix, dst_prefix in rules:
            if text == src_prefix:
                return dst_prefix
            if text.startswith(src_prefix + "/"):
                return dst_prefix + text[len(src_prefix) :]
        return text

    return replace_uri


def _make_prefix_replacer(rules: List[Tuple[str, str]], fallback: Callable[[str], str]) -> Callable[[str], str]:
    dedup: List[Tuple[str, str]] = []
    seen = set()
    for src, dst in rules:
        s = src.rstrip("/")
        d = dst.rstrip("/")
        if s and d and s != d and (s, d) not in seen:
            seen.add((s, d))
            dedup.append((s, d))
    dedup.sort(key=lambda kv: len(kv[0]), reverse=True)

    def replace_uri(text: str) -> str:
        if "file:///" not in text:
            return text
        for src_prefix, dst_prefix in dedup:
            if text == src_prefix:
                return dst_prefix
            if text.startswith(src_prefix + "/"):
                return dst_prefix + text[len(src_prefix) :]
        return fallback(text)

    return replace_uri


def rewrite_local_uris(
    agy_dir: Path,
    projects_dir: Path,
    path_map: dict,
    target_os: str,
    win_style: str = "colon",
    only_cids: Optional[List[str]] = None,
    only_pids: Optional[List[str]] = None,
    local_projects: Optional[Dict[str, dict]] = None,
) -> dict:
    fallback_replacer = build_uri_replacer(path_map, target_os=target_os, win_style=win_style)
    stats = {"projects_updated": 0, "summary_rows_updated": 0, "conv_dbs_updated": 0}

    proj_target_uris: Dict[str, str] = {}
    for pid, entry in (local_projects or {}).items():
        if not isinstance(entry, dict):
            continue
        lp = str(entry.get("local_path", "") or "").strip()
        if lp:
            proj_target_uris[str(pid)] = path_to_uri(lp, target_os, win_style=win_style)

    has_path_map = any(
        isinstance(m, dict) and str(m.get("mac", "")).strip() and str(m.get("windows", "")).strip()
        for m in (path_map or {}).get("mappings", [])
    )
    if not proj_target_uris and not has_path_map:
        return stats

    pid_set = set(only_pids) if only_pids is not None else None
    cid_set = set(only_cids) if only_cids is not None else None
    proj_extra_rules: Dict[str, List[Tuple[str, str]]] = {}

    if projects_dir.exists():
        for fp in sorted(projects_dir.glob("*.json")):
            pid = fp.stem
            if pid_set is not None and pid not in pid_set:
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                continue
            pid_key = str(data.get("id") or pid)
            target_uri = proj_target_uris.get(pid_key) or proj_target_uris.get(pid)
            changed = False
            resources = data.get("projectResources", {}).get("resources", [])
            if isinstance(resources, list):
                for res in resources:
                    if isinstance(res, dict) and isinstance(res.get("folderUri"), str):
                        old_u = res["folderUri"]
                        new_u = target_uri if target_uri else fallback_replacer(old_u)
                        if target_uri and old_u and old_u.rstrip("/") != target_uri.rstrip("/"):
                            for v in uri_all_variants(old_u):
                                proj_extra_rules.setdefault(pid_key, []).append((v, target_uri))
                        if new_u != old_u:
                            res["folderUri"] = new_u
                            changed = True
            if changed:
                fp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                stats["projects_updated"] += 1

    cid_replacers: Dict[str, Callable[[str], str]] = {}
    sum_db = agy_dir / "conversation_summaries.db"
    if sum_db.exists():
        conn = sqlite3.connect(str(sum_db))
        try:
            rows = conn.execute(
                "SELECT conversation_id, project_id, workspace_uris, raw_summary FROM conversation_summaries"
            ).fetchall()
            for cid, pid, w_uris_str, raw_sum in rows:
                if cid_set is not None and cid not in cid_set:
                    continue
                pid_s = str(pid or "")
                target_uri = proj_target_uris.get(pid_s)
                rules: List[Tuple[str, str]] = list(proj_extra_rules.get(pid_s, []))

                uris_list: Optional[List[Any]] = None
                if isinstance(w_uris_str, str) and "file:///" in w_uris_str:
                    try:
                        parsed = json.loads(w_uris_str)
                        if isinstance(parsed, list):
                            uris_list = parsed
                            if target_uri:
                                for u in parsed:
                                    if isinstance(u, str) and u.startswith("file:///"):
                                        for v in uri_all_variants(u):
                                            rules.append((v, target_uri))
                    except Exception:
                        pass

                sess_replacer = _make_prefix_replacer(rules, fallback_replacer) if rules else fallback_replacer
                cid_replacers[cid] = sess_replacer

                row_changed = False
                new_w_uris_str = w_uris_str
                if uris_list is not None:
                    new_uris = [sess_replacer(u) if isinstance(u, str) else u for u in uris_list]
                    if new_uris != uris_list:
                        new_w_uris_str = json.dumps(new_uris, ensure_ascii=False)
                        row_changed = True
                new_raw_sum = raw_sum
                if isinstance(raw_sum, (bytes, bytearray)) and raw_sum:
                    rewritten, pb_changed = rewrite_protobuf_uris(bytes(raw_sum), sess_replacer)
                    if pb_changed:
                        new_raw_sum = rewritten
                        row_changed = True
                if row_changed:
                    conn.execute(
                        "UPDATE conversation_summaries SET workspace_uris = ?, raw_summary = ? WHERE conversation_id = ?",
                        (new_w_uris_str, new_raw_sum, cid),
                    )
                    stats["summary_rows_updated"] += 1
            conn.commit()
        finally:
            conn.close()

    conv_dir = agy_dir / "conversations"
    if conv_dir.exists():
        for db_path in sorted(conv_dir.glob("*.db")):
            cid = db_path.stem
            if cid_set is not None and cid not in cid_set:
                continue
            sess_replacer = cid_replacers.get(cid, fallback_replacer)
            conn = sqlite3.connect(str(db_path))
            try:
                tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='trajectory_metadata_blob'"
                ).fetchone()
                if not tbl:
                    continue
                db_changed = False
                for row_id, blob in conn.execute("SELECT id, data FROM trajectory_metadata_blob").fetchall():
                    if isinstance(blob, (bytes, bytearray)) and blob:
                        rewritten, pb_changed = rewrite_protobuf_uris(bytes(blob), sess_replacer)
                        if pb_changed:
                            conn.execute(
                                "UPDATE trajectory_metadata_blob SET data = ? WHERE id = ?",
                                (rewritten, row_id),
                            )
                            db_changed = True
                if db_changed:
                    conn.commit()
                    stats["conv_dbs_updated"] += 1
            finally:
                conn.close()

    return stats


# ---------------------------------------------------------------------------
# SQLite clean copy, schema bootstrap, & per-session tar.gz packaging
# ---------------------------------------------------------------------------

def sqlite_clean_copy(src_db: Path, dst_db: Path) -> None:
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        tmp_src = Path(td) / src_db.name
        shutil.copy2(src_db, tmp_src)
        for ext in ("-wal", "-shm"):
            side = Path(str(src_db) + ext)
            if side.exists():
                shutil.copy2(side, Path(str(tmp_src) + ext))

        if dst_db.exists():
            dst_db.unlink()
        for ext in ("-wal", "-shm"):
            dside = Path(str(dst_db) + ext)
            if dside.exists():
                dside.unlink()

        src_conn = sqlite3.connect(str(tmp_src))
        dst_conn = sqlite3.connect(str(dst_db))
        try:
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode=DELETE")
            dst_conn.commit()
            res = dst_conn.execute("PRAGMA integrity_check").fetchone()
            if not res or res[0] != "ok":
                raise RuntimeError(f"SQLite 完整性校验失败 ({src_db.name}): {res}")
        finally:
            dst_conn.close()
            src_conn.close()


def is_syncable_project_file(fp: Path) -> bool:
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("sidecar") and not data.get("projectResources"):
            return False
        return True
    except Exception:
        return False


def _encode_cell(val: Any) -> Any:
    if isinstance(val, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(val)).decode("ascii")}
    return val


def _decode_cell(val: Any) -> Any:
    if isinstance(val, dict) and "__b64__" in val and len(val) == 1:
        return base64.b64decode(val["__b64__"])
    return val


def export_summaries_schema(sum_db: Path) -> dict:
    with tempfile.TemporaryDirectory() as td:
        clean = Path(td) / "sum.db"
        sqlite_clean_copy(sum_db, clean)
        conn = sqlite3.connect(str(clean))
        try:
            tables: List[str] = []
            indexes: List[str] = []
            for obj_type, name, sql in conn.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            ).fetchall():
                if name.startswith("conversations_fts_") or name.startswith("sqlite_"):
                    continue
                if obj_type == "table":
                    tables.append(sql)
                elif obj_type == "index":
                    indexes.append(sql)
            versions = []
            try:
                versions = [r[0] for r in conn.execute("SELECT version FROM search_schema_version").fetchall()]
            except Exception:
                pass
            return {"tables": tables, "indexes": indexes, "search_schema_versions": versions}
        finally:
            conn.close()


def ensure_summaries_db_schema(sum_db: Path, schema_data: Optional[dict]) -> None:
    if sum_db.exists():
        return
    if not schema_data:
        raise RuntimeError("目标机缺少 conversation_summaries.db，且同步中心缺少 v2/schema.json。")
    sum_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(sum_db))
    try:
        for ddl in schema_data.get("tables", []):
            conn.execute(ddl)
        for ddl in schema_data.get("indexes", []):
            conn.execute(ddl)
        for v in schema_data.get("search_schema_versions", []):
            conn.execute("INSERT OR IGNORE INTO search_schema_version (version) VALUES (?)", (v,))
        conn.commit()
    finally:
        conn.close()


def export_session_summary_rows(clean_sum_db: Path, cid: str, sanitize_idle: bool = False) -> dict:
    conn = sqlite3.connect(str(clean_sum_db))
    try:
        s_cur = conn.execute("SELECT * FROM conversation_summaries WHERE conversation_id = ?", (cid,))
        s_cols = [d[0] for d in s_cur.description]
        s_row = s_cur.fetchone()
        summary_dict: Optional[Dict[str, Any]] = None
        if s_row:
            summary_dict = {col: _encode_cell(val) for col, val in zip(s_cols, s_row)}
            if sanitize_idle:
                summary_dict["status"] = "CASCADE_RUN_STATUS_IDLE"
                summary_dict["not_fully_idle"] = 0

        f_cur = conn.execute("SELECT * FROM conversations_fts WHERE conversation_id = ?", (cid,))
        f_cols = [d[0] for d in f_cur.description]
        f_rows = [
            {col: _encode_cell(val) for col, val in zip(f_cols, row)}
            for row in f_cur.fetchall()
        ]

        p_row = conn.execute(
            "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
            (cid,),
        ).fetchone()
        parent_dict = {"conversation_id": p_row[0], "parent_id": p_row[1]} if p_row else None

        return {
            "conversation_id": cid,
            "summary": summary_dict,
            "fts_rows": f_rows,
            "parent": parent_dict,
        }
    finally:
        conn.close()


def import_session_summary_rows(sum_db: Path, rows_data: dict) -> None:
    cid = rows_data.get("conversation_id")
    if not cid:
        return
    conn = sqlite3.connect(str(sum_db))
    try:
        summary = rows_data.get("summary")
        if isinstance(summary, dict):
            dst_cols = [d[0] for d in conn.execute("SELECT * FROM conversation_summaries LIMIT 0").description]
            cols = [c for c in dst_cols if c in summary]
            col_sql = ", ".join(f"`{c}`" for c in cols)
            q_sql = ", ".join("?" for _ in cols)
            vals = [_decode_cell(summary[c]) for c in cols]
            conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (cid,))
            conn.execute(f"INSERT INTO conversation_summaries ({col_sql}) VALUES ({q_sql})", vals)

        conn.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (cid,))
        fts_rows = rows_data.get("fts_rows") or []
        if fts_rows:
            dst_f_cols = [d[0] for d in conn.execute("SELECT * FROM conversations_fts LIMIT 0").description]
            cols = [c for c in dst_f_cols if c in fts_rows[0]]
            col_sql = ", ".join(f"`{c}`" for c in cols)
            q_sql = ", ".join("?" for _ in cols)
            batch = [[_decode_cell(r.get(c)) for c in cols] for r in fts_rows]
            conn.executemany(f"INSERT INTO conversations_fts ({col_sql}) VALUES ({q_sql})", batch)

        conn.execute("DELETE FROM conversation_parents WHERE conversation_id = ?", (cid,))
        parent = rows_data.get("parent")
        if isinstance(parent, dict) and parent.get("parent_id"):
            conn.execute(
                "INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                (cid, parent["parent_id"]),
            )
        conn.commit()
    finally:
        conn.close()


def safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise RuntimeError(f"压缩包包含不安全的链接或特殊节点: {member.name}")
            if member.name.startswith("/") or member.name.startswith("\\"):
                raise RuntimeError(f"压缩包包含绝对路径: {member.name}")
            target = (dest_dir / member.name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise RuntimeError(f"压缩包包含非法路径: {member.name}")
            tf.extract(member, dest_dir)


def pack_session_archive(
    cid: str,
    agy_dir: Path,
    clean_sum_db: Path,
    archive_path: Path,
    meta_extra: dict,
    sanitize_idle: bool = False,
) -> Tuple[int, str]:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        sdir = Path(td)
        src_db = agy_dir / "conversations" / f"{cid}.db"
        if not src_db.exists():
            raise FileNotFoundError(f"找不到会话数据库: {src_db}")
        sqlite_clean_copy(src_db, sdir / "conversation.db")
        rows_data = export_session_summary_rows(clean_sum_db, cid, sanitize_idle=sanitize_idle)
        save_json(sdir / "summary_rows.json", rows_data)

        ann_src = agy_dir / "annotations" / f"{cid}.pbtxt"
        if ann_src.exists():
            shutil.copy2(ann_src, sdir / "annotation.pbtxt")

        brain_src = agy_dir / "brain" / cid
        if brain_src.exists() and brain_src.is_dir():
            shutil.copytree(brain_src, sdir / "brain", dirs_exist_ok=True)

        save_json(sdir / "meta.json", meta_extra)

        with tarfile.open(archive_path, "w:gz", compresslevel=5) as tf:
            for item in sorted(sdir.iterdir()):
                tf.add(item, arcname=item.name)

    size_bytes = archive_path.stat().st_size
    digest = sha256_file(archive_path)
    return size_bytes, digest


# ---------------------------------------------------------------------------
# Pluggable Storage Backends: Native OpenSSH + Local/Mounted Directory
# ---------------------------------------------------------------------------

def find_ssh(required: bool = True) -> Optional[str]:
    found = shutil.which("ssh")
    if found:
        return found
    if platform.system() == "Windows":
        cand = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
        if cand.is_file():
            return str(cand)
    if required:
        print("[错误] 未找到系统 ssh 命令。请确认已启用 OpenSSH 客户端。", file=sys.stderr)
        sys.exit(1)
    return None


class StorageBackend:
    kind: str = "base"

    def describe(self) -> str:
        raise NotImplementedError

    def check_connection(self, init_dirs: bool = False, timeout: int = 10) -> Tuple[bool, str]:
        raise NotImplementedError

    def read_json(self, rel_path: str, timeout: int = 12) -> Optional[dict]:
        raise NotImplementedError

    def upload_file(
        self,
        local_path: Path,
        rel_dst: str,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        raise NotImplementedError

    def download_file(
        self,
        rel_src: str,
        local_dst: Path,
        expected_size: int = 0,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        raise NotImplementedError

    def upload_directory(self, local_root: Path, rel_dst_dir: str = "") -> None:
        raise NotImplementedError

    def download_files_tar(
        self,
        rel_base_dir: str,
        rel_file_paths: List[str],
        local_tar_gz: Path,
        expected_bytes: int = 0,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        raise NotImplementedError


class SSHBackend(StorageBackend):
    kind = "ssh"

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg

    def describe(self) -> str:
        return f"SSH ({self.cfg.get('ssh_target') or '未配置'}:{self.cfg.get('remote_dir')})"

    def _rpath(self, rel: str = "") -> str:
        base = str(self.cfg.get("remote_dir") or "~/antigravity-sync-hub").rstrip("/")
        rel_clean = rel.lstrip("/")
        return f"{base}/{rel_clean}" if rel_clean else base

    def _quote_rpath(self, path: str) -> str:
        if path == "~":
            return "$HOME"
        if path.startswith("~/"):
            return '"$HOME"/' + shlex.quote(path[2:])
        return shlex.quote(path)

    def _ssh_cmd(self, remote_command: str) -> List[str]:
        ssh_bin = find_ssh()
        assert ssh_bin is not None
        cmd = [
            ssh_bin,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=3",
        ]
        port = int(self.cfg.get("ssh_port") or 22)
        if port != 22:
            cmd.extend(["-p", str(port)])
        identity = str(self.cfg.get("ssh_identity") or "").strip()
        if identity:
            cmd.extend(["-i", os.path.expanduser(identity)])
        target = str(self.cfg.get("ssh_target") or "").strip()
        if not target:
            raise RuntimeError("尚未配置 SSH 服务器地址（请在设置中填写 ssh_target，如 user@host）")
        cmd.extend([target, remote_command])
        return cmd

    def check_connection(self, init_dirs: bool = False, timeout: int = 10) -> Tuple[bool, str]:
        if not str(self.cfg.get("ssh_target") or "").strip():
            return False, "尚未配置 SSH 服务器地址，请在「设置与备份」中填写"
        if not find_ssh(required=False):
            return False, "本机未找到 ssh 命令"
        base = self._rpath()
        qbase = self._quote_rpath(base)
        if init_dirs:
            rcmd = (
                f"mkdir -p {self._quote_rpath(base + '/v2/archives')} "
                f"{self._quote_rpath(base + '/v2/projects')} "
                f"{self._quote_rpath(base + '/v2/workspaces')} "
                f"{self._quote_rpath(base + '/tools')} && "
                f"chmod 700 {qbase} 2>/dev/null || true; echo AGY_SSH_OK"
            )
        else:
            rcmd = f"test -d {qbase} || mkdir -p {qbase}; echo AGY_SSH_OK"
        try:
            res = subprocess.run(
                self._ssh_cmd(rcmd),
                capture_output=True,
                text=True,
                timeout=timeout,
                **_win_no_window_kwargs(),
            )
            if res.returncode == 0 and "AGY_SSH_OK" in res.stdout:
                return True, "已连接"
            err = (res.stderr or res.stdout).strip()
            if "Permission denied" in err or "Host key verification failed" in err:
                return False, f"SSH 免密认证失败，请先在终端运行 `ssh {self.cfg.get('ssh_target')}` 确认免密登录"
            return False, err[:160] or f"SSH 返回错误码 {res.returncode}"
        except subprocess.TimeoutExpired:
            return False, f"连接 {self.cfg.get('ssh_target')} 超时"
        except Exception as e:
            return False, str(e)

    def read_json(self, rel_path: str, timeout: int = 12) -> Optional[dict]:
        rp = self._rpath(rel_path)
        try:
            res = subprocess.run(
                self._ssh_cmd(f"cat {self._quote_rpath(rp)}"),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                **_win_no_window_kwargs(),
            )
        except Exception:
            return None
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            data = json.loads(res.stdout)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def upload_file(
        self,
        local_path: Path,
        rel_dst: str,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        total = local_path.stat().st_size
        rp = self._rpath(rel_dst)
        rp_dir = rp.rsplit("/", 1)[0]
        tmp_rp = f"{rp}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
        rcmd = (
            f"mkdir -p {self._quote_rpath(rp_dir)} && "
            f"cat > {self._quote_rpath(tmp_rp)} && "
            f"mv -f {self._quote_rpath(tmp_rp)} {self._quote_rpath(rp)}"
        )
        proc = subprocess.Popen(
            self._ssh_cmd(rcmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_win_no_window_kwargs(),
        )
        assert proc.stdin is not None
        sent = 0
        t0 = time.monotonic()
        last_emit = 0.0
        try:
            with local_path.open("rb") as f:
                while True:
                    chunk = f.read(131072)
                    if not chunk:
                        break
                    proc.stdin.write(chunk)
                    sent += len(chunk)
                    now = time.monotonic()
                    if on_progress and (now - last_emit >= 0.25 or sent == total):
                        elapsed = max(0.05, now - t0)
                        speed = sent / elapsed
                        pct = int(sent * 100 / total) if total > 0 else 100
                        on_progress(min(99, pct), f"{fmt_size(sent)} / {fmt_size(total)} · {fmt_size(int(speed))}/s")
                        last_emit = now
            proc.stdin.flush()
            proc.stdin.close()
        except BrokenPipeError:
            pass
        finally:
            proc.stdin = None
        _, err_b = proc.communicate()
        if proc.returncode != 0:
            err_s = err_b.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"SSH 上传失败 ({err_s[:120] or proc.returncode})，可随时点击继续续传。")

    def download_file(
        self,
        rel_src: str,
        local_dst: Path,
        expected_size: int = 0,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        rp = self._rpath(rel_src)
        local_dst.parent.mkdir(parents=True, exist_ok=True)
        tmp_local = Path(str(local_dst) + f".part.{os.getpid()}")
        proc = subprocess.Popen(
            self._ssh_cmd(f"cat {self._quote_rpath(rp)}"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_win_no_window_kwargs(),
        )
        assert proc.stdout is not None
        got = 0
        t0 = time.monotonic()
        last_emit = 0.0
        try:
            with tmp_local.open("wb") as f:
                while True:
                    chunk = proc.stdout.read(131072)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    now = time.monotonic()
                    if on_progress and (now - last_emit >= 0.25):
                        elapsed = max(0.05, now - t0)
                        speed = got / elapsed
                        if expected_size > 0:
                            pct = min(99, int(got * 100 / expected_size))
                            on_progress(pct, f"{fmt_size(got)} / {fmt_size(expected_size)} · {fmt_size(int(speed))}/s")
                        else:
                            on_progress(50, f"已下载 {fmt_size(got)} · {fmt_size(int(speed))}/s")
                        last_emit = now
            _, err_b = proc.communicate()
            if proc.returncode != 0:
                tmp_local.unlink(missing_ok=True)
                err_s = err_b.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"SSH 下载失败 ({err_s[:120] or proc.returncode})，可随时重试续传。")
            os.replace(tmp_local, local_dst)
        except Exception:
            tmp_local.unlink(missing_ok=True)
            raise

    def upload_directory(self, local_root: Path, rel_dst_dir: str = "") -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=5) as tf:
            for item in sorted(local_root.rglob("*")):
                if item.is_file():
                    tf.add(item, arcname=item.relative_to(local_root).as_posix())
        payload = buf.getvalue()
        rp_dir = self._rpath(rel_dst_dir)
        rcmd = f"mkdir -p {self._quote_rpath(rp_dir)} && tar -xzf - -C {self._quote_rpath(rp_dir)}"
        res = subprocess.run(
            self._ssh_cmd(rcmd),
            input=payload,
            capture_output=True,
            **_win_no_window_kwargs(),
        )
        if res.returncode != 0:
            err_s = res.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"批量上传失败: {err_s[:150]}")

    def download_files_tar(
        self,
        rel_base_dir: str,
        rel_file_paths: List[str],
        local_tar_gz: Path,
        expected_bytes: int = 0,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        rp_dir = self._rpath(rel_base_dir)
        file_list_bytes = ("\n".join(rel_file_paths) + "\n").encode("utf-8")
        # Use GNU/BSD tar -T - to stream only the requested delta files in ONE SSH connection
        rcmd = f"tar -czf - -C {self._quote_rpath(rp_dir)} -T -"
        local_tar_gz.parent.mkdir(parents=True, exist_ok=True)
        tmp_local = Path(str(local_tar_gz) + f".part.{os.getpid()}")
        proc = subprocess.Popen(
            self._ssh_cmd(rcmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_win_no_window_kwargs(),
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(file_list_bytes)
            proc.stdin.flush()
            proc.stdin.close()
        except BrokenPipeError:
            pass
        finally:
            proc.stdin = None

        got = 0
        t0 = time.monotonic()
        last_emit = 0.0
        try:
            with tmp_local.open("wb") as f:
                while True:
                    chunk = proc.stdout.read(131072)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    now = time.monotonic()
                    if on_progress and (now - last_emit >= 0.25):
                        elapsed = max(0.05, now - t0)
                        speed = got / elapsed
                        pct = min(95, int(got * 100 / max(1, expected_bytes))) if expected_bytes > 0 else 50
                        on_progress(pct, f"流式拉取 {fmt_size(got)} · {fmt_size(int(speed))}/s")
                        last_emit = now
            _, err_b = proc.communicate()
            if proc.returncode != 0:
                tmp_local.unlink(missing_ok=True)
                err_s = err_b.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"SSH 增量拉取工作区失败: {err_s[:150]}")
            os.replace(tmp_local, local_tar_gz)
        except Exception:
            tmp_local.unlink(missing_ok=True)
            raise


class LocalDirBackend(StorageBackend):
    """Zero-dependency local / NAS / iCloud / OneDrive / Google Drive Desktop mounted folder backend."""

    kind = "local"

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg

    def _root(self) -> Path:
        raw = str(self.cfg.get("local_sync_dir") or "").strip()
        if not raw:
            raise RuntimeError("尚未配置本地/挂载同步目录（请在设置中填写 local_sync_dir）")
        return Path(os.path.expanduser(raw))

    def describe(self) -> str:
        raw = str(self.cfg.get("local_sync_dir") or "").strip() or "未配置"
        return f"本地目录 ({raw})"

    def check_connection(self, init_dirs: bool = False, timeout: int = 10) -> Tuple[bool, str]:
        raw = str(self.cfg.get("local_sync_dir") or "").strip()
        if not raw:
            return False, "尚未配置本地/挂载同步目录，请在「设置与备份」中选择目录"
        root = Path(os.path.expanduser(raw))
        try:
            if init_dirs:
                for sub in ("v2/archives", "v2/projects", "v2/workspaces", "tools"):
                    (root / sub).mkdir(parents=True, exist_ok=True)
            else:
                root.mkdir(parents=True, exist_ok=True)
            return True, "目录可用"
        except Exception as e:
            return False, f"无法访问目录 {root}: {e}"

    def read_json(self, rel_path: str, timeout: int = 12) -> Optional[dict]:
        try:
            p = self._root() / rel_path.lstrip("/")
            if not p.is_file():
                return None
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _copy_atomic(
        self,
        src: Path,
        dst: Path,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        total = src.stat().st_size
        tmp = Path(str(dst) + f".tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
        copied = 0
        try:
            with src.open("rb") as fi, tmp.open("wb") as fo:
                while True:
                    chunk = fi.read(262144)
                    if not chunk:
                        break
                    fo.write(chunk)
                    copied += len(chunk)
                    if on_progress and total > 0:
                        on_progress(min(99, int(copied * 100 / total)), f"{fmt_size(copied)} / {fmt_size(total)}")
            os.replace(tmp, dst)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def upload_file(
        self,
        local_path: Path,
        rel_dst: str,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        self._copy_atomic(local_path, self._root() / rel_dst.lstrip("/"), on_progress=on_progress)

    def download_file(
        self,
        rel_src: str,
        local_dst: Path,
        expected_size: int = 0,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        src = self._root() / rel_src.lstrip("/")
        if not src.is_file():
            raise FileNotFoundError(f"同步目录中找不到文件: {src}")
        self._copy_atomic(src, local_dst, on_progress=on_progress)

    def upload_directory(self, local_root: Path, rel_dst_dir: str = "") -> None:
        dst_root = self._root() / rel_dst_dir.lstrip("/") if rel_dst_dir else self._root()
        for item in sorted(local_root.rglob("*")):
            if item.is_file():
                rel = item.relative_to(local_root)
                self._copy_atomic(item, dst_root / rel)

    def download_files_tar(
        self,
        rel_base_dir: str,
        rel_file_paths: List[str],
        local_tar_gz: Path,
        expected_bytes: int = 0,
        on_progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        src_base = self._root() / rel_base_dir.lstrip("/")
        local_tar_gz.parent.mkdir(parents=True, exist_ok=True)
        total = max(1, len(rel_file_paths))
        with tarfile.open(local_tar_gz, "w:gz", compresslevel=5) as tf:
            for i, rel in enumerate(rel_file_paths, 1):
                fp = src_base / rel
                if fp.is_file():
                    tf.add(fp, arcname=rel)
                if on_progress and (i % 10 == 0 or i == total):
                    on_progress(min(95, int(i * 100 / total)), f"读取 {i}/{total} 个文件")


def get_backend(cfg: Optional[dict] = None) -> StorageBackend:
    c = cfg or load_config()
    kind = str(c.get("backend") or "ssh").strip().lower()
    if kind == "local":
        return LocalDirBackend(c)
    return SSHBackend(c)


# ---------------------------------------------------------------------------
# Incremental Optional Workspace File Sync (zero-dependency, conservative)
# ---------------------------------------------------------------------------

def _load_ignore_patterns(ws_dir: Path, cfg: dict) -> Tuple[List[str], int, bool]:
    ws_cfg = cfg.get("workspace_sync") or {}
    patterns = list(ws_cfg.get("exclude_patterns") or DEFAULT_EXCLUDE_PATTERNS)
    include_git = bool(ws_cfg.get("include_git", False))
    if include_git:
        patterns = [p for p in patterns if p != ".git"]
    max_file_mb = int(ws_cfg.get("max_file_mb") or 50)
    ignore_file = ws_dir / ".agysyncignore"
    if ignore_file.is_file():
        for raw in ignore_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if line and not line.startswith("#"):
                patterns.append(line.rstrip("/"))
    return patterns, max_file_mb * 1024 * 1024, include_git


def _is_excluded(rel_posix: str, name: str, patterns: List[str]) -> bool:
    for pat in patterns:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_posix, pat):
            return True
    return False


def scan_workspace_manifest(
    ws_dir: Path,
    cfg: dict,
    cache_key: Optional[str] = None,
) -> Tuple[Dict[str, dict], dict]:
    """
    Scan workspace files with mtime+size hash caching and exclusion filters.
    Returns (files_map, stats_dict).
    """
    patterns, max_bytes, _ = _load_ignore_patterns(ws_dir, cfg)
    hash_cache_path = (CACHE_DIR / f"ws_hash_{cache_key}.json") if cache_key else None
    prev_cache = load_json(hash_cache_path, {"files": {}}).get("files", {}) if hash_cache_path else {}
    new_cache: Dict[str, dict] = {}
    files: Dict[str, dict] = {}
    skipped_large = 0
    total_bytes = 0
    ws_resolved = ws_dir.resolve()

    for root, dirs, filenames in os.walk(ws_dir, followlinks=False):
        root_p = Path(root)
        rel_root = "" if root_p == ws_dir else root_p.relative_to(ws_dir).as_posix()
        # Prune excluded directories in-place
        kept_dirs = []
        for d in sorted(dirs):
            rel_d = f"{rel_root}/{d}" if rel_root else d
            full_d = root_p / d
            if full_d.is_symlink():
                continue
            if _is_excluded(rel_d, d, patterns):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fn in sorted(filenames):
            rel_f = f"{rel_root}/{fn}" if rel_root else fn
            if _is_excluded(rel_f, fn, patterns):
                continue
            fp = root_p / fn
            if fp.is_symlink():
                continue
            try:
                fp_res = fp.resolve()
                if not str(fp_res).startswith(str(ws_resolved) + os.sep):
                    continue
                st = fp.stat()
            except OSError:
                continue
            if max_bytes > 0 and st.st_size > max_bytes:
                skipped_large += 1
                continue
            cached = prev_cache.get(rel_f)
            if (
                isinstance(cached, dict)
                and cached.get("size") == st.st_size
                and cached.get("mtime_ns") == st.st_mtime_ns
                and cached.get("sha256")
            ):
                digest = str(cached["sha256"])
            else:
                digest = sha256_file(fp)
            entry = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest}
            files[rel_f] = entry
            new_cache[rel_f] = entry
            total_bytes += st.st_size

    if hash_cache_path:
        save_json(hash_cache_path, {"files": new_cache})

    return files, {"file_count": len(files), "total_bytes": total_bytes, "skipped_large": skipped_large}


def sync_push_workspace(
    backend: StorageBackend,
    cfg: dict,
    pid: str,
    proj_name: str,
    ws_dir: Path,
    on_progress: Optional[Callable[[int, str], None]] = None,
) -> dict:
    """Incrementally push only changed workspace files to `v2/workspaces/<pid>/`."""
    if not ws_dir.is_dir():
        raise FileNotFoundError(f"本机找不到项目工作区目录: {ws_dir}")

    if on_progress:
        on_progress(5, "正在扫描工作区变动...")
    local_files, scan_stats = scan_workspace_manifest(ws_dir, cfg, cache_key=pid[:12])
    remote_manifest = backend.read_json(f"v2/workspaces/{pid}/manifest.json") or {"files": {}}
    remote_files = remote_manifest.get("files") or {}

    changed_paths = [
        rel
        for rel, meta in local_files.items()
        if rel not in remote_files or remote_files[rel].get("sha256") != meta["sha256"]
    ]
    delta_bytes = sum(local_files[r]["size"] for r in changed_paths)
    now_ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    new_manifest = {
        "project_id": pid,
        "name": proj_name,
        "updated_at": now_ts,
        "updated_by": get_device_id(),
        "os": current_os_key(),
        "file_count": scan_stats["file_count"],
        "total_bytes": scan_stats["total_bytes"],
        "skipped_large": scan_stats["skipped_large"],
        "files": local_files,
    }

    if not changed_paths and len(remote_files) == len(local_files):
        if on_progress:
            on_progress(100, f"无文件改动（共 {scan_stats['file_count']} 文件）")
        return {
            "uploaded_files": 0,
            "delta_bytes": 0,
            "manifest": new_manifest,
        }

    with tempfile.TemporaryDirectory() as td:
        stage = Path(td)
        save_json(stage / "manifest.json", new_manifest)
        for rel in changed_paths:
            src = ws_dir / rel
            dst = stage / "files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        if on_progress:
            on_progress(40, f"正在增量上传 {len(changed_paths)} 个文件 ({fmt_size(delta_bytes)})...")
        backend.upload_directory(stage, f"v2/workspaces/{pid}")

    if on_progress:
        on_progress(100, f"已同步 {len(changed_paths)} 个变动文件 ({fmt_size(delta_bytes)})")
    return {
        "uploaded_files": len(changed_paths),
        "delta_bytes": delta_bytes,
        "manifest": new_manifest,
    }


def sync_pull_workspace(
    backend: StorageBackend,
    cfg: dict,
    pid: str,
    proj_name: str,
    ws_dir: Path,
    on_progress: Optional[Callable[[int, str], None]] = None,
) -> dict:
    """
    Conservatively pull changed workspace files from `v2/workspaces/<pid>/`:
    - Only downloads files that are missing or differ by SHA256
    - Automatically backs up every local file before overwriting
    - Never deletes local-only files
    """
    remote_manifest = backend.read_json(f"v2/workspaces/{pid}/manifest.json")
    if not remote_manifest or not isinstance(remote_manifest.get("files"), dict):
        return {"downloaded_files": 0, "backed_up_files": 0, "skipped": True}

    remote_files: Dict[str, dict] = remote_manifest["files"]
    ws_dir.mkdir(parents=True, exist_ok=True)

    if on_progress:
        on_progress(5, "正在比对工作区文件差异...")
    local_files, _ = scan_workspace_manifest(ws_dir, cfg, cache_key=pid[:12])

    to_fetch = [
        rel
        for rel, rmeta in remote_files.items()
        if rel not in local_files or local_files[rel].get("sha256") != rmeta.get("sha256")
    ]
    if not to_fetch:
        if on_progress:
            on_progress(100, "工作区文件已是最新")
        return {"downloaded_files": 0, "backed_up_files": 0, "skipped": False}

    expected_bytes = sum(int(remote_files[r].get("size") or 0) for r in to_fetch)
    backed_up = 0
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    ws_backup_dir = BACKUPS_DIR / f"ws_{pid[:8]}_{stamp}"

    with tempfile.TemporaryDirectory() as td:
        troot = Path(td)
        delta_tar = troot / "ws_delta.tar.gz"
        if on_progress:
            on_progress(15, f"正在下载 {len(to_fetch)} 个变动文件 ({fmt_size(expected_bytes)})...")
        backend.download_files_tar(
            f"v2/workspaces/{pid}/files",
            to_fetch,
            delta_tar,
            expected_bytes=expected_bytes,
            on_progress=on_progress,
        )
        extracted = troot / "extracted"
        safe_extract_tar_gz(delta_tar, extracted)

        # Apply files conservatively (backup overwritten local files, never delete extra local files)
        ws_resolved = ws_dir.resolve()
        applied = 0
        for rel in to_fetch:
            src_f = extracted / rel
            if not src_f.is_file():
                continue
            dst_f = (ws_dir / rel).resolve()
            if not str(dst_f).startswith(str(ws_resolved) + os.sep):
                raise RuntimeError(f"非法工作区文件路径: {rel}")
            if dst_f.exists() and dst_f.is_file():
                bk = ws_backup_dir / rel
                bk.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst_f, bk)
                backed_up += 1
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)
            applied += 1

    if on_progress:
        on_progress(100, f"已更新 {applied} 个工作区文件" + (f"（覆盖前备份 {backed_up} 个）" if backed_up else ""))
    return {"downloaded_files": applied, "backed_up_files": backed_up, "skipped": False}


# ---------------------------------------------------------------------------
# Local catalog, rolling backups, & apply v2 archive bundle
# ---------------------------------------------------------------------------

def inspect_local_catalog(
    agy_dir: Optional[Path] = None,
    projects_dir: Optional[Path] = None,
) -> dict:
    agy_dir = agy_dir if agy_dir is not None else AGY_DIR
    projects_dir = projects_dir if projects_dir is not None else PROJECTS_DIR
    agy_running = len(detect_running_antigravity()) > 0
    projects: Dict[str, dict] = {}
    if projects_dir.exists():
        for fp in sorted(projects_dir.glob("*.json")):
            if not is_syncable_project_file(fp):
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                pid = str(data.get("id") or fp.stem)
                resources = data.get("projectResources", {}).get("resources", [])
                uri = resources[0].get("folderUri", "") if resources else ""
                projects[pid] = {
                    "id": pid,
                    "name": str(data.get("name") or fp.stem),
                    "folderUri": uri,
                }
            except Exception:
                continue

    conversations: Dict[str, dict] = {}
    sum_db = agy_dir / "conversation_summaries.db"
    if sum_db.exists():
        with tempfile.TemporaryDirectory() as td:
            clean = Path(td) / "sum.db"
            try:
                sqlite_clean_copy(sum_db, clean)
                conn = sqlite3.connect(str(clean))
                try:
                    rows = conn.execute(
                        "SELECT conversation_id, title, preview, step_count, last_modified_time, "
                        "workspace_uris, status, project_id, not_fully_idle "
                        "FROM conversation_summaries ORDER BY last_modified_time DESC"
                    ).fetchall()
                    for cid, title, preview, steps, lmt, w_uris, status, pid, nfi in rows:
                        db_file = agy_dir / "conversations" / f"{cid}.db"
                        wal_file = agy_dir / "conversations" / f"{cid}.db-wal"
                        has_wal = wal_file.exists()
                        is_running_row = (status == "CASCADE_RUN_STATUS_RUNNING") or bool(nfi)
                        is_active = bool(agy_running and (has_wal or is_running_row))
                        uris: List[str] = []
                        try:
                            parsed = json.loads(w_uris or "[]")
                            if isinstance(parsed, list):
                                uris = [str(u) for u in parsed]
                        except Exception:
                            pass
                        p_name = ""
                        if pid and pid in projects:
                            p_name = projects[pid]["name"]
                        elif uris:
                            p_name = urllib.parse.unquote(uris[0].rstrip("/").split("/")[-1])
                        conversations[cid] = {
                            "id": cid,
                            "title": (title or "").strip() or (preview or "").strip() or cid[:8],
                            "steps": int(steps or 0),
                            "last_modified_time": str(lmt or ""),
                            "workspace_uris": uris,
                            "project_id": str(pid or ""),
                            "project_name": p_name or "未归类",
                            "status": str(status or ""),
                            "has_db": db_file.exists(),
                            "has_wal": has_wal,
                            "is_active": is_active,
                        }
                finally:
                    conn.close()
            except Exception:
                pass

    return {"agy_running": agy_running, "projects": projects, "conversations": conversations}


def _ver_tuple(item: Optional[dict]) -> Tuple[str, int]:
    if not item:
        return ("", 0)
    return (str(item.get("last_modified_time") or ""), int(item.get("steps") or item.get("step_count") or 0))


def build_local_backup(agy_dir: Path, projects_dir: Path, keep_backups: int = 5) -> Path:
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bdir = BACKUPS_DIR / stamp
    bdir.mkdir(parents=True, exist_ok=True)

    sum_db = agy_dir / "conversation_summaries.db"
    if sum_db.exists():
        sqlite_clean_copy(sum_db, bdir / "conversation_summaries.db")
    for sub in ("conversations", "annotations", "brain"):
        src = agy_dir / sub
        dst = bdir / sub
        dst.mkdir(parents=True, exist_ok=True)
        if not src.exists():
            continue
        if sub == "conversations":
            for f in sorted(src.glob("*.db")):
                sqlite_clean_copy(f, dst / f.name)
        elif sub == "annotations":
            for f in sorted(src.iterdir()):
                if f.is_file():
                    shutil.copy2(f, dst / f.name)
        else:
            for d in sorted(src.iterdir()):
                if d.is_dir():
                    shutil.copytree(d, dst / d.name, dirs_exist_ok=True)
    if projects_dir.exists():
        pdst = bdir / "projects"
        pdst.mkdir(parents=True, exist_ok=True)
        for fp in sorted(projects_dir.glob("*.json")):
            if is_syncable_project_file(fp):
                shutil.copy2(fp, pdst / fp.name)

    # Prune only conversation backups (keep workspace backups separately up to keep_backups)
    existing = sorted([d for d in BACKUPS_DIR.iterdir() if d.is_dir() and not d.name.startswith("ws_")])
    if keep_backups > 0 and len(existing) > keep_backups:
        for old in existing[: len(existing) - keep_backups]:
            shutil.rmtree(old, ignore_errors=True)
    ws_existing = sorted([d for d in BACKUPS_DIR.iterdir() if d.is_dir() and d.name.startswith("ws_")])
    if keep_backups > 0 and len(ws_existing) > keep_backups:
        for old in ws_existing[: len(ws_existing) - keep_backups]:
            shutil.rmtree(old, ignore_errors=True)
    return bdir


def apply_v2_bundle_to_local(
    bundle_root: Path,
    agy_dir: Path,
    projects_dir: Path,
    path_map: dict,
    target_os: str,
    win_style: str = "colon",
    only_cids: Optional[List[str]] = None,
    force: bool = False,
    local_projects: Optional[Dict[str, dict]] = None,
) -> dict:
    agy_dir.mkdir(parents=True, exist_ok=True)
    (agy_dir / "conversations").mkdir(parents=True, exist_ok=True)
    (agy_dir / "annotations").mkdir(parents=True, exist_ok=True)
    (agy_dir / "brain").mkdir(parents=True, exist_ok=True)

    schema_file = bundle_root / "schema.json"
    schema_data = load_json(schema_file, {}) if schema_file.exists() else None
    sum_db = agy_dir / "conversation_summaries.db"
    if sum_db.exists():
        with tempfile.TemporaryDirectory() as td:
            clean = Path(td) / "local_sum.db"
            sqlite_clean_copy(sum_db, clean)
            for ext in ("-wal", "-shm"):
                side = Path(str(sum_db) + ext)
                if side.exists():
                    side.unlink()
            shutil.copy2(clean, sum_db)
    else:
        ensure_summaries_db_schema(sum_db, schema_data)

    local_cat = inspect_local_catalog(agy_dir, projects_dir)
    local_convs = local_cat["conversations"]

    archives_dir = bundle_root / "archives"
    discovered = sorted([f.name[:-7] for f in archives_dir.glob("*.tar.gz")]) if archives_dir.exists() else []
    target_cids = [c for c in (only_cids if only_cids is not None else discovered) if c in discovered]

    applied_cids: List[str] = []
    skipped_local_newer: List[str] = []
    needed_pids: List[str] = []

    for cid in target_cids:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            safe_extract_tar_gz(archives_dir / f"{cid}.tar.gz", sdir)
            meta = load_json(sdir / "meta.json", {})
            local_item = local_convs.get(cid)
            if local_item and not force and _ver_tuple(local_item) > _ver_tuple(meta):
                skipped_local_newer.append(cid)
                continue

            src_cdb = sdir / "conversation.db"
            if src_cdb.exists():
                dst_cdb = agy_dir / "conversations" / f"{cid}.db"
                for ext in ("-wal", "-shm"):
                    side = Path(str(dst_cdb) + ext)
                    if side.exists():
                        side.unlink()
                shutil.copy2(src_cdb, dst_cdb)
                chk = sqlite3.connect(str(dst_cdb))
                try:
                    res = chk.execute("PRAGMA integrity_check").fetchone()
                    if not res or res[0] != "ok":
                        raise RuntimeError(f"会话库校验失败: {cid}")
                finally:
                    chk.close()

            src_ann = sdir / "annotation.pbtxt"
            if src_ann.exists():
                shutil.copy2(src_ann, agy_dir / "annotations" / f"{cid}.pbtxt")

            src_brain = sdir / "brain"
            if src_brain.exists() and src_brain.is_dir():
                dst_brain = agy_dir / "brain" / cid
                if dst_brain.exists():
                    shutil.rmtree(dst_brain)
                shutil.copytree(src_brain, dst_brain)

            rows_file = sdir / "summary_rows.json"
            if rows_file.exists():
                import_session_summary_rows(sum_db, load_json(rows_file, {}))

            pid = str(meta.get("project_id") or "")
            if pid and pid not in needed_pids:
                needed_pids.append(pid)
            applied_cids.append(cid)

    proj_src_dir = bundle_root / "projects"
    projects_synced = 0
    synced_pids: List[str] = []
    if proj_src_dir.exists():
        projects_dir.mkdir(parents=True, exist_ok=True)
        for pid in needed_pids:
            fp = proj_src_dir / f"{pid}.json"
            if fp.exists() and is_syncable_project_file(fp):
                shutil.copy2(fp, projects_dir / fp.name)
                projects_synced += 1
                synced_pids.append(pid)

    rw_stats = rewrite_local_uris(
        agy_dir,
        projects_dir,
        path_map,
        target_os=target_os,
        win_style=win_style,
        only_cids=applied_cids,
        only_pids=synced_pids,
        local_projects=local_projects,
    )

    proto_cache = agy_dir / "agyhub_summaries_proto.pb"
    if proto_cache.exists():
        proto_cache.unlink()

    conn = sqlite3.connect(str(sum_db))
    try:
        res = conn.execute("PRAGMA integrity_check").fetchone()
        if not res or res[0] != "ok":
            raise RuntimeError(f"汇总库完整性校验失败: {res}")
    finally:
        conn.close()

    return {
        "applied": applied_cids,
        "skipped_local_newer": skipped_local_newer,
        "projects_synced": projects_synced,
        "rewrite": rw_stats,
    }


def fetch_remote_catalog(backend: StorageBackend, timeout: int = 12) -> Optional[dict]:
    return backend.read_json("v2/catalog.json", timeout=timeout)


def resolve_selection_cids(
    catalog_convs: Dict[str, dict],
    ids: Optional[List[str]],
    projects: Optional[List[str]],
) -> List[str]:
    if not ids and not projects:
        return list(catalog_convs.keys())
    selected: List[str] = []
    id_filters = [x.strip() for x in (ids or []) if x.strip()]
    proj_filters = [x.strip().lower() for x in (projects or []) if x.strip()]

    for cid, info in catalog_convs.items():
        matched = False
        for q in id_filters:
            if cid == q or cid.startswith(q):
                matched = True
                break
        if not matched and proj_filters:
            pid = str(info.get("project_id") or "").lower()
            pname = str(info.get("project_name") or "").lower()
            if pid in proj_filters or pname in proj_filters:
                matched = True
        if matched:
            selected.append(cid)
    return selected


# ---------------------------------------------------------------------------
# Progress tracker
# ---------------------------------------------------------------------------

class SessionProgressTracker:
    def __init__(self, mode: str, items: List[Tuple[str, str]]) -> None:
        self.mode = mode
        self.items: List[dict] = [
            {"cid": cid, "title": title, "status": "pending", "pct": 0, "size_text": "", "detail": "等待中"}
            for cid, title in items
        ]
        self.by_cid = {it["cid"]: it for it in self.items}
        self.phase = "准备中..."
        self.emit()

    def add_item(self, item_id: str, title: str) -> None:
        if item_id in self.by_cid:
            return
        it = {"cid": item_id, "title": title, "status": "pending", "pct": 0, "size_text": "", "detail": "等待中"}
        self.items.append(it)
        self.by_cid[item_id] = it
        self.emit()

    def update(
        self,
        cid: str,
        status: Optional[str] = None,
        pct: Optional[int] = None,
        size_text: Optional[str] = None,
        detail: Optional[str] = None,
        phase: Optional[str] = None,
    ) -> None:
        it = self.by_cid.get(cid)
        if it is not None:
            if status is not None:
                it["status"] = status
            if pct is not None:
                it["pct"] = max(0, min(100, int(pct)))
            if size_text is not None:
                it["size_text"] = size_text
            if detail is not None:
                it["detail"] = detail
        if phase is not None:
            self.phase = phase
        self.emit()

    def set_phase(self, phase: str) -> None:
        self.phase = phase
        self.emit()

    def emit(self) -> None:
        total = len(self.items)
        done = sum(1 for it in self.items if it["status"] in ("done", "skipped"))
        overall = int(round(sum(it["pct"] for it in self.items) / total)) if total else 100
        emit_progress(
            {
                "mode": self.mode,
                "phase": self.phase,
                "done_count": done,
                "total_count": total,
                "overall_pct": overall,
                "items": self.items,
            }
        )


# ---------------------------------------------------------------------------
# CLI subcommands
# ---------------------------------------------------------------------------

def cmd_status(args: argparse.Namespace) -> None:
    cfg = load_config()
    backend = get_backend(cfg)
    local_cat = inspect_local_catalog()
    staged = load_json(STAGED_MANIFEST_PATH, {})
    print("=== Antigravity Sync v4.0 状态 ===")
    print(f"当前设备:       {platform.system()} ({current_os_key()}) · {get_device_id()}")
    print(f"Antigravity:    {'运行中' if local_cat['agy_running'] else '已关闭'}")
    active_cnt = sum(1 for c in local_cat["conversations"].values() if c["is_active"])
    print(f"本地会话/项目:  {len(local_cat['conversations'])} 个会话（其中 {active_cnt} 个活跃中）, {len(local_cat['projects'])} 个项目")
    if staged.get("sessions"):
        print(f"待应用暂存区:   {len(staged['sessions'])} 个会话（关闭 Antigravity 后运行 `agy-sync apply-staged`）")

    ok, msg = backend.check_connection(init_dirs=False)
    print(f"同步后端:       {backend.describe()} -> {'已连接' if ok else '未连接 (' + msg + ')'}")
    if ok:
        remote_cat = fetch_remote_catalog(backend)
        if remote_cat:
            ws_cnt = len(remote_cat.get("workspaces") or {})
            print(
                f"远端内容:       {len(remote_cat.get('conversations', {}))} 个会话, "
                f"{ws_cnt} 个工作区快照（更新于 {remote_cat.get('updated_at', '-')}）"
            )
        else:
            print("远端内容:       0 个会话（尚无推送记录）")


def cmd_push(args: argparse.Namespace) -> None:
    cfg = load_config()
    backend = get_backend(cfg)
    local_cat = inspect_local_catalog()
    local_convs = local_cat["conversations"]
    local_projs = local_cat["projects"]
    eff_local_projs = load_effective_local_projects(PROJECTS_DIR, current_os_key())

    explicit_selection = bool(args.id or args.project)
    selected_cids = resolve_selection_cids(local_convs, args.id, args.project)
    if not selected_cids:
        print("[提示] 没有匹配到任何需要推送的本地会话。", file=sys.stderr)
        sys.exit(1)

    to_push: List[str] = []
    skipped_active: List[str] = []
    for cid in selected_cids:
        info = local_convs[cid]
        if info["is_active"] and not (args.allow_active or args.dry_run):
            skipped_active.append(cid)
        else:
            to_push.append(cid)

    if skipped_active:
        names = ", ".join(f"{local_convs[c]['title']} ({c[:8]})" for c in skipped_active)
        if explicit_selection and not to_push:
            print(f"[保守拦截] 选中的会话正在活跃运行中，为保证一致性已中止推送: {names}", file=sys.stderr)
            print("建议等待该会话空闲后再推；如确认需做只读热快照，请加 --allow-active。", file=sys.stderr)
            sys.exit(2)
        print(f"[安全跳过] 以下活跃中的会话已自动跳过: {names}")

    if not to_push:
        print("[提示] 当前没有可安全推送的空闲会话。")
        return

    tracker = SessionProgressTracker("push", [(c, local_convs[c]["title"]) for c in to_push])

    # Pre-register workspace items in progress tracker if --include-workspace
    ws_pids_to_push: List[str] = []
    if getattr(args, "include_workspace", False):
        for cid in to_push:
            pid = local_convs[cid].get("project_id", "")
            if pid and pid not in ws_pids_to_push and pid in eff_local_projs:
                ws_pids_to_push.append(pid)
                pname = eff_local_projs[pid].get("name") or local_projs.get(pid, {}).get("name") or pid[:8]
                tracker.add_item(f"ws:{pid}", f"[工作区文件] {pname}")

    remote_cat: dict = {"version": 2, "projects": {}, "conversations": {}, "workspaces": {}}
    if not args.dry_run:
        tracker.set_phase(f"正在连接 {backend.describe()} ...")
        ok, msg = backend.check_connection(init_dirs=True)
        if not ok:
            print(f"[错误] 无法连接同步中心: {msg}", file=sys.stderr)
            sys.exit(1)
        fetched = fetch_remote_catalog(backend)
        if fetched:
            remote_cat = fetched
            remote_cat.setdefault("projects", {})
            remote_cat.setdefault("conversations", {})
            remote_cat.setdefault("workspaces", {})

    my_id = get_device_id()
    sum_db = AGY_DIR / "conversation_summaries.db"
    if not sum_db.exists():
        print("[错误] 找不到本地 conversation_summaries.db。", file=sys.stderr)
        sys.exit(1)

    uploaded_count = 0
    skipped_resume_count = 0
    needed_pids: List[str] = []
    checkpoint = load_json(PUSH_CHECKPOINT_PATH, {"sessions": {}})
    cp_sessions: Dict[str, dict] = checkpoint.setdefault("sessions", {})

    with tempfile.TemporaryDirectory() as td:
        troot = Path(td)
        clean_sum = troot / "clean_summaries.db"
        tracker.set_phase("正在生成本地 SQLite 只读快照...")
        sqlite_clean_copy(sum_db, clean_sum)
        schema_data = export_summaries_schema(sum_db)

        for idx, cid in enumerate(to_push, 1):
            info = local_convs[cid]
            r_info = remote_cat.get("conversations", {}).get(cid)
            cp_info = cp_sessions.get(cid)
            l_ver = _ver_tuple(info)
            r_ver = _ver_tuple(r_info)
            cp_ver = _ver_tuple(cp_info)

            if r_info and not args.force and r_info.get("pushed_by") != my_id and r_ver > l_ver:
                print(f"[{idx}/{len(to_push)}] [冲突保护跳过] {info['title']}（远端版本更新，请先拉取）")
                tracker.update(cid, status="skipped", pct=100, detail="远端更新 · 已跳过")
                continue

            resumed_meta = None
            if (
                not args.dry_run
                and not args.force
                and r_info
                and r_info.get("archive_format") == "tar.gz"
                and r_ver == l_ver
                and r_info.get("archive_sha256")
            ):
                resumed_meta = r_info
            elif (
                not args.dry_run
                and not args.force
                and cp_info
                and cp_info.get("archive_format") == "tar.gz"
                and cp_ver == l_ver
                and cp_info.get("archive_sha256")
            ):
                resumed_meta = cp_info

            if resumed_meta is not None:
                sz = fmt_size(int(resumed_meta.get("archive_size") or 0))
                print(f"[{idx}/{len(to_push)}] [断点续传跳过] {info['title']} ({sz}) 远端已是最新")
                tracker.update(cid, status="skipped", pct=100, size_text=sz, detail="已是最新 · 跳过")
                remote_cat["conversations"][cid] = resumed_meta
                skipped_resume_count += 1
                pid = info["project_id"]
                if pid and pid in local_projs and pid not in needed_pids:
                    needed_pids.append(pid)
                continue

            tracker.update(
                cid,
                status="packing",
                pct=5,
                detail="正在压缩打包...",
                phase=f"正在打包 [{idx}/{len(to_push)}] {info['title']}",
            )
            now_ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            meta = {
                "id": cid,
                "title": info["title"],
                "project_id": info["project_id"],
                "project_name": info["project_name"],
                "workspace_uris": info["workspace_uris"],
                "steps": info["steps"],
                "last_modified_time": info["last_modified_time"],
                "pushed_at": now_ts,
                "pushed_by": my_id,
                "os": current_os_key(),
                "archive_format": "tar.gz",
            }
            arc_path = troot / "archives" / f"{cid}.tar.gz"
            arc_size, arc_sha = pack_session_archive(
                cid,
                AGY_DIR,
                clean_sum,
                arc_path,
                meta_extra=meta,
                sanitize_idle=info["is_active"],
            )
            meta["archive_size"] = arc_size
            meta["archive_sha256"] = arc_sha
            sz_text = fmt_size(arc_size)

            if args.dry_run:
                print(f"[{idx}/{len(to_push)}] [Dry-Run] {info['title']} -> 单包 {sz_text}")
                tracker.update(cid, status="done", pct=100, size_text=sz_text, detail=f"{sz_text} · 校验通过")
                uploaded_count += 1
                continue

            print(f"[{idx}/{len(to_push)}] 上传会话单包: {info['title']} ({sz_text})")
            tracker.update(
                cid,
                status="uploading",
                pct=10,
                size_text=sz_text,
                detail=f"正在上传 {sz_text}...",
                phase=f"正在上传 [{idx}/{len(to_push)}] {info['title']} ({sz_text})",
            )
            try:
                backend.upload_file(
                    arc_path,
                    f"v2/archives/{cid}.tar.gz",
                    on_progress=lambda p, detail, _c=cid: tracker.update(
                        _c, status="uploading", pct=10 + int(p * 0.88), detail=detail
                    ),
                )
            except Exception as e:
                tracker.update(cid, status="error", detail=str(e)[:80])
                print(f"[错误] {e}", file=sys.stderr)
                sys.exit(1)

            cp_sessions[cid] = meta
            save_json(PUSH_CHECKPOINT_PATH, checkpoint)
            remote_cat["conversations"][cid] = meta
            pid = info["project_id"]
            if pid and pid in local_projs and pid not in needed_pids:
                needed_pids.append(pid)

            uploaded_count += 1
            tracker.update(cid, status="done", pct=100, size_text=sz_text, detail=f"{sz_text} · 已完成")

        # Optional incremental workspace file sync
        ws_pushed_total = 0
        for pid in ws_pids_to_push:
            ws_dir = Path(eff_local_projs[pid]["local_path"])
            pname = eff_local_projs[pid].get("name") or local_projs.get(pid, {}).get("name") or pid[:8]
            ws_key = f"ws:{pid}"
            if args.dry_run:
                _, st = scan_workspace_manifest(ws_dir, cfg, cache_key=pid[:12])
                print(f"[Dry-Run] 工作区 {pname}: {st['file_count']} 文件 ({fmt_size(st['total_bytes'])}, 跳过超大 {st['skipped_large']} 个)")
                tracker.update(ws_key, status="done", pct=100, detail=f"{st['file_count']} 文件 · 校验通过")
                continue
            print(f"正在增量同步工作区文件: {pname} ({ws_dir})")
            tracker.update(ws_key, status="uploading", pct=10, phase=f"正在增量同步工作区: {pname}")
            try:
                wres = sync_push_workspace(
                    backend,
                    cfg,
                    pid,
                    pname,
                    ws_dir,
                    on_progress=lambda p, d, _k=ws_key: tracker.update(_k, status="uploading", pct=p, detail=d),
                )
                wm = wres["manifest"]
                remote_cat["workspaces"][pid] = {
                    "project_id": pid,
                    "name": pname,
                    "file_count": wm["file_count"],
                    "total_bytes": wm["total_bytes"],
                    "skipped_large": wm["skipped_large"],
                    "updated_at": wm["updated_at"],
                    "updated_by": my_id,
                }
                ws_pushed_total += wres["uploaded_files"]
                tracker.update(
                    ws_key,
                    status="done",
                    pct=100,
                    detail=f"变动 {wres['uploaded_files']} 文件 · 共 {wm['file_count']} 文件",
                )
            except Exception as e:
                tracker.update(ws_key, status="error", detail=str(e)[:80])
                print(f"[错误] 同步工作区 {pname} 失败: {e}", file=sys.stderr)
                sys.exit(1)

        if args.dry_run:
            print(f"[Dry-Run] {uploaded_count} 个会话校验通过，未上传。")
            return

        tracker.set_phase("正在提交目录索引与同步工具...")
        meta_batch = troot / "batch_upload"
        save_json(meta_batch / "v2" / "schema.json", schema_data)

        if cfg.get("sync_projects", True):
            for pid in needed_pids:
                p_file = PROJECTS_DIR / f"{pid}.json"
                if p_file.exists() and is_syncable_project_file(p_file):
                    (meta_batch / "v2" / "projects").mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p_file, meta_batch / "v2" / "projects" / f"{pid}.json")
                    remote_cat["projects"][pid] = local_projs[pid]

        now_ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        remote_cat["version"] = 2
        remote_cat["updated_at"] = now_ts
        remote_cat["updated_by"] = my_id
        save_json(meta_batch / "v2" / "catalog.json", remote_cat)

        if cfg.get("sync_tools", True):
            (meta_batch / "tools").mkdir(parents=True, exist_ok=True)
            for fn in TOOL_FILES:
                fp = SYNC_HOME / fn
                if fp.exists():
                    shutil.copy2(fp, meta_batch / "tools" / fn)

        backend.upload_directory(meta_batch)

        for cid in to_push:
            cp_sessions.pop(cid, None)
        save_json(PUSH_CHECKPOINT_PATH, checkpoint)

        save_json(
            LAST_SYNC_PATH,
            {"action": "push", "timestamp": now_ts, "count": uploaded_count, "device_id": my_id},
        )
        parts = [f"会话上传 {uploaded_count} 个"]
        if skipped_resume_count:
            parts.append(f"断点跳过 {skipped_resume_count} 个")
        if ws_pids_to_push:
            parts.append(f"工作区更新 {ws_pushed_total} 文件")
        summary_msg = "推送完成：" + "，".join(parts)
        tracker.set_phase(summary_msg)
        print(f"[成功] {summary_msg}！")


def cmd_pull(args: argparse.Namespace) -> None:
    cfg = load_config()
    backend = get_backend(cfg)
    agy_running = len(detect_running_antigravity()) > 0
    if agy_running and not args.stage:
        ensure_antigravity_closed()

    ok, msg = backend.check_connection(init_dirs=False)
    if not ok:
        print(f"[错误] 无法连接同步中心: {msg}", file=sys.stderr)
        sys.exit(1)

    remote_cat = fetch_remote_catalog(backend)
    if not remote_cat or not remote_cat.get("conversations"):
        print("[错误] 同步中心尚无会话记录，请先在源设备推送。", file=sys.stderr)
        sys.exit(1)

    remote_convs = remote_cat["conversations"]
    selected_cids = resolve_selection_cids(remote_convs, args.id, args.project)
    if not selected_cids:
        print("[提示] 同步中心没有匹配到需要拉取的会话。", file=sys.stderr)
        sys.exit(1)

    if getattr(args, "project_dir", None):
        updates: Dict[str, dict] = {}
        remote_projs = remote_cat.get("projects") or {}
        for spec in args.project_dir:
            if "=" not in spec:
                continue
            key, pdir = spec.split("=", 1)
            key, pdir = key.strip(), pdir.strip()
            if not key or not pdir:
                continue
            matched_pid = None
            matched_name = key
            for pid, pinfo in remote_projs.items():
                if pid == key or str(pinfo.get("name", "")).lower() == key.lower():
                    matched_pid = pid
                    matched_name = str(pinfo.get("name") or pid)
                    break
            updates[matched_pid or key] = {"name": matched_name, "local_path": pdir}
        if updates:
            save_local_projects_map(updates)

    eff_local_projs = load_effective_local_projects(PROJECTS_DIR, current_os_key())
    tracker = SessionProgressTracker(
        "stage" if args.stage else "pull",
        [(c, str(remote_convs[c].get("title") or c[:8])) for c in selected_cids],
    )

    ws_pids_to_pull: List[str] = []
    remote_ws_map = remote_cat.get("workspaces") or {}
    if getattr(args, "include_workspace", False):
        for cid in selected_cids:
            pid = str(remote_convs[cid].get("project_id") or "")
            if pid and pid in remote_ws_map and pid in eff_local_projs and pid not in ws_pids_to_pull:
                ws_pids_to_pull.append(pid)
                pname = str(remote_ws_map[pid].get("name") or pid[:8])
                tracker.add_item(f"ws:{pid}", f"[工作区文件] {pname}")

    tracker.set_phase(f"正在从 {backend.describe()} 拉取...")
    DOWNLOAD_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    local_pm = load_json(PATH_MAP_PATH, {"mappings": []})

    def fetch_into_bundle(dest_root: Path) -> List[str]:
        (dest_root / "archives").mkdir(parents=True, exist_ok=True)
        (dest_root / "projects").mkdir(parents=True, exist_ok=True)
        schema_data = backend.read_json("v2/schema.json")
        if schema_data:
            save_json(dest_root / "schema.json", schema_data)

        needed_pids: List[str] = []
        for idx, cid in enumerate(selected_cids, 1):
            info = remote_convs[cid]
            title = str(info.get("title") or cid[:8])
            expected_sha = str(info.get("archive_sha256") or "")
            expected_size = int(info.get("archive_size") or 0)
            sz_text = fmt_size(expected_size) if expected_size else ""
            cached_arc = DOWNLOAD_CACHE_DIR / f"{cid}.tar.gz"
            target_arc = dest_root / "archives" / f"{cid}.tar.gz"

            if cached_arc.exists() and expected_sha and sha256_file(cached_arc) == expected_sha:
                shutil.copy2(cached_arc, target_arc)
                print(f"[{idx}/{len(selected_cids)}] [本地缓存命中] {title} ({sz_text})")
                tracker.update(
                    cid,
                    status="done" if args.stage else "applying",
                    pct=90 if not args.stage else 100,
                    size_text=sz_text,
                    detail="命中缓存 · 无需重下",
                )
            else:
                print(f"[{idx}/{len(selected_cids)}] 下载会话单包: {title} ({sz_text})")
                tracker.update(
                    cid,
                    status="downloading",
                    pct=5,
                    size_text=sz_text,
                    detail=f"正在下载 {sz_text}...",
                    phase=f"正在下载 [{idx}/{len(selected_cids)}] {title}",
                )
                try:
                    backend.download_file(
                        f"v2/archives/{cid}.tar.gz",
                        cached_arc,
                        expected_size=expected_size,
                        on_progress=lambda p, detail, _c=cid: tracker.update(
                            _c, status="downloading", pct=5 + int(p * 0.85), detail=detail
                        ),
                    )
                    if expected_sha and sha256_file(cached_arc) != expected_sha:
                        cached_arc.unlink(missing_ok=True)
                        raise RuntimeError(f"下载校验失败（SHA256 不匹配）: {title}")
                    shutil.copy2(cached_arc, target_arc)
                except Exception as e:
                    tracker.update(cid, status="error", detail=str(e)[:80])
                    print(f"[错误] {e}", file=sys.stderr)
                    sys.exit(1)

            pid = str(info.get("project_id") or "")
            if pid and pid not in needed_pids:
                needed_pids.append(pid)

        if cfg.get("sync_projects", True):
            for pid in needed_pids:
                pdata = backend.read_json(f"v2/projects/{pid}.json")
                if pdata:
                    save_json(dest_root / "projects" / f"{pid}.json", pdata)
        return needed_pids

    def pull_workspaces_now() -> int:
        total_ws_files = 0
        for pid in ws_pids_to_pull:
            ws_dir = Path(eff_local_projs[pid]["local_path"])
            pname = str(remote_ws_map[pid].get("name") or pid[:8])
            ws_key = f"ws:{pid}"
            print(f"正在增量拉取工作区文件: {pname} -> {ws_dir}")
            tracker.update(ws_key, status="downloading", pct=10, phase=f"正在拉取工作区文件: {pname}")
            wres = sync_pull_workspace(
                backend,
                cfg,
                pid,
                pname,
                ws_dir,
                on_progress=lambda p, d, _k=ws_key: tracker.update(_k, status="downloading", pct=p, detail=d),
            )
            total_ws_files += wres["downloaded_files"]
            tracker.update(
                ws_key,
                status="done",
                pct=100,
                detail=f"更新 {wres['downloaded_files']} 文件" + (f"（备份 {wres['backed_up_files']}）" if wres["backed_up_files"] else ""),
            )
        return total_ws_files

    if args.stage:
        STAGED_DIR.mkdir(parents=True, exist_ok=True)
        fetch_into_bundle(STAGED_DIR)
        manifest = load_json(STAGED_MANIFEST_PATH, {"sessions": {}})
        manifest.setdefault("sessions", {})
        now_ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for cid in selected_cids:
            manifest["sessions"][cid] = remote_convs[cid]
            tracker.update(cid, status="done", pct=100, detail="已暂存 · 待关闭软件后应用")
            (DOWNLOAD_CACHE_DIR / f"{cid}.tar.gz").unlink(missing_ok=True)
        manifest["updated_at"] = now_ts
        save_json(STAGED_MANIFEST_PATH, manifest)
        ws_cnt = pull_workspaces_now()
        msg_done = f"已暂存 {len(selected_cids)} 个会话" + (f"，并更新 {ws_cnt} 个工作区文件" if ws_pids_to_pull else "")
        tracker.set_phase(msg_done)
        print(f"[成功] {msg_done}！关闭 Antigravity 后点击「一键应用暂存」即可秒级生效。")
        return

    with tempfile.TemporaryDirectory() as td:
        troot = Path(td)
        fetch_into_bundle(troot)
        tracker.set_phase("正在创建本机回滚备份并合并会话...")
        bdir = build_local_backup(AGY_DIR, PROJECTS_DIR, keep_backups=int(cfg.get("keep_backups", 5)))
        print(f"已自动备份本机至: {bdir}")
        target_os = current_os_key()
        win_style = detect_windows_uri_style(cfg, PROJECTS_DIR)
        res = apply_v2_bundle_to_local(
            troot,
            AGY_DIR,
            PROJECTS_DIR,
            local_pm,
            target_os=target_os,
            win_style=win_style,
            only_cids=selected_cids,
            force=bool(args.force),
            local_projects=eff_local_projs,
        )
        for cid in res["applied"]:
            tracker.update(cid, status="done", pct=100, detail="已导入生效")
            (DOWNLOAD_CACHE_DIR / f"{cid}.tar.gz").unlink(missing_ok=True)
        for cid in res["skipped_local_newer"]:
            tracker.update(cid, status="skipped", pct=100, detail="本机更新 · 保守跳过")
            (DOWNLOAD_CACHE_DIR / f"{cid}.tar.gz").unlink(missing_ok=True)

        ws_cnt = pull_workspaces_now()
        now_ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        save_json(
            LAST_SYNC_PATH,
            {"action": "pull", "timestamp": now_ts, "count": len(res["applied"]), "device_id": get_device_id()},
        )
        done_msg = f"拉取完成：导入 {len(res['applied'])} 个会话" + (f"，更新 {ws_cnt} 个工作区文件" if ws_pids_to_pull else "")
        tracker.set_phase(done_msg)
        print(f"[成功] {done_msg}！")
        if res["skipped_local_newer"]:
            print(f"[保守跳过] {len(res['skipped_local_newer'])} 个会话本机版本更新，未覆盖。")


def cmd_apply_staged(args: argparse.Namespace) -> None:
    cfg = load_config()
    ensure_antigravity_closed()
    manifest = load_json(STAGED_MANIFEST_PATH, {})
    staged_sessions = manifest.get("sessions", {})
    if not staged_sessions:
        print("[提示] 暂存区为空，无需应用。")
        return

    print("1/2 正在创建本机自动回滚备份...")
    bdir = build_local_backup(AGY_DIR, PROJECTS_DIR, keep_backups=int(cfg.get("keep_backups", 5)))
    print(f"    已备份至: {bdir}")
    print(f"2/2 正在将暂存区的 {len(staged_sessions)} 个会话合并到本机...")
    pm = load_json(PATH_MAP_PATH, {"mappings": []})
    target_os = current_os_key()
    win_style = detect_windows_uri_style(cfg, PROJECTS_DIR)
    eff_local_projs = load_effective_local_projects(PROJECTS_DIR, target_os)
    res = apply_v2_bundle_to_local(
        STAGED_DIR,
        AGY_DIR,
        PROJECTS_DIR,
        pm,
        target_os=target_os,
        win_style=win_style,
        only_cids=list(staged_sessions.keys()),
        force=bool(args.force),
        local_projects=eff_local_projs,
    )
    shutil.rmtree(STAGED_DIR, ignore_errors=True)
    now_ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    save_json(
        LAST_SYNC_PATH,
        {"action": "apply-staged", "timestamp": now_ts, "count": len(res["applied"]), "device_id": get_device_id()},
    )
    print(f"[成功] 已应用 {len(res['applied'])} 个暂存会话并清空暂存区！现在可以打开 Antigravity。")


def cmd_clear_staged(args: argparse.Namespace) -> None:
    if STAGED_DIR.exists():
        shutil.rmtree(STAGED_DIR, ignore_errors=True)
        print("[成功] 已清空暂存区。")
    else:
        print("[提示] 暂存区本来就是空的。")


def cmd_remap(args: argparse.Namespace) -> None:
    cfg = load_config()
    ensure_antigravity_closed()
    pm = load_json(PATH_MAP_PATH, {"mappings": []})
    target_os = args.target_os or current_os_key()
    win_style = detect_windows_uri_style(cfg, PROJECTS_DIR)
    eff_local_projs = load_effective_local_projects(PROJECTS_DIR, target_os)
    bdir = build_local_backup(AGY_DIR, PROJECTS_DIR, keep_backups=int(cfg.get("keep_backups", 5)))
    print(f"已创建自动备份: {bdir}")
    rw = rewrite_local_uris(
        AGY_DIR,
        PROJECTS_DIR,
        pm,
        target_os=target_os,
        win_style=win_style,
        local_projects=eff_local_projs,
    )
    proto_cache = AGY_DIR / "agyhub_summaries_proto.pb"
    if proto_cache.exists():
        proto_cache.unlink()
    print(
        f"[成功] 已完成路径重映射 (目标: {target_os}): "
        f"项目 {rw['projects_updated']}, 摘要 {rw['summary_rows_updated']}, 会话库 {rw['conv_dbs_updated']}。"
    )


def cmd_restore(args: argparse.Namespace) -> None:
    ensure_antigravity_closed()
    if not BACKUPS_DIR.exists():
        print("暂无本地备份可恢复。")
        return
    backups = sorted([d for d in BACKUPS_DIR.iterdir() if d.is_dir() and not d.name.startswith("ws_")])
    if not backups:
        print("暂无本地会话备份可恢复。")
        return
    if not args.backup:
        print("可用本地备份列表（使用 `agy-sync restore <名称>` 恢复）：")
        for b in backups:
            print(f"  - {b.name}")
        return
    chosen = backups[-1] if args.backup == "latest" else BACKUPS_DIR / args.backup
    if not chosen.exists():
        print(f"[错误] 找不到备份: {args.backup}", file=sys.stderr)
        sys.exit(1)

    AGY_DIR.mkdir(parents=True, exist_ok=True)
    for sub in ("conversations", "annotations", "brain"):
        src = chosen / sub
        dst = AGY_DIR / sub
        if src.exists():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
    src_sum = chosen / "conversation_summaries.db"
    dst_sum = AGY_DIR / "conversation_summaries.db"
    if src_sum.exists():
        for ext in ("-wal", "-shm"):
            side = Path(str(dst_sum) + ext)
            if side.exists():
                side.unlink()
        shutil.copy2(src_sum, dst_sum)
    src_proj = chosen / "projects"
    if src_proj.exists():
        PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
        for fp in src_proj.glob("*.json"):
            shutil.copy2(fp, PROJECTS_DIR / fp.name)
    proto_cache = AGY_DIR / "agyhub_summaries_proto.pb"
    if proto_cache.exists():
        proto_cache.unlink()
    print(f"[成功] 已恢复至备份 {chosen.name}。")


def cmd_test_local(args: argparse.Namespace) -> None:
    print("=== 运行 v4.0 离线端到端自检（不修改真实文件）===")
    local_cat = inspect_local_catalog()
    cids = list(local_cat["conversations"].keys())
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        # 1. Test LocalDirBackend + incremental workspace push/pull + backup on overwrite
        hub_dir = root / "local_hub"
        test_cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        test_cfg["backend"] = "local"
        test_cfg["local_sync_dir"] = str(hub_dir)
        backend = get_backend(test_cfg)
        ok, _ = backend.check_connection(init_dirs=True)
        assert ok

        ws_src = root / "ws_src"
        (ws_src / "src").mkdir(parents=True)
        (ws_src / "src" / "main.py").write_text("print('v1')\n", encoding="utf-8")
        (ws_src / "README.md").write_text("# Demo\n", encoding="utf-8")
        (ws_src / "node_modules").mkdir()
        (ws_src / "node_modules" / "ignored.js").write_text("x", encoding="utf-8")

        r_push1 = sync_push_workspace(backend, test_cfg, "proj-demo", "demo", ws_src)
        assert r_push1["uploaded_files"] == 2
        r_push2 = sync_push_workspace(backend, test_cfg, "proj-demo", "demo", ws_src)
        assert r_push2["uploaded_files"] == 0, "Expected 0 delta on unchanged workspace"

        ws_dst = root / "ws_dst"
        ws_dst.mkdir()
        (ws_dst / "local_only.txt").write_text("keep me\n", encoding="utf-8")
        (ws_dst / "README.md").write_text("# Old Local\n", encoding="utf-8")
        r_pull = sync_pull_workspace(backend, test_cfg, "proj-demo", "demo", ws_dst)
        assert r_pull["downloaded_files"] == 2
        assert r_pull["backed_up_files"] == 1
        assert (ws_dst / "local_only.txt").exists(), "Local-only file must be preserved!"
        assert (ws_dst / "README.md").read_text(encoding="utf-8") == "# Demo\n"
        assert not (ws_dst / "node_modules").exists(), "Excluded dir must not be synced!"
        print("[1/3] LocalDirBackend + 工作区增量差分、过滤与覆盖前备份校验通过")

        if not cids:
            print("[跳过] 本机暂无会话，跳过会话数据库往返测试。")
            return

        # 2. Session archive + empty Windows DB bootstrap + Mac -> Win -> Mac roundtrip
        sum_db = AGY_DIR / "conversation_summaries.db"
        clean_sum = root / "clean_sum.db"
        sqlite_clean_copy(sum_db, clean_sum)
        bundle = root / "bundle"
        save_json(bundle / "schema.json", export_summaries_schema(sum_db))
        (bundle / "projects").mkdir(parents=True, exist_ok=True)
        for pid in local_cat["projects"]:
            fp = PROJECTS_DIR / f"{pid}.json"
            if fp.exists():
                shutil.copy2(fp, bundle / "projects" / fp.name)

        test_cids = cids[: min(2, len(cids))]
        for cid in test_cids:
            info = local_cat["conversations"][cid]
            pack_session_archive(
                cid, AGY_DIR, clean_sum, bundle / "archives" / f"{cid}.tar.gz",
                meta_extra={"id": cid, "title": info["title"], "project_id": info["project_id"], "steps": info["steps"], "last_modified_time": info["last_modified_time"]},
            )
        win_agy, win_proj = root / "win_agy", root / "win_proj"
        win_lp = {pid: {"name": p["name"], "local_path": f"D:\\Work\\{p['name']}"} for pid, p in local_cat["projects"].items()}
        for cid in test_cids:
            r = apply_v2_bundle_to_local(bundle, win_agy, win_proj, {}, target_os="windows", only_cids=[cid], local_projects=win_lp)
            assert r["applied"] == [cid]
        print("[2/3] 空白 Windows 建库 + 按会话单包导入 + 路径重写通过")

        win_bundle = root / "win_bundle"
        win_clean_sum = root / "win_clean_sum.db"
        sqlite_clean_copy(win_agy / "conversation_summaries.db", win_clean_sum)
        save_json(win_bundle / "schema.json", export_summaries_schema(win_agy / "conversation_summaries.db"))
        shutil.copytree(win_proj, win_bundle / "projects", dirs_exist_ok=True)
        for cid in test_cids:
            info = local_cat["conversations"][cid]
            pack_session_archive(
                cid, win_agy, win_clean_sum, win_bundle / "archives" / f"{cid}.tar.gz",
                meta_extra={"id": cid, "title": info["title"], "project_id": info["project_id"], "steps": info["steps"], "last_modified_time": info["last_modified_time"]},
            )
        mac_agy, mac_proj = root / "mac_agy", root / "mac_proj"
        mac_lp = load_effective_local_projects(PROJECTS_DIR, "mac")
        apply_v2_bundle_to_local(win_bundle, mac_agy, mac_proj, {}, target_os="mac", only_cids=test_cids, local_projects=mac_lp)

        c1 = sqlite3.connect(str(clean_sum))
        c2 = sqlite3.connect(str(mac_agy / "conversation_summaries.db"))
        try:
            for cid in test_cids:
                o = c1.execute("SELECT workspace_uris, raw_summary FROM conversation_summaries WHERE conversation_id = ?", (cid,)).fetchone()
                rt = c2.execute("SELECT workspace_uris, raw_summary FROM conversation_summaries WHERE conversation_id = ?", (cid,)).fetchone()
                assert o == rt, f"Roundtrip mismatch for {cid}"
        finally:
            c1.close()
            c2.close()
        print("[3/3] 跨设备往返字节级一致性与索引校验 100% 通过！")


def cmd_ui(args: argparse.Namespace) -> None:
    here = Path(__file__).resolve().parent
    for p in (str(here), str(SYNC_HOME)):
        if p not in sys.path:
            sys.path.insert(0, p)
    try:
        import agy_sync_ui  # type: ignore
    except ImportError as e:
        print(f"[错误] 找不到前端模块 agy_sync_ui.py: {e}", file=sys.stderr)
        sys.exit(1)
    agy_sync_ui.serve(port=args.port, open_browser=not args.no_browser)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agy-sync",
        description="Antigravity Sync v4.0 — Cross-platform conversation & optional workspace sync (SSH / Local Dir)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp_ui = sub.add_parser("ui", help="启动精简可视化操作面板")
    sp_ui.add_argument("--port", type=int, default=18765, help="监听端口（默认 18765）")
    sp_ui.add_argument("--no-browser", action="store_true", help="启动服务但不自动打开浏览器")
    sp_ui.set_defaults(func=cmd_ui)

    sp_status = sub.add_parser("status", help="查看本地与同步中心状态")
    sp_status.set_defaults(func=cmd_status)

    sp_push = sub.add_parser("push", help="推送空闲会话或指定项目/会话（可选同时增量同步工作区文件）")
    sp_push.add_argument("--id", action="append", help="指定会话 ID（可多次传入，支持前缀）")
    sp_push.add_argument("--project", action="append", help="指定项目名或项目 ID")
    sp_push.add_argument("--include-workspace", action="store_true", help="同时增量同步所选项目的工作区文件")
    sp_push.add_argument("--allow-active", action="store_true", help="允许对活跃会话做只读热快照")
    sp_push.add_argument("--force", action="store_true", help="强制重传或覆盖远端较新版本")
    sp_push.add_argument("--dry-run", action="store_true", help="仅做本地校验，不上传")
    sp_push.set_defaults(func=cmd_push)

    sp_pull = sub.add_parser("pull", help="拉取指定项目/会话（可选同时增量拉取工作区文件）")
    sp_pull.add_argument("--id", action="append", help="指定会话 ID（可多次传入）")
    sp_pull.add_argument("--project", action="append", help="指定项目名或项目 ID")
    sp_pull.add_argument("--project-dir", action="append", help="为本机绑定项目目录，格式: <项目ID或名称>=<本机路径>")
    sp_pull.add_argument("--include-workspace", action="store_true", help="同时增量拉取所选项目的工作区文件")
    sp_pull.add_argument("--stage", action="store_true", help="下载会话到暂存区（不写活库）")
    sp_pull.add_argument("--force", action="store_true", help="允许覆盖更新的本机会话")
    sp_pull.set_defaults(func=cmd_pull)

    sp_apply = sub.add_parser("apply-staged", help="关闭 Antigravity 后，一键应用暂存区会话")
    sp_apply.add_argument("--force", action="store_true", help="允许覆盖更新的本机会话")
    sp_apply.set_defaults(func=cmd_apply_staged)

    sp_clear = sub.add_parser("clear-staged", help="清空暂存区")
    sp_clear.set_defaults(func=cmd_clear_staged)

    sp_remap = sub.add_parser("remap", help="按本机项目目录重新映射所有路径 URI")
    sp_remap.add_argument("--target-os", choices=["mac", "windows", "linux"], help="手动指定目标系统格式")
    sp_remap.set_defaults(func=cmd_remap)

    sp_restore = sub.add_parser("restore", help="查看或恢复自动本地备份")
    sp_restore.add_argument("backup", nargs="?", help="备份文件夹名或 latest")
    sp_restore.set_defaults(func=cmd_restore)

    sp_test = sub.add_parser("test-local", help="离线端到端自检（不修改真实数据）")
    sp_test.set_defaults(func=cmd_test_local)

    return p


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
