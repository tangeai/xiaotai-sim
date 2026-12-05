#!/usr/bin/env bash
# setup_mac.sh — macOS 源码运行环境安装
#
# 用法:
#   bash scripts/setup_mac.sh
#   bash scripts/run.sh

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
CYAN='\033[0;36m'
RESET='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

echo -e "${CYAN}══════════════════════════════════════════${RESET}"
echo -e "${CYAN}  TiRTC 设备模拟器 — macOS 环境安装${RESET}"
echo -e "${CYAN}══════════════════════════════════════════${RESET}"
echo ""

# ── 1. 检查 Python 3.10–3.14 ───────────────────────────────────────────────
PYTHON=""
for _py in python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$_py" &>/dev/null; then
        _ver=$("$_py" --version 2>&1 | awk '{print $2}')
        _major=$(echo "$_ver" | cut -d. -f1)
        _minor=$(echo "$_ver" | cut -d. -f2)
        if [ "$_major" -eq 3 ] && [ "$_minor" -ge 10 ] && [ "$_minor" -le 14 ]; then
            PYTHON="$_py"
            break
        fi
    fi
done

if [ -z "$PYTHON" ]; then
    echo -e "${RED}✗ 未找到受支持的 Python 3.10–3.14${RESET}"
    echo ""
    echo "请安装 Python 3.14:"
    echo "  brew install python@3.14"
    echo ""
    echo "或从官网下载: https://www.python.org/downloads/"
    exit 1
fi
echo -e "${GREEN}✓ Python: $($PYTHON --version)${RESET}"

# ── 2. 创建虚拟环境 ─────────────────────────────────────────────────────────
VENV_DIR="$PROJECT_DIR/venv"
if [ ! -d "$VENV_DIR" ]; then
    echo -e "${CYAN}创建虚拟环境...${RESET}"
    $PYTHON -m venv "$VENV_DIR"
    echo -e "${GREEN}✓ 虚拟环境: $VENV_DIR${RESET}"
else
    echo -e "${GREEN}✓ 虚拟环境已存在: $VENV_DIR${RESET}"
fi

# ── 3. 安装依赖 ────────────────────────────────────────────────────────────
echo ""
echo -e "${CYAN}安装 Python 依赖...${RESET}"
"$VENV_DIR/bin/python" -m pip install -r "$PROJECT_DIR/device-sim-py/requirements.txt"

# ── 4. 检查默认外设模式所需的原生依赖 ──────────────────────────────────
echo ""
if ! command -v ffmpeg >/dev/null || ! "$VENV_DIR/bin/python" -c \
    'import sys; sys.path.insert(0, sys.argv[1]); from ai_audio_codec import AudioCodec; AudioCodec("opus_16khz", encode=False).close()' \
    "$PROJECT_DIR/device-sim-py" >/dev/null 2>&1; then
    echo "默认外设模式需要 FFmpeg 和 Opus。请执行 brew install ffmpeg opus。"
    echo "也可在启动时添加 --file-media 使用仓库随附的素材。"
fi
echo "打包和可选媒体依赖见 device-sim-py/README.md。"

# ── 5. 完成 ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}══════════════════════════════════════════${RESET}"
echo -e "${GREEN}  安装完成！${RESET}"
echo -e "${GREEN}══════════════════════════════════════════${RESET}"
echo ""
echo "从仓库根目录运行，可在命令后添加 --file-media 使用测试素材。"
echo "  bash scripts/run.sh"
echo ""
