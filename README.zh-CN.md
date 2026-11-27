# Antigravity Sync (`agy-sync`)

[English](README.md) | 简体中文

**零外部依赖、跨平台（`macOS` ↔ `Windows` ↔ `Linux`）的 Google Antigravity 2.0 跨设备会话与工作区增量同步工具。**

支持在多台 Mac、Windows 与 Linux 设备之间按项目/按会话精准同步 Antigravity 对话记录、产物（Artifacts）、摘要索引，并可选增量同步工作区代码/文档文件。支持 **自有 SSH 服务器** 与 **本地/挂载共享目录**（NAS、iCloud、OneDrive、Google Drive 桌面版、Syncthing、移动硬盘）双后端自由切换。

---

## 核心特性

- **零第三方 Python 依赖**：仅使用 Python 3 标准库（`sqlite3`、`tarfile`、`http.server`、`subprocess`、`hashlib` 等）；使用 SSH 后端时仅依赖系统自带的 OpenSSH（`ssh`）。
- **可插拔双存储后端**：
  - **SSH 服务器（`backend: "ssh"`）**：每个会话打包为单个 `.tar.gz` 直接通过原生 SSH 流式传输并原子替换（`cat > .tmp && mv`），局域网/内网同步多个会话仅需数秒。
  - **本地 / 挂载目录（`backend: "local"`）**：支持任意本地文件夹或挂载共享盘（SMB/NFS NAS、iCloud Drive、OneDrive、Google Drive Desktop、Syncthing、U盘/移动硬盘）。
- **按项目 / 按会话精准同步**：支持只推送或只拉取单个对话、多选对话或整个项目，互不干扰。
- **可选工作区文件增量同步（`--include-workspace`）**：
  - 基于文件内容哈希（`SHA-256` + `mtime+size` 本地缓存）做增量比对，只上传/下载新增或改动的文件，单条压缩流传输。
  - 默认智能排除 `.git`、`node_modules`、`.venv`、`__pycache__`、压缩包、大型模型权重（`*.pt`/`*.safetensors` 等）及单文件超过 50 MB 的大文件，并支持项目根目录自定义 `.agysyncignore`。
  - **保守安全策略**：拉取覆盖本机已有文件前，自动将原文件备份到 `~/.antigravity-sync/backups/ws_<id>_<时间戳>/`；**绝不自动删除**本机独有文件。
- **无损跨系统路径重写（支持 Mac ↔ Win A ↔ Win B 任意目录布局）**：
  - 每台设备独立维护自己的项目目录登记表 `~/.antigravity-sync/local_projects.json`（在 Web 面板中点击按钮即可调用 macOS 访达 / Windows 资源管理器原生选文件夹）。
  - 自动重写 `file:///` 工作区 URI，包括对 `conversation_summaries.db` 中嵌套的 Protocol Buffers 二进制字段（`raw_summary`、`trajectory_metadata_blob`）进行**递归 wire-format 长度重算**，绝不破坏数据结构。
- **默认保守护栏**：
  - **空闲会话热推送**：利用 SQLite 在线备份 API（`sqlite3.Connection.backup`）无损快照，无需关闭 Antigravity；正在打开的活跃会话默认自动跳过并提示（除非显式 `--force`）。
  - **拉取自动暂存**：若拉取时 Antigravity 正在运行，数据会自动安全暂存到 `~/.antigravity-sync/staged/`，关闭 Antigravity 后一键应用。
  - **自动滚动备份**：每次写入本机前自动创建可一键回滚的备份（`agy-sync restore`）。
- **一键可视化 Web 面板与桌面快捷方式**：
  - 仅监听 `127.0.0.1` 的本地 Web 面板（内置随机 CSRF Token + `Host` 校验），支持逐会话/工作区实时进度条、暂停与断点续传、后端切换、原生文件夹选择器。
  - 提供无黑框原生快捷方式：macOS 生成 `/Applications/Antigravity Sync.app` + 桌面快捷方式；Windows 生成桌面与开始菜单快捷方式（`wscript.exe` 静默启动、单实例复用）。

---

## 同步目录结构

```text
~/.gemini/antigravity/                同步中心（SSH 服务器 或 本地/挂载目录）
├── conversations/<cid>.db    ───┐    ├── catalog.json
├── brain/<cid>/                 ├──► ├── sessions/<cid>.tar.gz  （每会话 1 个原子归档）
├── annotations/<cid>.pbtxt      │    ├── meta/projects/*.json
└── conversation_summaries.db ───┘    ├── workspaces/<project_id>/
                                      │   ├── manifest.json      （SHA-256 文件索引）
你的工作区文件夹（可选勾选）           │   └── files/<relpath>    （增量同步内容）
└── <项目代码与文档> ────────────────►└── tools/                 （可选同步客户端脚本）
```

---

## 快速上手

### 环境要求

- **Python 3.9+**（无需 `pip install` 任何第三方包）
- **OpenSSH 客户端（`ssh`）**：macOS、Linux 和 Windows 10/11 均已内置（仅在使用 `ssh` 后端时需要）

### 1. macOS 一键安装

```bash
git clone https://github.com/<你的用户名>/antigravity-sync.git
cd antigravity-sync
chmod +x scripts/install-mac.sh
./scripts/install-mac.sh
```

安装脚本会自动完成：
- 将运行文件安装到 `~/.antigravity-sync/`（绝不覆盖已有的 `config.json` 和 `local_projects.json`）
- 安装命令行工具 `agy-sync`（优先 `/opt/homebrew/bin`，其次 `/usr/local/bin` 或 `~/.local/bin`）
- 创建无终端弹窗的 `/Applications/Antigravity Sync.app` 及桌面快捷方式

### 2. Windows 一键安装（PowerShell）

```powershell
git clone https://github.com/<你的用户名>/antigravity-sync.git
cd antigravity-sync
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
```

安装脚本会自动完成：
- 将运行文件复制到 `%USERPROFILE%\.antigravity-sync\`（绝不覆盖已有配置）
- 检查 Python 3 与 OpenSSH，并将安装目录加入用户 `PATH`
- 创建带图标的桌面与开始菜单快捷方式 **Antigravity Sync**

### 3. 配置存储后端

双击桌面 **Antigravity Sync** 图标（或终端运行 `agy-sync ui`）打开面板，点击右上角 **设置**：

1. **SSH 服务器模式**：填写 `user@host`、端口、私钥路径（可选）和远端同步目录（如 `~/antigravity-sync-hub`）。强烈建议先配置 SSH 公钥免密登录（`ssh-copy-id`）。
2. **本地 / 挂载目录模式**：点击 **选择文件夹** 指向任意共享目录（NAS 挂载盘、iCloud Drive、OneDrive、Google Drive 桌面版、Syncthing 目录或移动硬盘）。

也可以直接复制 `config.example.json` 到 `~/.antigravity-sync/config.json` 手动编辑。

---

## 命令行（CLI）速查

```bash
# 打开可视化 Web 面板（http://127.0.0.1:18765）
agy-sync ui

# 查看本机与远端同步状态
agy-sync status

# 推送全部空闲会话（仅同步对话记录）
agy-sync push

# 仅推送指定会话或项目
agy-sync push --id <会话UUID>
agy-sync push --project <项目名或ID>

# 推送会话的同时，增量同步工作区文件
agy-sync push --project <项目名> --include-workspace

# 拉取指定项目的会话（可选同时增量拉取工作区文件）
agy-sync pull --project <项目名>
agy-sync pull --project <项目名> --include-workspace

# 关闭 Antigravity 后应用已暂存的拉取内容
agy-sync apply-staged

# 修改本机项目路径后重新映射所有会话 URI
agy-sync remap

# 查看与恢复自动备份
agy-sync restore --list
agy-sync restore --backup <备份目录名>

# 运行内置本地端到端自检
agy-sync test-local
```

---

## 工作区文件过滤规则（`.agysyncignore`）

勾选同步工作区文件或传入 `--include-workspace` 时：

- 默认忽略 `.git`、`node_modules`、`.venv`、`__pycache__`、构建产物（`dist`、`build`、`.next`）、压缩包（`*.zip`、`*.tar.gz`）和大型二进制/权重文件（`*.pt`、`*.pth`、`*.safetensors`、`*.onnx`、`*.parquet` 等）。
- 超过 `workspace_sync.max_file_mb`（默认 `50` MB）的单文件会自动跳过。
- 指向工作区外部的符号链接（symlink）会被安全跳过，防止路径逃逸。
- 你可以在任意项目根目录新建 `.agysyncignore` 文件（每行一个 glob 规则，`#` 开头为注释）来追加项目专属忽略项。

---

## 安全与隐私说明

- **切勿提交 `config.json` 或 `local_projects.json`**：个人配置保存在 `~/.antigravity-sync/` 且已加入 `.gitignore`。
- Web 面板严格绑定 `127.0.0.1`，对所有请求校验 `Host` 头防 DNS 重绑定，并对所有 `POST` 接口强制校验随机 CSRF Token（`X-Sync-Token`）。
- 归档解压严格拦截绝对路径、`..` 路径穿越与软/硬链接。
- 开启 `sync_tools: true` 时，请确保你的 SSH 同步目录为个人私有目录（如 `chmod 700`）。

---

## 开发与测试

```bash
# 运行完整单元测试与端到端集成测试（仅在临时目录运行，绝不触碰 ~/.gemini）
python3 tests/test_sync.py

# 重新生成 macOS .icns 与 Windows .ico 图标（需安装 Pillow）
python3 scripts/generate_icons.py
```

---

## 开源协议

基于 [MIT License](LICENSE) 开源。
