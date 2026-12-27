#!/usr/bin/env bash
# Claude Code hook: report ruff findings in the Python file just edited.
# Exit code 2 shows stderr to the agent; the edit stays as it is.

ruff="$CONDA_PREFIX/bin/ruff"
file=$(jq -r .tool_input.file_path)

[[ -x $ruff && $file == "$CLAUDE_PROJECT_DIR"/*.py && $file != */datadir/* ]] || exit 0
# F401: an import is often added one edit before its use. "external" stops
# RUF100 from calling existing "noqa: F401" comments unused.
"$ruff" check --quiet --ignore F401 --config 'lint.external=["F401"]' \
    --output-format concise "$file" >&2 || exit 2
