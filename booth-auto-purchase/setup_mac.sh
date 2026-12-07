#!/bin/bash
# 一次性环境安装（macOS / Linux）。虚拟环境和共用配置放在 ~/.local/share/booth-bot，换新压缩包不用重装。
set -e
HOME_DIR="$HOME/.local/share/booth-bot"; VENV="$HOME_DIR/venv"; HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HOME_DIR"
PY=$(command -v python3 || true)
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null || { echo "需要 Python 3.10+（brew install python）"; exit 1; }
[ -x "$VENV/bin/python" ] || "$PY" -m venv "$VENV"
"$VENV/bin/python" -m pip install -q --disable-pip-version-check -r "$HERE/requirements.txt" --timeout 20 \
  || "$VENV/bin/python" -m pip install -q --disable-pip-version-check -r "$HERE/requirements.txt" --timeout 20 -i https://pypi.tuna.tsinghua.edu.cn/simple
if [ ! -f "$HOME_DIR/config.yaml" ]; then
  if [ -f "$HERE/config.yaml" ]; then cp "$HERE/config.yaml" "$HOME_DIR/config.yaml"; else cp "$HERE/config.example.yaml" "$HOME_DIR/config.yaml"; fi
  echo "共用配置：$HOME_DIR/config.yaml（请修改）"
fi
echo "安装完成。运行：./run.sh bot --drill 20"
