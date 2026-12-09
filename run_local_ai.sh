#!/usr/bin/env bash
# run_local_ai.sh - Launches llama-server on AMD Radeon Pro 580X (8 GB VRAM) via Vulkan/MoltenVK
set -euo pipefail

LLAMA_ROOT="${LOCAL_AI_ROOT:-$HOME/.local/llama-vulkan}"
SERVER_BIN="${LOCAL_AI_BIN:-$LLAMA_ROOT/build/bin/llama-server}"
MODEL_PATH="${LOCAL_AI_MODEL_PATH:-$LLAMA_ROOT/models/google_gemma-4-E2B-it-Q4_K_M.gguf}"
HOST="${LOCAL_AI_HOST:-127.0.0.1}"
PORT="${LOCAL_AI_PORT:-8081}"
CTX_SIZE="${LOCAL_AI_CTX_SIZE:-2048}"
PARALLEL_SLOTS="${LOCAL_AI_PARALLEL:-1}"
GEN_THREADS="${LOCAL_AI_THREADS:-4}"
BATCH_THREADS="${LOCAL_AI_THREADS_BATCH:-6}"

export VULKAN_SDK="${VULKAN_SDK:-$HOME/.local/vulkan-sdk/macOS}"
if [ -f "$VULKAN_SDK/share/vulkan/icd.d/MoltenVK_icd.json" ]; then
    export VK_ICD_FILENAMES="$VULKAN_SDK/share/vulkan/icd.d/MoltenVK_icd.json"
elif [ -f "/usr/local/Cellar/molten-vk/1.4.2/etc/vulkan/icd.d/MoltenVK_icd.json" ]; then
    export VK_ICD_FILENAMES="/usr/local/Cellar/molten-vk/1.4.2/etc/vulkan/icd.d/MoltenVK_icd.json"
fi
export DYLD_LIBRARY_PATH="$VULKAN_SDK/lib:${DYLD_LIBRARY_PATH:-}"

if [ ! -x "$SERVER_BIN" ]; then
    echo "Error: llama-server binary not found at $SERVER_BIN" >&2
    exit 1
fi
if [ ! -f "$MODEL_PATH" ]; then
    echo "Error: GGUF model not found at $MODEL_PATH" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -z "${LOCAL_AI_API_KEY:-}" ] && [ -f "$SCRIPT_DIR/.env" ]; then
    LOCAL_AI_API_KEY="$(grep -E '^LOCAL_AI_API_KEY=' "$SCRIPT_DIR/.env" | tail -n 1 | cut -d '=' -f2- | tr -d '"'\''\r ')"
fi

echo "Starting Local Vulkan AI Server ($MODEL_PATH) on http://$HOST:$PORT ..."
CMD=(
    "$SERVER_BIN"
    -m "$MODEL_PATH"
    --host "$HOST"
    --port "$PORT"
    -ngl 99
    -fa off
    -c "$CTX_SIZE"
    -np "$PARALLEL_SLOTS"
    --reasoning off
    --reasoning-budget 0
    -t "$GEN_THREADS"
    -tb "$BATCH_THREADS"
    --spec-type ngram-simple
    --metrics
)
if [ -n "${LOCAL_AI_API_KEY:-}" ]; then
    CMD+=(--api-key "$LOCAL_AI_API_KEY")
fi
exec "${CMD[@]}"
