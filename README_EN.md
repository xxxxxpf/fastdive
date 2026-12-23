<p align="center">
  <img src="assets/litedive-logo.svg" alt="LiteDive Logo" width="84" />
</p>

<h1 align="center">LiteDive</h1>

<p align="center">
  <strong>Ultra-Low-Latency · Single-GPU Self-Hosted · Pure-Vision Voice Desktop Control Engine</strong><br/>
  macOS &amp; Windows Full Desktop Control · <code>0.20–0.35s</code> Voice-to-Action · <code>30–50</code> Concurrent Users on 1 GPU · Built-in API Key Quotas &amp; <code>/admin</code> Dashboard
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-34D399.svg" alt="MIT License" /></a>
  <a href="https://github.com/xxxxxpf/litedive/releases"><img src="https://img.shields.io/github/v/release/xxxxxpf/litedive?color=38BDF8&label=Releases" alt="GitHub Releases" /></a>
</p>

<p align="center">
  <a href="README.md">简体中文</a> &nbsp;|&nbsp; <strong>English</strong>
</p>

---

**LiteDive** controls any desktop application or web page via natural voice commands using only native GPU screen capture and OS-level mouse/keyboard events—no app-specific plugins or Accessibility DOM trees required. The entire vision model (`Qwen4-35B-A3B-NVFP4`), speech recognition (`Qwen3-ASR-1.7B`), multi-user API Key auth, and monitoring dashboard run **100% privately on a single self-hosted GPU**, with zero cloud API fees and zero audio/transcript persistence on disk.

## Key Metrics at a Glance

| Dimension | Measured Performance / Engineering Highlights |
| :--- | :--- |
| **Voice-to-First-Action Latency** | End-of-speech to first mouse/keyboard action in **`0.20 – 0.35s`**; deterministic Fast-Path commands execute in **`<0.2ms`** (zero VLM inference) |
| **Long-Horizon TTFT** | O(1) Single-Image Prefix Tree + Chunked Eviction + Hybrid RadixCache keeps 20+ turn tasks steady at **`~120ms`** |
| **Vision Decoding Speed** | Single-GPU `Qwen4-35B-A3B-NVFP4` sustained at **`~190 – 210 tok/s`** |
| **ASR Latency** | `Qwen3-ASR-1.7B` high-accuracy bilingual (ZH/EN) recognition, steady-state P50 **`~65 – 95ms`** |
| **Single-GPU Concurrency** | Single RTX PRO 6000 (96 GiB): **30–50 users** sweet spot (E2E P50 `222–280ms` / P95 `<450ms`); peak **160 users / 32-way same-ms burst / 19.2 QPS / 0 OOM** |
| **Kernel-Level Hardware E-Stop** | Dedicated daemon thread via macOS `Quartz.CGEventTap` / Windows `SetWindowsHookEx`; mouse-shake / click / double-`Esc` abort in **`~10–15ms`** |
| **Slim Cross-Platform Packaging** | Zero OpenCV dependency (`Pillow` + pure NumPy pipeline) + trimmed `PySide6`; standalone installers shrink to **`~30–45 MB`** |
| **Multi-User Governance & Privacy** | `SQLite WAL` dual-channel API Key auth & token quota ledger + zero-CDN `/admin` dashboard; **zero audio, transcript, or prompt logging** on server |

---

## 1. Interface Preview

### 1.1 Desktop Client (Dynamic Island HUD, Interactive States & Pointer Feedback)

All floating overlays, live subtitles, action toasts, and pointer ripples enable OS-level capture exclusion (macOS `NSWindowSharingNone` / Windows `WDA_EXCLUDEFROMCAPTURE`) and never steal foreground focus—**crystal clear to the user, completely invisible to screen capture** (every widget below is natively rendered by [litedive/hud.py](litedive/hud.py) via PySide6):

![LiteDive Dynamic Island HUD, Right-Click Control Center, Interactive States and Pointer Effects](assets/screenshots/frontend-hud.png)

- **Dynamic Island Pill (`398 × 46px`) & Interactive States**: Floats above full-screen apps with free drag & reset; features a live 3-bar microphone waveform and single-line embedded ASR subtitle (`3.2s` hold), seamlessly transitioning between High-Risk Confirmation (15s countdown bar + `✓`/`✗`), Human Takeover (`▶` resume), Privacy Shield, and True-Disconnect Sleep.
- **Right-Click Control Center (`372px`)**: Displays the B1 vector logo and real-time quota badge (`Today / Remaining tokens` with `<=10%` amber warning and exhausted rose alert); hot-toggles Push-to-Talk (PTT) vs. hands-free voice, local TTS, 4-level noise gate, Privacy Shield & custom keywords, Mouse Takeover, High-Risk Confirmation, multi-monitor lock, and instant sleep without restarting.
- **Centered Action Toasts & 60fps Pointer Feedback**: Keycap combos, direct app/web launches, and text-entry toasts pop atomically centered below the pill; click/double-click water ripples and slender glowing scroll chevrons show every AI pointer action in real time.

### 1.2 Backend Operations Dashboard (`/admin` Multi-User Monitoring & Quota Control)

Open `https://<your-gateway-host>/admin` in any browser to access the zero-CDN single-page dashboard (3s auto-refresh, dark/light themes):

![LiteDive Backend /admin Monitoring and API Key Quota Dashboard](assets/screenshots/backend-admin.png)

- **Real-Time Overview & GPU Telemetry**: Live health badges for `Gateway :6006`, `Qwen4 :30000`, and `ASR 1.7B :30001`; 8 KPI cards tracking active sessions, slow-brain concurrency, total/daily tokens, RadixCache hit rate, average VLM TTFT / TPS / ASR latency, plus live `nvidia-smi` VRAM, temperature, utilization, and power draw.
- **Interactive Charts & Breakdown**: Switch between `1h / 24h / 7d / 30d` for global and per-user token curves, user quota rankings, dual-axis request & TTFT/ASR latency trends, and request-type distribution (`vision` / `step` / `slow` / `fast_path`).
- **Live Sessions & API Key Provisioning**: Inspect active WebSocket clients with one-click force disconnect; mint new API Keys (with one-click `.env` copy), edit token quotas & concurrency limits, enable/disable keys (instant disconnect), and audit or export per-user call history as CSV.

---

## 2. Core Architecture & Deep-Dive Engineering

### 2.1 End-to-End Latency Budget: Hiding Vision Encoding Inside Human Speech

| Stage | Typical Latency | Key Engineering Optimizations |
| :--- | :---: | :--- |
| **1. Client Audio & Dual-Threshold VAD** | `0 – 130ms` | 100Hz 1st-order HPF + Soft AGC + 300ms pre-roll / 180ms PTT release tail; `130ms` soft pause triggers speculative inference |
| **2. Speech-Onset Frame Push & Warmup** | **Hidden in parallel** | Binary JPEG frame ships on speech onset; gateway fires SGLang `max_tokens=1` prefill to warm ViT & prefix cache |
| **3. Speech Recognition (`Qwen3-ASR-1.7B`)** | `65 – 95ms` | In-memory 16kHz WAV encoding (zero disk I/O) + audio-duration-capped `max_new_tokens` |
| **4. Fast-Eye First Token (`Qwen4` TTFT)** | `115 – 135ms` | O(1) Single-Image Prefix Tree + Chunked Eviction + `/dev/shm` zero-Base64 frame reuse |
| **5. Streaming First-Line DSL Execution** | `20 – 45ms` | 21 ultra-short 3–6 token/line primitives; OS mouse/keyboard fires on the first newline while decoding continues |
| **Total End-to-End (Speech End → First Action)** | **`~200 – 350ms`** | Deterministic Fast-Path commands skip stages 4–5 completely (**`<0.2ms`**) |

- **Speculative Pre-Inference on Dual-Threshold VAD**: After **`130ms` (Soft Pause)**, the gateway speculatively runs ASR + vision decoding and buffers results; once **`250ms` (Hard End)** confirms silence, actions fire in **0ms**. If the user keeps speaking (`speech.resume`), the gateway calls SGLang `/abort_request` to free the GPU slot within **`<5ms`**.
- **Turn Epoch Isolation & Soft Steering**: Every turn carries a monotonically increasing `epoch`, enabling instant mid-task voice steering and `<1ms` local TTS barge-in while discarding stale frames and actions.

### 2.2 Hybrid Mamba/Attention Inference & Prefix Caching

- **O(1) Single-Image Prefix Tree + Chunked Eviction**:
  - Past turns are strictly appended as immutable compact text (`user command + executed DSL + receipts`), keeping exactly **1 live screenshot** in context so TTFT never grows linearly over long tasks.
  - **Chunked Eviction** (cap 48 steps, dropping the oldest half to keep 24 on overflow) replaces per-turn `deque` sliding windows, eliminating index-0 prefix shifts that would otherwise invalidate SGLang's Hybrid RadixCache. Combined with `--mamba-track-interval 64` and a 60s system-prompt keepalive, 20+ turn tasks stay flat at **`~120ms`** TTFT.
- **`/dev/shm` Zero-Base64 Shared Memory Frame Pool (`ShmFrameCache`)**: Binary JPEGs are written atomically by `frame_hash` to RAM disk `/dev/shm/litedive_frames/` and passed via `file://` URLs directly to co-located SGLang (`SGLANG_VLM_CACHE_SIZE_MB=2048`, `--mm-preprocess-cache-size-mb 512`), avoiding 33% Base64 bloat and redundant ViT preprocessing.
- **Zero-Copy Binary Wire Protocol (v1) + `TCP_NODELAY=1`**: Disables Nagle's algorithm on connect to remove `40–200ms` coalescing stalls; media streams use 1-byte header binary frames (`0x01` PCM, `0x02` Full JPEG, `0x03` Delta ROI JPEG) while control signaling stays lightweight JSON.
- **Single-GPU Co-Location & Slow-Brain Concurrency Isolation**: `Qwen4-35B-A3B-NVFP4` (`:30000`) and `Qwen3-ASR-1.7B` (`:30001`) share one GPU; `LITEDIVE_SLOW_CONCURRENCY=2` caps background long-form generation so writing/coding never blocks foreground interactive users.

### 2.3 Streaming Line-DSL, Fast/Slow Dual-Brain & Visual Precision Loop

- **21-Primitive Line-Oriented DSL**: `c / dc / rc / m / d / s / z / scr / t / p / k / o / w / llm / flush / read / say / confirm / done / ask / stop / ignore` (normalized `0..1000` coordinates), cutting output tokens by 70%+ versus JSON tool calls and supporting multi-column Excel TSV pastes with formulas.
- **Tiered Reasoning (Fast vs. Slow Brain)**: Interactive vision control plus `llm text` / `llm screen` disable thinking (`enable_thinking=False`, **`~65ms`** TTFT) for instant streaming paste or speech; `llm code` / `llm think` automatically enable reasoning in a background coroutine, stripping Markdown fences before atomic paste or file write without interrupting status queries.
- **Zero-OpenCV Native Capture & Visual Safeguards**:
  - macOS `ScreenCaptureKit` + `CoreMedia` zero-copy lazy conversion and Windows `DXGI (dxcam)` Per-Monitor V2, paired with a slim **`Pillow` + pure NumPy** image pipeline.
  - Post-action `ChangeGate` settling + `local_changed()` micro-delta verification (distinguishing real icon state changes like likes/bookmarks from misclicks); `384×384` (32px patch-aligned, ~144 tokens) Delta crops for localized updates; automatic **3× AutoZoom** with a crisp `17×17` ring-free 2px red crosshair on misclicks; built-in guards for Excel row/column alignment, loading modals, and disabled buttons.
  - **`<0.02ms` Local App Index + 40+ Web Fallbacks**: Indexes installed desktop apps asynchronously at startup so installed apps launch natively (with cold-launch settling guards), while missing apps (e.g., Bilibili, Douyin, GitHub, Zhihu) open directly in the browser with zero trial-and-error.

### 2.4 Four-Layer Safety Shields & Strict Privacy Boundary

1. **Kernel-Level Hardware E-Stop (`~10–15ms`)**: Dedicated `Quartz.CGEventTap` (macOS) / `SetWindowsHookEx` (Windows) thread aborts active inference, drags, and waits immediately upon mouse movement, clicks, or double-`Esc`.
2. **High-Risk Physical Confirmation + TOCTOU Guard**: Suspends destructive actions (delete, empty trash, overwrite, send/pay) for 15s with a target halo until approved via **✓** or `Ctrl+Shift+Y`, verifying frame integrity before execution.
3. **Sensitive-Window Privacy Shield**: Automatically pauses screen capture and audio on password managers, incognito windows, banking pages, and custom user keywords.
4. **Anti-Loop & Negative-Feedback Guard**: Intercepts repeated or A↔B ping-pong loops and blocks failed coordinate targets on negative user feedback.
5. **Strict Data-Retention Boundary**: Server DB and logs **never store** raw audio, user speech text, model outputs, or prompts—only anonymized metrics and latencies. Temporary frames reside strictly in `/dev/shm` RAM.

---

## 3. Single-GPU Benchmarks & Concurrency Capacity

Hardware: single **NVIDIA RTX PRO 6000 Blackwell (96 GiB)** running `Qwen4-35B-A3B-NVFP4` (`:30000`) + `Qwen3-ASR-1.7B` (`:30001`) + `LiteDive Gateway` (`:6006`) concurrently (script: [server/bench_load_ramp.py](server/bench_load_ramp.py)):

### 3.1 Sustained Multi-User Office Concurrency (15 → 160 Users)

| Simulated Users | Throughput | Success Rate | ASR P50 | VLM TTFT (P50 / P95) | End-to-End (P50 / P95) | VRAM (GiB) | Experience Tier |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **15** | `1.99 req/s` | `100%` | `66.2 ms` | `134 / 234 ms` | **`239` / `364 ms`** | `92.2 / 95.6` | Instant & Fluid |
| **30** | `2.83 req/s` | `100%` | `62.5 ms` | `128 / 233 ms` | **`222` / `389 ms`** | `92.2 / 95.6` | Instant & Fluid |
| **50** | `3.44 req/s` | `100%` | `65.4 ms` | `181 / 259 ms` | **`280` / `448 ms`** | `92.9 / 95.6` | Sweet-Spot Ceiling |
| **80** | `7.37 req/s` | `100%` | `65.9 ms` | `240 / 339 ms` | **`427` / `1126 ms`** | `94.2 / 95.6` | Light Queueing |
| **120** | `13.31 req/s` | `100%` | `71.2 ms` | `303 / 464 ms` | **`844` / `2132 ms`** | `86.1 / 95.6` | High Load |
| **160** | `15.01 req/s` | `100%` | `71.1 ms` | `325 / 650 ms` | **`1498` / `3011 ms`** | `88.4 / 95.6` | Saturated Steady-State |

### 3.2 Same-Millisecond Burst Stress Test

- Passed **32-way simultaneous same-millisecond burst 100% (32/32)** at **`19.23 QPS`** peak Qwen4 throughput, `92.2 / 95.6 GiB` peak VRAM, **0 OOM**.
- Recommended production sizing: **30–50 active concurrent users** per 96 GiB GPU (scales to larger teams seamlessly via 300s idle true-disconnect sleep).

---

## 4. Client Quickstart (End Users)

> **Zero-Setup Desktop Installers**: Download pre-built **macOS (`LiteDive-macOS-arm64.dmg`)** or **Windows (`LiteDive-Windows-x64-Setup.exe` / portable `.zip`)** binaries directly from [GitHub Releases](https://github.com/xxxxxpf/litedive/releases). Launch the app and enter your gateway URL and API Key in the first-run GUI dialog. To run from source instead:

### 4.1 Install Dependencies (Python 3.12)

```bash
conda create -n dive python=3.12 -y
conda activate dive

cd ~/Desktop/litedive
pip install -r requirements.txt
```

### 4.2 Grant OS Permissions (First Run Only)

- **macOS**: In *System Settings → Privacy & Security*, grant your terminal (or `LiteDive.app`) **Screen Recording**, **Accessibility**, and **Microphone**, then **fully quit and reopen** the app.
  > When using Bluetooth headphones (e.g., AirPods), set *System Settings → Sound → Input* to the **built-in MacBook microphone** (keep output on headphones) to avoid narrowband HFP audio degradation.
- **Windows**: Runs out of the box in a normal terminal; run as **Administrator** only when controlling elevated admin windows.

### 4.3 Configure `.env` (Gateway URL & API Key)

Create `.env` in the repository root (or enter values in the first-run GUI dialog):

```env
LITEDIVE_LOCAL_URL=https://your-gateway-host
LITEDIVE_API_KEY=ldk_your_personal_api_key
```

### 4.4 Diagnostics & Launch

```bash
conda activate dive
cd ~/Desktop/litedive

# Optional: environment diagnostics / E2E latency probe / local token stats
python -m litedive doctor
python -m litedive probe
python -m litedive usage --days 7

# Launch (starts the floating Dynamic Island HUD by default)
python -m litedive
```

Once `[Audio] 麦克风通道已就绪` appears, speak naturally—**right-click the Dynamic Island** to adjust any setting without restarting.

### 4.5 Common CLI Flags & Global Hotkeys

| Command / Flag | Description |
| :--- | :--- |
| `python -m litedive [--ptt] [--no-speak]` | Launch voice control (optionally start in Push-to-Talk or mute TTS) |
| `--noise-profile {off,quiet,standard,office}` | Local noise-gate sensitivity preset (default: `standard`) |
| `--monitor N` | Pin to a specific display (`1`=primary, `2`=secondary; default follows cursor) |
| `--idle-sleep 300` | Auto true-disconnect sleep after N idle seconds (`0` disables) |
| `--dry-run` / `--no-hud` | Parse actions without driving OS input / disable floating HUD |

| Action | Shortcut |
| :--- | :--- |
| **Push-to-Talk (when PTT is enabled)** | Hold **Right Option (macOS)** / **Right Alt (Win)** or **`Ctrl+Shift+Space`** |
| **Hardware E-Stop / Resume** | **Shake mouse**, click, double-tap **`Esc`**, or press **`Ctrl+Shift+X`** |
| **Mute / Unmute Mic** | **`Ctrl+Shift+M`** |
| **Approve High-Risk Confirmation** | Click **✓** on the HUD or press **`Ctrl+Shift+Y`** |
| **Quit** | **`Ctrl+C`** in terminal or click **Quit** in the right-click panel |

### 4.6 Build Standalone Desktop Apps Locally

```bash
# macOS (builds dist/LiteDive.app and compressed dist/LiteDive.dmg, ~30–45 MB)
conda activate dive && pip install -r requirements.txt
bash packaging/build_mac.sh

# Windows PowerShell (builds dist/LiteDive/LiteDive.exe; creates LiteDive-Setup.exe if Inno Setup is installed)
conda activate dive; pip install -r requirements.txt
powershell -ExecutionPolicy Bypass -File packaging/build_win.ps1
```

> For unsigned macOS builds shared to another Mac, run `xattr -cr /Applications/LiteDive.app` once before opening.

---

## 5. Server Deployment & `/admin` Operations (Admins)

### 5.1 Hardware & One-Click Launch

- **Recommended Hardware**: Single 48–96 GiB NVIDIA GPU (tested on RTX PRO 6000 96 GiB), CUDA 12.x; `SGLang` in the inference env (`gga`) and `fastapi`, `uvicorn`, `httpx`, `websockets` in the gateway env (`dive`).
- **Model Paths**: `model/Qwen4-35B-A3B-NVFP4` and `model/Qwen3-ASR-1.7B`.

```bash
# 1. Launch Qwen4 (:30000), Qwen3-ASR-1.7B (:30001), and unified Gateway (:6006)
bash server/launch_all.sh

# 2. Verify all three engines
curl -s http://127.0.0.1:6006/health

# 3. Read the auto-generated admin token (or pin via LITEDIVE_ADMIN_TOKEN)
cat server/data/.admin_token
```

Visit `https://<your-gateway-host>/admin` to issue API Keys, adjust user token quotas, monitor live sessions and GPU metrics, and export usage CSVs.

> In production, run `qwen4`, `asr`, and `gateway` in separate `screen` / `tmux` sessions so gateway & dashboard upgrades hot-restart without reloading GPU weights.

### 5.2 Server Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `LITEDIVE_GATEWAY_PORT` | `6006` | Unified gateway listening port |
| `LITEDIVE_REQUIRE_AUTH` | `1` | Enforce API Key auth and quota limits (`0` for local debugging only) |
| `LITEDIVE_ADMIN_TOKEN` | Auto-generated | Pin `/admin` login token (otherwise persisted in `server/data/.admin_token`) |
| `LITEDIVE_SLOW_CONCURRENCY` | `2` | Max concurrent slow-brain SSE slots to protect interactive vision TTFT |
| `SGLANG_QWEN4_URL` / `SGLANG_ASR_URL` | `:30000` / `:30001` | Internal SGLang engine endpoints |

---

## 6. Repository Layout

```text
litedive/
├── LICENSE                      # MIT License
├── README.md / README_EN.md     # Bilingual documentation (Chinese / English)
├── requirements.txt             # Slim client dependencies (Pillow + NumPy + PySide6, zero OpenCV)
├── litedive-showcase.html       # Self-contained offline showcase & interactive benchmark page
├── .github/workflows/           # GitHub Actions cross-platform build & Release workflow
├── assets/                      # B1 vector logo (.svg/.png/.ico) and README screenshots
├── packaging/                   # Trimmed PyInstaller spec and macOS/Windows build scripts
├── litedive/                    # Cross-platform client (cli/config/engine/hud/screen/actuator/dsl/llm/local_wire/vad/speaker/usage/prefs/doctor)
└── server/                      # Single-GPU private server (gateway/sglang_client/session/fast_path/admin_store/admin_ui/launch_all.sh/bench_load_ramp.py)
```

---

## 7. FAQ

1. **"Invalid API Key" or "Token quota exhausted"?**
   Check `LITEDIVE_API_KEY` in `.env` (or the GUI setup dialog / OS app data directory) for trailing spaces; if exhausted, ask the admin to increase the quota in `/admin` and resume immediately.
2. **macOS permissions granted, yet capture or mouse control fails?**
   After toggling Screen Recording or Accessibility, completely quit (`Cmd+Q`) and relaunch the terminal or `LiteDive.app`.
3. **False voice triggers in noisy offices?**
   Enable **Push-to-Talk (PTT)** from the right-click Control Center for 100% immunity, or switch the noise gate to **`office`** (or set `LITEDIVE_VAD_ONNX_PATH=/path/to/silero_vad.onnx` with `onnxruntime` for 2MB neural Silero VAD).
4. **Public gateway URL changed after a cloud GPU instance reboot?**
   Simply update `LITEDIVE_LOCAL_URL` on clients—all issued API Keys, quotas, and historical usage remain safely persisted in `server/data/litedive_admin.db`.

---

## 8. License

Licensed under the **[MIT License](LICENSE)**. Third-party components (`PySide6`, `SGLang`, `Qwen` model weights, etc.) remain subject to their respective open-source licenses.
