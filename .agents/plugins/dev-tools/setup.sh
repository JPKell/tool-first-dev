#!/usr/bin/env sh
set -eu
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
echo "Setting up Tool-First Dev environment in $SCRIPT_DIR/.venv ..."
uv venv --python 3.12 "$SCRIPT_DIR/.venv"
PY="$SCRIPT_DIR/.venv/bin/python"
uv pip install --python "$PY" -r "$SCRIPT_DIR/pyproject.toml"
# Optional OpenEdge ABL grammar (built from source; needs git + a C compiler).
# Skip with TFD_SKIP_ABL=1. Failure is non-fatal: .p/.w/.cls/.i files are then indexed as "unknown".
if [ "${TFD_SKIP_ABL:-0}" != "1" ]; then
  if ! uv pip install --python "$PY" -r "$SCRIPT_DIR/pyproject.toml" --extra abl; then
    echo "WARNING: tree-sitter-abl could not be built (install git and a C compiler, then re-run)." >&2
    echo "         ABL files will not be parsed; everything else works." >&2
  fi
fi
chmod +x "$SCRIPT_DIR/run_mcp.sh" "$SCRIPT_DIR/run_hook.sh" "$SCRIPT_DIR/install_git_hook.sh"
echo "Done. Running initial knowledge-graph index..."
REPO_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/../../.." && pwd)"
PROJECT_ROOT="$REPO_ROOT" PYTHONPATH="$SCRIPT_DIR" "$SCRIPT_DIR/.venv/bin/python" -m src.indexer --full
