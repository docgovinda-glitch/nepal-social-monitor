#!/usr/bin/env bash
# run_local_tunnel.sh - Starts Cloudflare quick tunnel to local Vulkan AI server and registers URL in Supabase
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

PORT="${LOCAL_AI_PORT:-8081}"
LOG_DIR="${LOCAL_AI_ROOT:-$HOME/.local/llama-vulkan}"
mkdir -p "$LOG_DIR"
CF_LOG="$LOG_DIR/cloudflared.log"

if [ ! -x /usr/local/bin/cloudflared ]; then
    echo "Error: cloudflared not found at /usr/local/bin/cloudflared" >&2
    exit 1
fi

# Wait briefly for llama-server to start listening on boot
for _ in $(seq 1 30); do
    if curl -sf "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

rm -f "$CF_LOG"
/usr/local/bin/cloudflared tunnel --url "http://127.0.0.1:${PORT}" --logfile "$CF_LOG" &
CF_PID=$!

cleanup() {
    kill "$CF_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# Watch for trycloudflare.com URL and publish to Supabase for Streamlit Cloud auto-discovery
for _ in $(seq 1 30); do
    if [ -f "$CF_LOG" ]; then
        TUNNEL_URL="$(grep -oE 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' "$CF_LOG" | head -n 1 || true)"
        if [ -n "$TUNNEL_URL" ]; then
            "$DIR/.venv/bin/python" -c "
import os
if os.path.exists('.env'):
    for line in open('.env', 'r', encoding='utf-8'):
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            os.environ.setdefault(k.strip(), v.strip().strip('\x27\"'))
import nepal_ai
ok = nepal_ai.publish_tunnel_url_to_supabase('${TUNNEL_URL}/v1')
print('Published tunnel URL:', '${TUNNEL_URL}/v1', 'ok=', ok)
" || true
            break
        fi
    fi
    sleep 1
done

wait "$CF_PID"
