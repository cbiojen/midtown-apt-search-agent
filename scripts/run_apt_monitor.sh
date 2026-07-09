#!/bin/bash
set -euo pipefail

# Prevent being sourced; require running in a child shell.
if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
  echo "Do not source this script; run it as: bash ${BASH_SOURCE[0]}" >&2
  return 0 2>/dev/null || exit 0
fi

REPO_DIR="/Users/jenniferxu/Projects/apt_agent"
VENV_PYTHON="$REPO_DIR/venv/bin/python"
ENV_FILE="$HOME/.config/apt_agent/email.env"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  source "$ENV_FILE"
  set +a
fi

cd "$REPO_DIR"
exec "$VENV_PYTHON" scrapers/apartment_monitor.py