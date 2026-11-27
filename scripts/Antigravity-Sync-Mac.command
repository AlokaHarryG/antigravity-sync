#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/anaconda3/bin:$PATH"
echo "Starting Antigravity Sync Web UI..."
exec python3 "$HOME/.antigravity-sync/agy_sync.py" ui
