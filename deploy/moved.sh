#!/usr/bin/env bash
# After this gateway's owner was moved to AgenticFlowz: stop the worker and let this address only show the way there.
# Usage: echo LINK | sudo deploy/moved.sh [--instance NAME] --to https://NEW-SITE     (LINK: from the new site's "deploy/af.sh phone-link EMAIL")
#        sudo deploy/moved.sh [--instance NAME] --undo        this gateway works again as before (point the phone line back as well)
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"; INSTANCE=""; TO=""; UNDO=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) INSTANCE="$2"; shift 2 ;; --to) TO="${2%/}"; shift 2 ;; --undo) UNDO=1; shift ;;
    -h|--help) sed -n '2,4p' "$0"; exit 0 ;; *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -n "$INSTANCE" ]] || INSTANCE="$(grep -lxF "app_dir=$APP_DIR" /var/lib/*/install-manifest.txt 2>/dev/null | head -1 | cut -d/ -f4 || true)"
ENVF="/etc/$INSTANCE/bridge.env"; [[ -n "$INSTANCE" && -f "$ENVF" ]] || { echo "no installed gateway found here (give --instance)" >&2; exit 1; }
LINK=""
if [[ $UNDO -eq 0 ]]; then
  [[ "$TO" =~ ^https://[a-z0-9.-]+$ ]] || { echo "--to needs the new site's address, like https://example.com" >&2; exit 2; }
  read -r LINK || true
  [[ "$LINK" =~ ^"$TO"/crm/setup\?key=[A-Za-z0-9_-]{20,}$ ]] || { echo "the one-time link is missing or isn't for $TO; nothing was changed" >&2; exit 2; }
fi
NEW="$(mktemp "$ENVF.XXXXXX")"; trap 'rm -f "$NEW"' EXIT
cp -p "$ENVF" "$NEW"                                         # keeps its owner and mode
grep -v '^BRIDGE_MOVED_' "$ENVF" > "$NEW"
if [[ $UNDO -eq 0 ]]; then printf 'BRIDGE_MOVED_TO=%s\nBRIDGE_MOVED_LINK=%s\n' "$TO" "$LINK" >> "$NEW"; fi
mv "$NEW" "$ENVF"
if [[ $UNDO -eq 0 ]]; then systemctl disable -q --now "$INSTANCE-worker"; else systemctl enable -q --now "$INSTANCE-worker"; fi
systemctl enable -q "$INSTANCE-web"; systemctl restart "$INSTANCE-web"
PORT="$(grep -E '^BRIDGE_BIND_PORT=' "$ENVF" | cut -d= -f2-)"
for _ in $(seq 20); do curl -fsS "http://127.0.0.1:${PORT:-8791}/health" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "http://127.0.0.1:${PORT:-8791}/health"; echo
[[ $UNDO -eq 0 ]] && echo "$INSTANCE only shows the way to $TO now." || echo "$INSTANCE works again."
