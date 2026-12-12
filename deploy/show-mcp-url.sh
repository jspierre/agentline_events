#!/usr/bin/env bash
# Print the MCP server URL to paste into ChatGPT. The URL contains the
# capability token: treat it like a password.
set -euo pipefail
INSTANCE=agentline-bridge
[[ "${1:-}" == "--instance" ]] && INSTANCE="$2"
ENV="/etc/$INSTANCE/bridge.env"
TOKEN="$(grep -E '^BRIDGE_MCP_PATH_TOKEN=' "$ENV" | cut -d= -f2-)"
BASE="$(grep -E '^BRIDGE_PUBLIC_BASE_URL=' "$ENV" | cut -d= -f2-)"
echo "${BASE%/}/mcp/$TOKEN"
