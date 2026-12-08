#!/usr/bin/env bash
# run.sh - One-click launcher for Nepal Social Monitor + Local Vulkan GPU AI
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$DIR"

# Keep local CPU MT unloaded by default so 8 GB system RAM stays clear while Vulkan GPU AI runs
export ENABLE_LOCAL_TRANSLATION_FALLBACK="${ENABLE_LOCAL_TRANSLATION_FALLBACK:-false}"

if [ "${AUTO_START_LOCAL_AI:-1}" != "0" ] && [ -x "$DIR/run_local_ai.sh" ]; then
    if ! curl -sf "http://127.0.0.1:${LOCAL_AI_PORT:-8081}/health" >/dev/null 2>&1; then
        echo "⚡ Starting Local Vulkan GPU AI Server (Radeon Pro 580X)..."
        mkdir -p "${LOCAL_AI_ROOT:-$HOME/.local/llama-vulkan}"
        nohup "$DIR/run_local_ai.sh" >> "${LOCAL_AI_ROOT:-$HOME/.local/llama-vulkan}/llama-server.log" 2>&1 &
        echo $! > "${LOCAL_AI_ROOT:-$HOME/.local/llama-vulkan}/llama-server.pid"
    else
        echo "⚡ Local Vulkan GPU AI Server already online on port ${LOCAL_AI_PORT:-8081}."
    fi
fi

echo "🇳🇵 Starting Nepal Social Media Monitor..."

"$DIR/.venv/bin/streamlit" run "$DIR/app.py" --server.port 8501 --server.headless "${STREAMLIT_HEADLESS:-false}"
