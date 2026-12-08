#!/usr/bin/env bash
# 无 Docker 环境下的本地启动辅助:
# 优先使用系统 Flask; 不存在时可通过 VENDOR_PATH 指定 vendored 依赖目录。
set -euo pipefail
cd "$(dirname "$0")"
export PORT="${PORT:-8080}"
exec python3 app/app.py
