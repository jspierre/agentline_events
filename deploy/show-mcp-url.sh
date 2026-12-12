#!/usr/bin/env bash
# Print the MCP server URL to add in ChatGPT (connector authentication: OAuth).
set -euo pipefail
INSTANCE=dante-gateway
while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;;
    *) echo "usage: $0 [--instance NAME]" >&2; exit 2 ;;
  esac
done
ENV="/etc/$INSTANCE/bridge.env"
BASE="$(grep -E '^BRIDGE_PUBLIC_BASE_URL=' "$ENV" | cut -d= -f2-)"
echo "${BASE%/}/mcp    (in ChatGPT choose OAuth; sign in with your admin account when asked)"
