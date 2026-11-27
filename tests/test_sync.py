#!/usr/bin/env python3
"""Automated unit & integration tests for antigravity-sync (v4.0).

All tests run strictly inside temporary directories and never read or mutate
the user's real ~/.gemini or ~/.antigravity-sync directories.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import agy_sync  # noqa: E402
import agy_sync_ui  # noqa: E402


def _make_sample_protobuf(uri: str) -> bytes:
    """Build a nested Protocol Buffers wire-format payload containing `uri`."""
    inner_str = uri.encode("utf-8")
    # field 2 (length-delimited): tag = (2 << 3) | 2 = 0x12
    inner_msg = bytes([0x12]) + agy_sync._encode_varint(len(inner_str)) + inner_str
    # outer field 1 (length-delimited nested message): tag = (1 << 3) | 2 = 0x0A
    # outer field 3 (varint = 42): tag = (3 << 3) | 0 = 0x18
    return (
        bytes([0x0A])
        + agy_sync._encode_varint(len(inner_msg))
        + inner_msg
        + bytes([0x18, 42])
    )


class TestProtobufAndPathMapping(unittest.TestCase):
    def test_three_machine_uri_roundtrip(self) -> None:
        mac_path = "/Users/alice/Projects/demo-app"
        win_a = r"D:\Work\demo-app"
        win_b = r"E:\Code\demo-app"

        mac_uri = agy_sync.path_to_uri(mac_path, "mac")
        win_a_uri = agy_sync.path_to_uri(win_a, "windows", "colon")
        win_b_uri = agy_sync.path_to_uri(win_b, "windows", "encoded")

        self.assertEqual(mac_uri, "file:///Users/alice/Projects/demo-app")
        self.assertEqual(win_a_uri, "file:///D:/Work/demo-app")
        self.assertEqual(win_b_uri, "file:///e%3A/Code/demo-app")

        # Mac -> Win A
        pb_mac = _make_sample_protobuf(mac_uri + "/src/main.py")
        r1 = agy_sync._make_prefix_replacer([(mac_uri, win_a_uri)], lambda s: s)
        pb_win_a, changed1 = agy_sync.rewrite_protobuf_uris(pb_mac, r1)
        self.assertTrue(changed1)
        self.assertIn(b"file:///D:/Work/demo-app/src/main.py", pb_win_a)

        # Win A -> Win B (verify valid wire-format length recomputation)
        r2 = agy_sync._make_prefix_replacer([(win_a_uri, win_b_uri)], lambda s: s)
        pb_win_b, changed2 = agy_sync.rewrite_protobuf_uris(pb_win_a, r2)
        self.assertTrue(changed2)
        self.assertIn(b"file:///e%3A/Code/demo-app/src/main.py", pb_win_b)

        # Win B -> Mac (back to byte-for-byte identical original!)
        r3 = agy_sync._make_prefix_replacer([(win_b_uri, mac_uri)], lambda s: s)
        pb_back, changed3 = agy_sync.rewrite_protobuf_uris(pb_win_b, r3)
        self.assertTrue(changed3)
        self.assertEqual(pb_back, pb_mac)


class TestTarSafety(unittest.TestCase):
    def test_rejects_path_traversal_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            evil_tar = root / "evil.tar.gz"
            with tarfile.open(evil_tar, "w:gz") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                data = b"pwned"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            with self.assertRaises((ValueError, RuntimeError)):
                agy_sync.safe_extract_tar_gz(evil_tar, root / "out")

            sym_tar = root / "sym.tar.gz"
            with tarfile.open(sym_tar, "w:gz") as tf:
                info = tarfile.TarInfo(name="link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            with self.assertRaises((ValueError, RuntimeError)):
                agy_sync.safe_extract_tar_gz(sym_tar, root / "out2")


class TestLocalBackendAndWorkspaceSync(unittest.TestCase):
    def test_incremental_workspace_sync_safety_and_ignore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hub_dir = root / "hub"
            ws_a = root / "machine_a_project"
            ws_b = root / "machine_b_project"
            backups_dir = root / "backups"
            ws_a.mkdir()
            ws_b.mkdir()
            backups_dir.mkdir()

            # Create files on Machine A
            (ws_a / "src").mkdir()
            (ws_a / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
            (ws_a / "README.md").write_text("# Demo\n", encoding="utf-8")
            (ws_a / "node_modules").mkdir()
            (ws_a / "node_modules" / "pkg.js").write_text("ignored", encoding="utf-8")
            (ws_a / ".agysyncignore").write_text("secret.env\n*.tmp\n", encoding="utf-8")
            (ws_a / "secret.env").write_text("API_KEY=do_not_sync", encoding="utf-8")
            (ws_a / "scratch.tmp").write_text("temp", encoding="utf-8")
            # Oversized file (> 1 MB threshold configured below)
            (ws_a / "big.dat").write_bytes(b"0" * (2 * 1024 * 1024))

            # Symlink pointing outside workspace must be skipped
            outside = root / "outside.txt"
            outside.write_text("outside secret", encoding="utf-8")
            try:
                os.symlink(outside, ws_a / "escape_link.txt")
            except OSError:
                pass

            cfg = dict(agy_sync.DEFAULT_CONFIG)
            cfg["backend"] = "local"
            cfg["local_sync_dir"] = str(hub_dir)
            cfg["workspace_sync"] = {
                "max_file_mb": 1,
                "include_git": False,
                "exclude_patterns": list(agy_sync.DEFAULT_EXCLUDE_PATTERNS),
            }
            backend = agy_sync.get_backend(cfg)
            ok, msg = backend.check_connection(init_dirs=True)
            self.assertTrue(ok, msg)

            # 1) First push from Machine A
            res1 = agy_sync.sync_push_workspace(backend, cfg, "proj1", "Demo", ws_a)
            self.assertEqual(res1["uploaded_files"], 3)  # src/app.py, README.md, .agysyncignore
            self.assertGreaterEqual(res1["manifest"]["skipped_large"], 1)

            # 2) Second push with no changes should upload 0 files
            res2 = agy_sync.sync_push_workspace(backend, cfg, "proj1", "Demo", ws_a)
            self.assertEqual(res2["uploaded_files"], 0)
            self.assertEqual(res2["manifest"]["file_count"], 3)

            # 3) Prepare Machine B with a conflicting file AND a local-only file
            (ws_b / "src").mkdir()
            (ws_b / "src" / "app.py").write_text("print('local_old')\n", encoding="utf-8")
            (ws_b / "local_only.txt").write_text("keep me safe!\n", encoding="utf-8")

            orig_backups = agy_sync.BACKUPS_DIR
            try:
                agy_sync.BACKUPS_DIR = backups_dir
                pull_res = agy_sync.sync_pull_workspace(backend, cfg, "proj1", "Demo", ws_b)
            finally:
                agy_sync.BACKUPS_DIR = orig_backups

            self.assertEqual(pull_res["downloaded_files"], 3)
            self.assertEqual(pull_res["backed_up_files"], 1)
            # Updated content applied
            self.assertEqual((ws_b / "src" / "app.py").read_text(encoding="utf-8"), "print('v1')\n")
            # Local-only file preserved (never deleted!)
            self.assertEqual((ws_b / "local_only.txt").read_text(encoding="utf-8"), "keep me safe!\n")
            # Ignored / oversized / symlink files never synced
            self.assertFalse((ws_b / "node_modules").exists())
            self.assertFalse((ws_b / "secret.env").exists())
            self.assertFalse((ws_b / "scratch.tmp").exists())
            self.assertFalse((ws_b / "big.dat").exists())
            self.assertFalse((ws_b / "escape_link.txt").exists())
            # Overwritten local file backed up cleanly
            backup_dirs = list(backups_dir.glob("ws_proj1_*"))
            self.assertEqual(len(backup_dirs), 1)
            self.assertEqual(
                (backup_dirs[0] / "src" / "app.py").read_text(encoding="utf-8"),
                "print('local_old')\n",
            )

            # 4) Modify 1 file on Machine A and verify delta push/pull transfers only 1 file
            time.sleep(0.02)
            (ws_a / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
            res3 = agy_sync.sync_push_workspace(backend, cfg, "proj1", "Demo", ws_a)
            self.assertEqual(res3["uploaded_files"], 1)

            try:
                agy_sync.BACKUPS_DIR = backups_dir
                pull_res2 = agy_sync.sync_pull_workspace(backend, cfg, "proj1", "Demo", ws_b)
            finally:
                agy_sync.BACKUPS_DIR = orig_backups

            self.assertEqual(pull_res2["downloaded_files"], 1)
            self.assertEqual((ws_b / "src" / "app.py").read_text(encoding="utf-8"), "print('v2')\n")


class TestWebUISecurityAndAPI(unittest.TestCase):
    def test_endpoints_and_csrf_host_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig_sync_home = agy_sync.SYNC_HOME
            orig_cfg = agy_sync.CONFIG_PATH
            orig_lp = agy_sync.LOCAL_PROJECTS_PATH
            orig_pm = agy_sync.PATH_MAP_PATH
            orig_ls = agy_sync.LAST_SYNC_PATH
            orig_bk = agy_sync.BACKUPS_DIR
            orig_st = agy_sync.STAGED_DIR
            orig_sm = agy_sync.STAGED_MANIFEST_PATH
            orig_agy = agy_sync.AGY_DIR
            orig_proj = agy_sync.PROJECTS_DIR

            try:
                agy_sync.SYNC_HOME = root / ".antigravity-sync"
                agy_sync.CONFIG_PATH = agy_sync.SYNC_HOME / "config.json"
                agy_sync.LOCAL_PROJECTS_PATH = agy_sync.SYNC_HOME / "local_projects.json"
                agy_sync.PATH_MAP_PATH = agy_sync.SYNC_HOME / "path_map.json"
                agy_sync.LAST_SYNC_PATH = agy_sync.SYNC_HOME / "last_sync.json"
                agy_sync.BACKUPS_DIR = agy_sync.SYNC_HOME / "backups"
                agy_sync.STAGED_DIR = agy_sync.SYNC_HOME / "staged"
                agy_sync.STAGED_MANIFEST_PATH = agy_sync.STAGED_DIR / "staged_manifest.json"
                agy_sync.AGY_DIR = root / "gemini" / "antigravity"
                agy_sync.PROJECTS_DIR = root / "gemini" / "config" / "projects"
                agy_sync.SYNC_HOME.mkdir(parents=True, exist_ok=True)

                server = agy_sync_ui._bind_server(0)
                port = server.server_address[1]
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                base = f"http://127.0.0.1:{port}"
                try:
                    # 1) /api/ping
                    with urllib.request.urlopen(f"{base}/api/ping", timeout=3) as r:
                        data = json.loads(r.read().decode("utf-8"))
                        self.assertEqual(data.get("app"), "antigravity-sync")

                    # 2) /api/overview
                    with urllib.request.urlopen(f"{base}/api/overview?include_remote=0", timeout=3) as r:
                        ov = json.loads(r.read().decode("utf-8"))
                        self.assertIn("backend", ov)
                        self.assertIn("groups", ov)
                        self.assertEqual(ov["groups"], [])

                    # 3) POST without CSRF token must return 403
                    req_no_csrf = urllib.request.Request(
                        f"{base}/api/backend-config",
                        data=json.dumps({"backend": "local", "local_sync_dir": str(root / "hub")}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_no_csrf, timeout=3)
                    self.assertEqual(ctx.exception.code, 403)

                    # 4) Invalid Host header must return 403
                    req_bad_host = urllib.request.Request(
                        f"{base}/api/ping",
                        headers={"Host": "evil.example.com"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx2:
                        urllib.request.urlopen(req_bad_host, timeout=3)
                    self.assertEqual(ctx2.exception.code, 403)

                    # 5) POST /api/backend-config with valid CSRF token switches to local backend
                    hub_dir = root / "local_hub"
                    req_ok = urllib.request.Request(
                        f"{base}/api/backend-config",
                        data=json.dumps(
                            {
                                "backend": "local",
                                "local_sync_dir": str(hub_dir),
                                "workspace_max_mb": 25,
                            }
                        ).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "X-Sync-Token": agy_sync_ui.SESSION_TOKEN,
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ok, timeout=3) as r:
                        res = json.loads(r.read().decode("utf-8"))
                        self.assertTrue(res.get("ok"), res)
                    saved_cfg = agy_sync.load_config()
                    self.assertEqual(saved_cfg["backend"], "local")
                    self.assertEqual(saved_cfg["local_sync_dir"], str(hub_dir))
                    self.assertEqual(saved_cfg["workspace_sync"]["max_file_mb"], 25)
                finally:
                    server.shutdown()
                    server.server_close()
                    t.join(timeout=3)
            finally:
                agy_sync.SYNC_HOME = orig_sync_home
                agy_sync.CONFIG_PATH = orig_cfg
                agy_sync.LOCAL_PROJECTS_PATH = orig_lp
                agy_sync.PATH_MAP_PATH = orig_pm
                agy_sync.LAST_SYNC_PATH = orig_ls
                agy_sync.BACKUPS_DIR = orig_bk
                agy_sync.STAGED_DIR = orig_st
                agy_sync.STAGED_MANIFEST_PATH = orig_sm
                agy_sync.AGY_DIR = orig_agy
                agy_sync.PROJECTS_DIR = orig_proj


if __name__ == "__main__":
    unittest.main(verbosity=2)
