#!/usr/bin/env bash
# 本地联调：跳过 git 版 data-checker，直接装兄弟目录本地 editable 版。
# 默认 uv sync --extra data-checker 走 git URL；本地改 data-checker 时跑本脚本。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$SCRIPT_DIR/../data-checker"

[ -f "$PLUGIN_DIR/pyproject.toml" ] || {
  echo "未找到本地 data-checker：$PLUGIN_DIR" >&2
  echo "请把 data-checker 与 uniinfo-editor 放在同一父目录" >&2; exit 1; }

cd "$SCRIPT_DIR"

echo "==> uv sync --extra data-checker --no-install-package data-checker"
uv sync --extra data-checker --no-install-package data-checker

echo "==> 安装本地 editable data-checker"
uv pip install -e "$PLUGIN_DIR"

cat <<'TIP'

就绪：.venv/bin/uniinfo_editor  会加载本地 data-checker
注意：之后若跑 uv sync 会恢复 git 版，需重跑本脚本。
TIP
