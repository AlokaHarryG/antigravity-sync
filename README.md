# Antigravity Sync (`agy-sync`)

English | [简体中文](README.zh-CN.md)

**Zero-dependency, cross-platform (`macOS` ↔ `Windows` ↔ `Linux`) selective conversation & workspace file sync for Google Antigravity 2.0.**

Sync your Antigravity conversations, artifacts, summaries, and (optionally) workspace files across multiple Macs, Windows PCs, and Linux machines — using either your own **SSH server** or any **Local / Mounted shared directory** (NAS, iCloud Drive, OneDrive, Google Drive Desktop, Syncthing, or USB drive).

---

## Features

- **Zero external Python dependencies**: Uses only the Python 3 standard library (`sqlite3`, `tarfile`, `http.server`, `subprocess`, `hashlib`, etc.) plus system-native OpenSSH (`ssh`) when using the SSH backend.
- **Pluggable storage backends**:
  - **SSH Server (`backend: "ssh"`)**: Streams single `.tar.gz` archives per session directly over native OpenSSH with atomic remote writes (`cat > .tmp && mv`). Typically syncs multiple sessions in seconds on LAN/intranet.
  - **Local / Mounted Directory (`backend: "local"`)**: Syncs against any local or mounted folder (SMB/NFS NAS, iCloud, OneDrive, Google Drive Desktop, Syncthing, external SSD).
- **Selective per-project & per-session sync**: Push or pull a single conversation, selected conversations, or entire projects — no need to sync everything every time.
- **Optional incremental workspace file sync (`--include-workspace`)**:
  - Content-hashed (`SHA-256` with `mtime+size` cache) delta sync: only new or modified files are uploaded/downloaded in a single compressed stream.
  - Built-in sensible exclusions (`.git`, `node_modules`, `.venv`, `__pycache__`, archives, ML weights like `*.pt`/`*.safetensors`, and files > 50 MB by default) plus per-project `.agysyncignore` support.
  - **Conservative safety**: Local files overwritten by a pull are automatically backed up to `~/.antigravity-sync/backups/ws_<id>_<timestamp>/`, and local-only files are **never deleted**.
- **Lossless cross-OS workspace path rewriting**:
  - Every machine stores its own project folder choices in `~/.antigravity-sync/local_projects.json` (pick folders natively via macOS Finder / Windows Explorer dialogs in the Web UI).
  - Rewrites `file:///` workspace URIs across `macOS ↔ Windows A ↔ Windows B ↔ Linux`, including **recursive Protocol Buffers wire-format length-recomputing** inside `conversation_summaries.db` (`raw_summary`, `trajectory_metadata_blob`).
- **Safe by default**:
  - **Hot push for idle sessions**: Uses SQLite online backup API (`sqlite3.Connection.backup`) to snapshot idle conversations safely without closing Antigravity. Active sessions currently open in Antigravity are automatically skipped with a clear notice unless `--force` is specified.
  - **Auto-stage on live pull**: If Antigravity is running when you pull, downloaded data is staged cleanly and applied on demand once Antigravity closes.
  - **Rolling backups**: Every local write creates a restorable backup under `~/.antigravity-sync/backups/` (`agy-sync restore`).
- **One-click Web UI & native shortcuts**:
  - Local-only (`127.0.0.1`) Web UI with CSRF token + `Host` header validation, per-session progress bars, Pause/Resume checkpointing, backend settings switcher, and native folder pickers.
  - Native desktop launchers: `/Applications/Antigravity Sync.app` on macOS and silent `wscript.exe` Desktop/Start Menu shortcut on Windows (no lingering terminal window, single-instance reuse).

---

## Architecture

```text
~/.gemini/antigravity/                Sync Hub (SSH Server or Local/Mounted Dir)
├── conversations/<cid>.db    ───┐    ├── catalog.json
├── brain/<cid>/                 ├──► ├── sessions/<cid>.tar.gz  (1 atomic archive/session)
├── annotations/<cid>.pbtxt      │    ├── meta/projects/*.json
└── conversation_summaries.db ───┘    ├── workspaces/<project_id>/
                                      │   ├── manifest.json      (SHA-256 index)
Your Workspace Folder (opt-in)        │   └── files/<relpath>    (delta synced)
└── <project files> ─────────────────►└── tools/                 (optional bootstrap copies)
```

---

## Quick Start

### Prerequisites

- **Python 3.9+** (standard library only; no `pip install` required)
- **OpenSSH client (`ssh`)** — pre-installed on macOS, Linux, and Windows 10/11 (only required for `backend: "ssh"`)

### 1. Install on macOS

```bash
git clone https://github.com/<your-username>/antigravity-sync.git
cd antigravity-sync
chmod +x scripts/install-mac.sh
./scripts/install-mac.sh
```

This installs:
- Runtime files into `~/.antigravity-sync/` (existing `config.json` and `local_projects.json` are preserved)
- CLI command `agy-sync` (in `/opt/homebrew/bin`, `/usr/local/bin`, or `~/.local/bin`)
- Native silent launcher `/Applications/Antigravity Sync.app` + Desktop shortcut

### 2. Install on Windows (PowerShell)

```powershell
git clone https://github.com/<your-username>/antigravity-sync.git
cd antigravity-sync
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
```

This installs:
- Runtime files into `%USERPROFILE%\.antigravity-sync\` (existing `config.json` and `local_projects.json` are preserved)
- `agy-sync` added to your User `PATH`
- Silent Desktop & Start Menu shortcuts (`Antigravity Sync`)

### 3. Configure Storage Backend

Launch the Web UI by double-clicking **Antigravity Sync** (or running `agy-sync ui`), click **Settings**, and choose either:

1. **SSH Server (`ssh`)**: Enter `user@host`, port, optional SSH key path, and remote hub path (e.g. `~/antigravity-sync-hub`). Passwordless SSH key authentication (`ssh-copy-id`) is strongly recommended.
2. **Local / Mounted Directory (`local`)**: Click **Pick Folder** to choose any shared folder (NAS mount, iCloud Drive, OneDrive, Google Drive Desktop, Syncthing, USB drive).

Or copy `config.example.json` to `~/.antigravity-sync/config.json` and edit it directly.

---

## CLI Reference

```bash
# Launch local Web UI (http://127.0.0.1:18765)
agy-sync ui

# Check local & remote status
agy-sync status

# Push all idle conversations (conversations only)
agy-sync push

# Push specific conversation(s) or project(s)
agy-sync push --id <conversation-uuid>
agy-sync push --project <project-name-or-id>

# Push conversations AND incremental workspace files
agy-sync push --project <project-name> --include-workspace

# Pull conversations (and optionally workspace files)
agy-sync pull --project <project-name>
agy-sync pull --project <project-name> --include-workspace

# Apply staged pull after closing Antigravity
agy-sync apply-staged

# Rewrite local URIs after changing project folders in local_projects.json
agy-sync remap

# Restore from an automatic backup
agy-sync restore --list
agy-sync restore --backup <backup-dir-name>

# Run built-in local round-trip self-test
agy-sync test-local
```

---

## Workspace Sync Exclusion Rules (`.agysyncignore`)

When `--include-workspace` (or the Web UI checkbox) is enabled:

- Built-in defaults skip `.git`, `node_modules`, `.venv`, `__pycache__`, build outputs (`dist`, `build`, `.next`), archives (`*.zip`, `*.tar.gz`), and binary/ML artifacts (`*.pt`, `*.pth`, `*.safetensors`, `*.onnx`, `*.parquet`, etc.).
- Files larger than `workspace_sync.max_file_mb` (default `50` MB) are skipped automatically.
- Symlinks pointing outside the workspace root are never followed.
- You can place a `.agysyncignore` file in any project root (gitignore-style glob patterns, one per line, `#` for comments) to exclude additional project-specific files or folders.

---

## Security & Privacy Notes

- **Never commit `config.json` or `local_projects.json`** — they live in `~/.antigravity-sync/` outside the repo and are listed in `.gitignore`.
- The Web UI binds strictly to `127.0.0.1`, validates the `Host` header against DNS rebinding, and enforces a per-session random CSRF token (`X-Sync-Token`) on every `POST` request.
- Archive extraction rejects absolute paths, `..` traversal, and symlinks/hardlinks.
- When syncing `tools/` to your private SSH hub (`sync_tools: true`), only push to a private directory owned by you (`chmod 700`).

---

## Development & Testing

```bash
# Run unit & integration test suite (temp directories only, never touches ~/.gemini)
python3 tests/test_sync.py

# Regenerate macOS .icns and Windows .ico icons (requires Pillow)
python3 scripts/generate_icons.py
```

---

## License

[MIT](LICENSE)
