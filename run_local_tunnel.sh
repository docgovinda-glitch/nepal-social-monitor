#!/usr/bin/env bash
# run_local_tunnel.sh - Runs permanent Cloudflare Tunnel (ai.gkshah.com.np) or quick tunnel fallback and registers URL in Supabase
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

PORT="${LOCAL_AI_PORT:-8081}"
LOG_DIR="${LOCAL_AI_ROOT:-$HOME/.local/llama-vulkan}"
mkdir -p "$LOG_DIR"
CF_LOG="$LOG_DIR/cloudflared.log"
CF_CONFIG="${HOME}/.cloudflared/config.yml"
PERMANENT_URL="${LOCAL_AI_PERMANENT_URL:-https://ai.gkshah.com.np}"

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

publish_url() {
    local target_url="$1"
    "$DIR/.venv/bin/python" -c "
import os
if os.path.exists('.env'):
    for line in open('.env', 'r', encoding='utf-8'):
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            os.environ.setdefault(k.strip(), v.strip().strip('\x27\"'))
import nepal_ai
ok = nepal_ai.publish_tunnel_url_to_supabase('${target_url}/v1')
print('Published tunnel URL:', '${target_url}/v1', 'ok=', ok)
" || true
}

rm -f "$CF_LOG"
if [ -f "$CF_CONFIG" ]; then
    publish_url "$PERMANENT_URL"
    exec /usr/local/bin/cloudflared tunnel --config "$CF_CONFIG" --logfile "$CF_LOG" run
fi

/usr/local/bin/cloudflared tunnel --url "http://127.0.0.1:${PORT}" --logfile "$CF_LOG" &
CF_PID=$!

cleanup() {
    kill "$CF_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 30); do
    if [ -f "$CF_LOG" ]; then
        TUNNEL_URL="$(grep -oE 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' "$CF_LOG" | head -n 1 || true)"
        if [ -n "$TUNNEL_URL" ]; then
            publish_url "$TUNNEL_URL"
            break
        fi
    fi
    sleep 1
done

wait "$CF_PID"
