#!/usr/bin/env bash
# run.sh — 用项目的虚拟环境启动 TiRTC 设备模拟器
#
# 安装环境：bash scripts/setup_mac.sh
# 启动示例：bash scripts/run.sh --file-media

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_DIR="$PROJECT_DIR/venv"

if [ ! -x "$VENV_DIR/bin/python" ]; then
    echo "虚拟环境未安装，请先运行:"
    echo "  bash scripts/setup_mac.sh"
    exit 1
fi

cd "$PROJECT_DIR/device-sim-py"
exec "$VENV_DIR/bin/python" device_sim_main.py "$@"
