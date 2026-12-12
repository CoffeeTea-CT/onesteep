#!/bin/bash
set -euo pipefail
RUNNER_SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="$RUNNER_SOURCE${PYTHONPATH:+:$PYTHONPATH}"

configured="${STEEP_RUNNER_PYTHON:-${COFFEETEA_RUNNER_PYTHON:-}}"
if [[ -z "$configured" ]]; then
    for app in OneSteep Steep; do
        resources="$HOME/Applications/$app.app/Contents/Resources"
        for entry in "$app 后台服务" runner; do
            if [[ -x "$resources/$entry" ]]; then
                exec "$resources/$entry" "$@"
            fi
        done
    done
fi

python="${configured:-python3}"
if [[ "$python" == '~/'* ]]; then
    python="$HOME/${python:2}"
fi
if "$python" -B -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1; then
    exec "$python" -B -m runner.cli "$@"
fi
if command -v uv >/dev/null 2>&1; then
    exec uv run --python 3.12 --with-requirements "$RUNNER_SOURCE/requirements.txt" python -B -m runner.cli "$@"
fi
printf '%s\n' 'OneSteep 需要 Python 3.12+。请安装 uv，或将 STEEP_RUNNER_PYTHON 指向 Python 3.12+。' >&2
exit 1
