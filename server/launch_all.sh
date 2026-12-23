#!/usr/bin/env bash
# One-click launcher for LiteDive Local GPU Stack on single RTX PRO 6000 (96 GiB)
#   - Port 30000: SGLang Qwen4-35B-A3B-NVFP4 (Fast-Eye + Slow-Brain)
#   - Port 30001: SGLang Qwen3-ASR-1.7B (Streaming/Short ASR)
#   - Port 6006 : LiteDive Gateway (/ws Binary+JSON + /v1/chat/completions Slow-Brain SSE, AutoDL default)

set -euo pipefail

REPO_ROOT="/root/autodl-tmp/litedive"
GGA_PY="/root/autodl-tmp/conda/envs/gga/bin/python"
DIVE_PY="/root/autodl-tmp/conda/envs/dive/bin/python"
GATEWAY_PORT="${LITEDIVE_GATEWAY_PORT:-6006}"
LOG_DIR="${REPO_ROOT}/server/logs"
mkdir -p "${LOG_DIR}"

export CUDA_HOME="/usr/local/cuda"
export CUDA_PATH="/usr/local/cuda"
export PATH="/usr/local/cuda/bin:/root/autodl-tmp/conda/envs/gga/bin:${PATH}"

wait_ready() {
  local name="$1"
  local url="$2"
  local timeout_s="$3"
  local start_ts
  start_ts=$(date +%s)
  echo "[Launch] Waiting for ${name} (${url})..."
  while true; do
    if curl -sf --max-time 2 "${url}" >/dev/null 2>&1; then
      echo "[Launch] ${name} is READY!"
      return 0
    fi
    local now_ts
    now_ts=$(date +%s)
    if (( now_ts - start_ts >= timeout_s )); then
      echo "[Launch] ERROR: ${name} did not become ready within ${timeout_s}s"
      return 1
    fi
    sleep 2
  done
}

# Optional: enable persistence mode if running with permissions
nvidia-smi -pm 1 >/dev/null 2>&1 || true

# 1. Start Qwen4-35B-A3B-NVFP4 (:30000) if not already listening
if curl -sf --max-time 2 http://127.0.0.1:30000/v1/models >/dev/null 2>&1; then
  echo "[Launch] Qwen4 (:30000) already running, reusing."
else
  echo "[Launch] Starting Qwen4-35B-A3B-NVFP4 on :30000..."
  SGLANG_VLM_CACHE_SIZE_MB=2048 \
  SGLANG_FAST_IMAGE_PROCESSOR_DEVICE=cpu \
  nohup "${GGA_PY}" -m sglang.launch_server \
    --model-path "${REPO_ROOT}/model/Qwen4-35B-A3B-NVFP4" \
    --served-model-name qwen4-35b-a3b \
    --host 0.0.0.0 \
    --port 30000 \
    --trust-remote-code \
    --mem-fraction-static 0.72 \
    --context-length 32768 \
    --chunked-prefill-size 2048 \
    --reasoning-parser qwen4 \
    --tool-call-parser qwen4 \
    --mm-preprocess-cache-size-mb 512 \
    --mamba-track-interval 64 \
    --enable-cache-report \
    > "${LOG_DIR}/qwen4.log" 2>&1 &
  wait_ready "Qwen4 (:30000)" "http://127.0.0.1:30000/v1/models" 600
fi

# 2. Start Qwen3-ASR-1.7B (:30001) if not already listening
if curl -sf --max-time 2 http://127.0.0.1:30001/v1/models >/dev/null 2>&1; then
  echo "[Launch] Qwen3-ASR (:30001) already running, reusing."
else
  echo "[Launch] Starting Qwen3-ASR-1.7B on :30001..."
  nohup "${GGA_PY}" -m sglang.launch_server \
    --model-path "${REPO_ROOT}/model/Qwen3-ASR-1.7B" \
    --served-model-name qwen3-asr-1.7b \
    --host 0.0.0.0 \
    --port 30001 \
    --trust-remote-code \
    --mem-fraction-static 0.45 \
    --context-length 4096 \
    > "${LOG_DIR}/asr.log" 2>&1 &
  wait_ready "Qwen3-ASR (:30001)" "http://127.0.0.1:30001/v1/models" 180
fi

# 3. Start LiteDive Gateway (:${GATEWAY_PORT}, default 6006 for AutoDL custom service)
if curl -sf --max-time 2 "http://127.0.0.1:${GATEWAY_PORT}/health" >/dev/null 2>&1; then
  echo "[Launch] Gateway (:${GATEWAY_PORT}) already running."
else
  echo "[Launch] Starting LiteDive Gateway on :${GATEWAY_PORT}..."
  cd "${REPO_ROOT}"
  nohup "${DIVE_PY}" -m uvicorn server.gateway:app \
    --host 0.0.0.0 \
    --port "${GATEWAY_PORT}" \
    --ws-ping-interval 20 \
    --ws-ping-timeout 20 \
    > "${LOG_DIR}/gateway.log" 2>&1 &
  wait_ready "Gateway (:${GATEWAY_PORT})" "http://127.0.0.1:${GATEWAY_PORT}/health" 30
fi

echo "[Launch] All services are UP! Health:"
curl -s "http://127.0.0.1:${GATEWAY_PORT}/health" && echo ""
