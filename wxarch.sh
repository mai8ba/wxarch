#!/usr/bin/env bash
# 在调用者项目目录运行，不切换数据根目录。
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
if [[ -z "${WXARCH_PYTHON:-}" ]]; then
  if [[ -x "$HERE/.venv/bin/python" ]]; then
    WXARCH_PYTHON="$HERE/.venv/bin/python"
  elif [[ -x "$HERE/.venv/Scripts/python.exe" ]]; then
    WXARCH_PYTHON="$HERE/.venv/Scripts/python.exe"
  fi
fi
case "$(uname -s)" in
  MINGW*|MSYS*)
    export PYTHONPATH="$(cygpath -m "$HERE")${PYTHONPATH:+;$PYTHONPATH}"
    PY="${WXARCH_PYTHON:-python}"
    ;;
  *)
    export PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}"
    PY="${WXARCH_PYTHON:-python3}"
    ;;
esac
export PYTHONSAFEPATH=1
export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-1}"
exec "$PY" -B -X utf8 -m wxarch "$@"
