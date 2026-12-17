#!/usr/bin/env bash
# macOS / Linux 下等价于 wxarch.cmd：在项目根目录运行 python3 -m wxarch
set -e
cd "$(dirname "$0")"
PY="${WXARCH_PYTHON:-python3}"
exec "$PY" -m wxarch "$@"
