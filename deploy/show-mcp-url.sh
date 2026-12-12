#!/usr/bin/env bash
# Print the MCP server URL to add in ChatGPT (connector authentication: OAuth).
# --legacy prints the old pre-OAuth capability URL instead; it contains a
# secret token, so treat it like a password. It works only while the panel
# setting "Allow the old secret-URL connection" is on.
set -euo pipefail
INSTANCE=dante-gateway
LEGACY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;;
    --legacy) LEGACY=1; shift ;;
    *) echo "usage: $0 [--instance NAME] [--legacy]" >&2; exit 2 ;;
  esac
done
ENV="/etc/$INSTANCE/bridge.env"
BASE="$(grep -E '^BRIDGE_PUBLIC_BASE_URL=' "$ENV" | cut -d= -f2-)"
if [[ $LEGACY == 1 ]]; then
  TOKEN="$(grep -E '^BRIDGE_MCP_PATH_TOKEN=' "$ENV" | cut -d= -f2-)"
  echo "${BASE%/}/mcp/$TOKEN"
else
  echo "${BASE%/}/mcp    (in ChatGPT choose OAuth; sign in with your admin account when asked)"
fi
