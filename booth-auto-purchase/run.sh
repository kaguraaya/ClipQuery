#!/bin/bash
# 用法：./run.sh <脚本名，不带 .py> [参数...]
HERE="$(cd "$(dirname "$0")" && pwd)"; VENV="$HOME/.local/share/booth-bot/venv"
[ -x "$VENV/bin/python" ] || "$HERE/setup_mac.sh" || exit 1
S="$1"; shift; [[ "$S" == *.py ]] || S="$S.py"
exec "$VENV/bin/python" "$HERE/$S" "$@"
