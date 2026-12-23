<p align="center">
  <img src="assets/litedive-logo.svg" alt="LiteDive Logo" width="84" />
</p>

<h1 align="center">LiteDive</h1>

<p align="center">
  <strong>超低延迟 · 私有化单卡部署 · 跨平台纯视觉语音桌面操控引擎</strong><br/>
  macOS &amp; Windows 全桌面操控 · 闭嘴到首动 <code>0.20–0.35s</code> · 单卡稳撑 <code>30–50</code> 人并发 · 内置 API Key 配额与 <code>/admin</code> 运维看板
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-34D399.svg" alt="MIT License" /></a>
  <a href="https://github.com/xxxxxpf/litedive/releases"><img src="https://img.shields.io/github/v/release/xxxxxpf/litedive?color=38BDF8&label=Releases" alt="GitHub Releases" /></a>
</p>

<p align="center">
  <strong>简体中文</strong> &nbsp;|&nbsp; <a href="README_EN.md">English</a>
</p>

---

**LiteDive** 不依赖任何应用私有插件或 Accessibility DOM 树，仅凭原生 GPU 屏幕画面与操作系统级键鼠，即可通过自然语言语音操控任意桌面软件与网页。整套视觉推理（`Qwen4-35B-A3B-NVFP4`）、语音识别（`Qwen3-ASR-1.7B`）、多用户鉴权与监控看板可 **100% 私有化部署在单张自有 GPU 上**，零云端 API 费用、零录音与对话文本落盘。

## 核心指标总览

| 维度 | 实测指标 / 工程特性 |
| :--- | :--- |
| **端到端首动延迟** | 闭嘴到鼠标/键盘首次响应 **`0.20 – 0.35s`**；确定性 Fast-Path 快捷指令 **`<0.2ms`** 零推理直出 |
| **长任务首字延迟（TTFT）** | O(1) 单图前缀树 + 块级历史裁剪 + Hybrid RadixCache，20+ 轮长任务恒定 **`~120ms`** |
| **视觉解码速度** | 单卡 `Qwen4-35B-A3B-NVFP4` 稳定 **`~190 – 210 tok/s`** |
| **语音识别延迟（ASR）** | `Qwen3-ASR-1.7B` 中英混读高精度识别，稳态 P50 **`~65 – 95ms`** |
| **单卡并发承载** | 单张 RTX PRO 6000 (96 GiB) 实测 **30–50 人**黄金响应区（E2E P50 `222–280ms` / P95 `<450ms`），极限峰值 **160 人 / 32 路同毫秒突发 / 19.2 QPS / 0 OOM** |
| **内核级硬件急停** | macOS `Quartz.CGEventTap` / Windows `SetWindowsHookEx` 独立守护线程，抢鼠标 / 点击 / 双击 `Esc` 急停 **`~10–15ms`** |
| **轻量化跨平台打包** | 零 OpenCV 依赖（`Pillow` + 纯 NumPy 管线）+ 精简 `PySide6`，单端安装包可瘦身至 **`~30–45 MB`** |
| **多用户管控与隐私** | `SQLite WAL` 双通道 API Key 鉴权与配额账本 + 零外链 `/admin` 可视化看板；服务端**零录音、零对话文本、零提示词落盘** |

---

## 一、界面预览

### 1. 前端客户端（灵动岛 HUD、交互状态与指针视觉反馈）

所有悬浮窗、实时字幕、操作轻提示与指针动效均启用系统级防截屏标志（macOS `NSWindowSharingNone` / Windows `WDA_EXCLUDEFROMCAPTURE`）且不抢夺前台焦点——**用户全程清晰可见，模型截屏完全隐身**（下图所有组件均由 [litedive/hud.py](litedive/hud.py) 原生 PySide6 直接渲染）：

![LiteDive 客户端灵动岛 HUD、右键控制台、交互状态与指针动效](assets/screenshots/frontend-hud.png)

- **灵动岛胶囊（`398 × 46px`）与交互态**：跨全屏顶置、支持拖拽与复位；内置 3 柱实时麦克风波形与单行内嵌语音字幕（停留 `3.2s`），并在高危物理确认（倒计时底条 + `✓`/`✗`）、抢鼠标人工接手（`▶` 恢复）、敏感窗口隐私避让与真断连休眠间自动切换状态样式。
- **右键快捷控制台（`372px`）**：顶栏集成 B1 矢量 Logo 与实时余额徽章 **`今日 XX / 剩余 XX tokens`**（余量 `<=10%` 琥珀预警、耗尽玫瑰红提示），零重启切换按键说话（PTT）/ 免手语音、语音播报、四档降噪、隐私护盾与自定义避让词、抢鼠标让权、高危确认、多屏锁定与立即休眠。
- **居中操作轻提示 & 60fps 指针动效**：组合键、网页直开与文本输入轻提示紧贴胶囊正下方原子居中弹出；点击/双击水波涟漪与细长蓝光三连滚动箭头实时标示 AI 操作落点。

### 2. 后端运维看板（`/admin` 多用户监控与 API Key 额度管理）

浏览器访问 `https://你的服务端网关地址/admin` 即可登录零外链单页看板（3 秒自动刷新，支持深色/浅色主题）：

![LiteDive 后端 /admin 监控与 API Key 额度看板](assets/screenshots/backend-admin.png)

- **实时总览与 GPU 遥测**：顶部展示 `Gateway :6006` / `Qwen4 :30000` / `ASR 1.7B :30001` 健康状态与鉴权模式；8 项 KPI 实时监控活跃会话、慢脑并发、总/今日 Token、RadixCache 缓存命中率、视觉 TTFT / TPS / ASR 延迟，以及 `nvidia-smi` 显存、温度、算力利用率与功耗。
- **趋势图表与调用分析**：支持 `1h / 24h / 7d / 30d` 切换全服总计与分用户 Token 消耗曲线、用户配额进度排行、双轴请求量与 TTFT/ASR 延迟趋势、以及四类调用占比环形图（`vision` / `step` / `slow` / `fast_path`）。
- **在线会话与额度分发**：实时查看在线客户端并支持一键踢下线；一键发放新 Key（支持复制 `.env` 片段）、调整总额度与并发上限、启禁用（即时断连），并支持单用户调用明细审计与 CSV 导出。

---

## 二、核心架构与关键技术深度解析

### 1. 端到端低延迟工程：将视觉编码隐藏在人类说话时间里

| 阶段 | 典型耗时 | 关键工程优化 |
| :--- | :---: | :--- |
| **1. 端侧采音与双阈值 VAD** | `0 – 130ms` | 100Hz 一阶高通滤波 + Soft AGC + 300ms 环形预录 / 180ms 松键尾音保护；`130ms` 软停顿触发推测预推 |
| **2. 开口并行推帧 & 预热** | **与说话并行隐藏** | 开口瞬间推送二进制 JPEG 帧，服务端立即触发 SGLang `max_tokens=1` Prefill 预热 ViT 与前缀缓存 |
| **3. 语音识别（Qwen3-ASR-1.7B）** | `65 – 95ms` | 内存直转 16kHz WAV 零磁盘 I/O + 按音频时长动态限幅 `max_new_tokens` |
| **4. 视觉快脑首字（Qwen4 TTFT）** | `115 – 135ms` | O(1) 单图前缀树 + 块级历史裁剪 100% 命中历史缓存 + `/dev/shm` 零 Base64 复用预热帧 |
| **5. 首行流式 DSL 解码与执行** | `20 – 45ms` | 21 个 3–6 Token/行超短指令原语，收到首个换行符即边解码边驱动 OS 键鼠 |
| **全链路合计（闭嘴 → 首动）** | **`~200 – 350ms`** | 命中 Fast-Path 确定性快捷指令时直接跳过第 4–5 步，推理耗时 **`<0.2ms`** |

- **双阈值 VAD 推测预推（Speculative Pre-Inference）**：说话停顿满 **`130ms`（Soft Pause）** 即抢跑并行计算 ASR + 视觉推理并缓冲结果；静音满 **`250ms`（Hard End）** 确认说完后 **0ms 瞬发**；若用户继续说话（`speech.resume`），网关立刻通过 SGLang 请求 ID 调用 `/abort_request` 在 **`<5ms`** 内回收 GPU 槽位并丢弃推测缓冲。
- **Turn Epoch 世代号隔离与 Soft Steering**：每轮绑定单调递增 `epoch`，支持随时开口插话纠偏与 `<1ms` 打断本地系统 TTS 播报，所有滞后帧与过期动作瞬间失效。

### 2. Hybrid Mamba/Attention 推理与缓存工程

- **O(1) 单图前缀树 + 块级裁剪（Chunked Eviction）**：
  - 历史轮次仅以不可变的紧凑纯文本（`用户输入 + 已执行 DSL + 执行回执`）严格末尾追加，上下文恒定只保留**最新 1 帧图**，杜绝传统 GUI Agent 历史截图堆积导致的 TTFT 线性退化。
  - 采用**块级裁剪**（上限 48 步，满时一次性保留最近 24 步）替代逐条滑窗，彻底避免逐条 `popleft` 导致前缀整体左移使 Hybrid RadixCache 失效的问题；配合 `--mamba-track-interval 64` 与 60s System Prompt 保活，20+ 轮长任务 TTFT 始终稳在 **`~120ms`**。
- **`/dev/shm` 零 Base64 共享内存帧池（`ShmFrameCache`）**：网关按 `frame_hash` 将二进制 JPEG 原子写入内存盘 `/dev/shm/litedive_frames/`，以 `file://` URL 直喂同机 SGLang，配合 `SGLANG_VLM_CACHE_SIZE_MB=2048` 与 `--mm-preprocess-cache-size-mb 512`，省去 Base64 33% 体积膨胀与重复 ViT 预处理开销。
- **零拷贝二进制帧协议（Protocol v1）+ `TCP_NODELAY=1`**：连接建立即关闭 Nagle 算法消除 `40–200ms` 小包粘连；媒体流直走 1 字节帧头二进制帧（`0x01` PCM、`0x02` Full JPEG、`0x03` 局部 Delta ROI JPEG），仅控制信令走 JSON。
- **单卡双擎精细切分与慢脑并发隔离**：单张 GPU 上同跑 `Qwen4-35B-A3B-NVFP4`（`:30000`）与 `Qwen3-ASR-1.7B`（`:30001`），网关通过 `LITEDIVE_SLOW_CONCURRENCY=2` 限制慢脑长生成并发槽位，保障后台写作/编程不阻塞前台多用户视觉操控。

### 3. 超短流式行式 DSL、快慢双脑协同与精准视觉闭环

- **21 原语极简流式 DSL**：`c / dc / rc / m / d / s / z / scr / t / p / k / o / w / llm / flush / read / say / confirm / done / ask / stop / ignore`（坐标统一归一化 `0..1000`），相比 JSON Tool Call 节省 70%+ 解码 Token，且 Excel 多列 TSV 支持带公式一次贴完。
- **快慢同权分级深度思考**：视觉操控快脑与 `llm text` / `llm screen`（写作/邮件/看屏总结）关闭深度思考（`enable_thinking=False`，TTFT **`~65ms`** 秒出流式粘贴或朗读）；`llm code` / `llm think`（写代码/深度分析）自动开启深度思考并在独立后台协程执行，代码自动剥离 Markdown 围栏整块粘贴或安全落盘，中途询问进度不会打断生成。
- **零 OpenCV 轻量化原生抓屏与视觉防错**：
  - macOS `ScreenCaptureKit` + `CoreMedia` 零拷贝懒转码、Windows `DXGI (dxcam)` Per-Monitor V2；图像处理全面迁移至 **`Pillow` + 纯 NumPy**（无 `opencv-python` 重依赖）。
  - 动作后由 `ChangeGate` 判稳 + `local_changed()` 落点微变校验（区分点赞/收藏变色与真正点偏，杜绝反复连点）；局部变化自动切 `384×384`（对齐 `32×32` patch，约 144 tokens）Delta 帧；点偏自动触发 **3× AutoZoom**；内置多步闭环防早停、Excel 防飞底/防错列铁律、模态弹窗等待加载与灰色禁用按钮防死循环规则。
  - **本机应用 `<0.02ms` 秒查 + 40+ 常见站点网页兜底**：启动后台索引本机已装 App，已装优先拉起桌面端（并智能等待冷启动防误重开），未装（如抖音、B 站、小红书、知乎、GitHub 等）零试错直开网页版。

### 4. 四重人机安全护盾与隐私边界

1. **内核级硬件急停（`~10–15ms`）**：macOS `Quartz.CGEventTap` / Windows `SetWindowsHookEx` 独立守护线程监听晃鼠、点击与双击 `Esc`，瞬间中断当前推理与动作（含拖拽轨迹与 `wait` 子步）。
2. **高危物理确认 + TOCTOU 校验**：删文件、清空废纸篓、覆盖保存、对外发消息/付款前挂起 15 秒并高亮落点，需点击 **✓** 或按 `Ctrl+Shift+Y` 批准；执行前二次比对画面变化防 TOCTOU 误点并还原窗口焦点。
3. **敏感窗口隐私护盾**：识别密码管理器、无痕浏览、网银支付页及自定义避让词自动暂停截屏与收音，切离自动恢复。
4. **反死循环与否定反馈守卫**：自动拦截连续重复与 A↔B 乒乓死循环；听到「点错了/没点到」等否定反馈自动封禁失败坐标入口。
5. **严格数据留存边界**：服务端数据库与日志**不保存**任何语音录音、用户口述文本、模型回复或提示词，仅留存脱敏统计与延迟指标；推理临时帧仅驻留 `/dev/shm` 内存盘。客户端仅覆盖保存当次 `last_run.log` 及本地用量计数。

---

## 三、单卡实测性能与并发容量

实测硬件：单张 **NVIDIA RTX PRO 6000 Blackwell (96 GiB)**，`Qwen4-35B-A3B-NVFP4` (`:30000`) + `Qwen3-ASR-1.7B` (`:30001`) + `LiteDive Gateway` (`:6006`) 同卡共存（压测脚本：[server/bench_load_ramp.py](server/bench_load_ramp.py)）：

### 1. 稳态多用户办公并发（15 → 160 人）

| 模拟并发用户 | 实测吞吐 | 请求成功率 | ASR P50 | VLM TTFT (P50 / P95) | 全链路 E2E (P50 / P95) | 显存占用 (GiB) | 体验评级 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **15 人** | `1.99 req/s` | `100%` | `66.2 ms` | `134 / 234 ms` | **`239` / `364 ms`** | `92.2 / 95.6` | 极速流畅 |
| **30 人** | `2.83 req/s` | `100%` | `62.5 ms` | `128 / 233 ms` | **`222` / `389 ms`** | `92.2 / 95.6` | 极速流畅 |
| **50 人** | `3.44 req/s` | `100%` | `65.4 ms` | `181 / 259 ms` | **`280` / `448 ms`** | `92.9 / 95.6` | 黄金甜点上限 |
| **80 人** | `7.37 req/s` | `100%` | `65.9 ms` | `240 / 339 ms` | **`427` / `1126 ms`** | `94.2 / 95.6` | 可用轻排队 |
| **120 人** | `13.31 req/s` | `100%` | `71.2 ms` | `303 / 464 ms` | **`844` / `2132 ms`** | `86.1 / 95.6` | 高负载承压 |
| **160 人** | `15.01 req/s` | `100%` | `71.1 ms` | `325 / 650 ms` | **`1498` / `3011 ms`** | `88.4 / 95.6` | 吞吐饱和稳态 |

### 2. 同毫秒极限突发压测

- 实测 **32 路同毫秒并发撞击 100% 通过（32/32）**，Qwen4 峰值吞吐 **`19.23 QPS`**，显存峰值 `92.2 / 95.6 GiB`，全程 **0 OOM**。
- 推荐单张 96 GiB 卡承接 **30–50 人**日常高频团队办公；配合客户端 300s 闲置真断连休眠，可服务更大规模非同时在线团队。

---

## 四、客户端 Quickstart（终端用户）

> **免配环境直接安装**：可直接前往 [GitHub Releases](https://github.com/xxxxxpf/litedive/releases) 下载编译好的 **macOS (`LiteDive-macOS-arm64.dmg`)** 或 **Windows (`LiteDive-Windows-x64-Setup.exe` / 绿色版 `.zip`)** 桌面应用，双击启动后在首次弹出的 GUI 弹窗中填入网关地址与 API Key 即可使用。下方为从源码运行步骤：

### 1. 安装环境（Python 3.12）

```bash
conda create -n dive python=3.12 -y
conda activate dive

# 进入包含 requirements.txt 的外层项目根目录（不要 cd 进内层 litedive/）
cd ~/Desktop/litedive
pip install -r requirements.txt
```

### 2. 开启系统权限（仅首次）

- **macOS**：「系统设置 → 隐私与安全性」为终端（或 `LiteDive.app`）开启 **屏幕录制**、**辅助功能**、**麦克风** 3 项权限，授权后**彻底重启终端/应用**生效。
  > 佩戴蓝牙耳机（如 AirPods）时，建议在「系统设置 → 声音 → 输入」选择 **MacBook 本机麦克风**（输出保留蓝牙耳机），避免蓝牙 HFP 窄带模式影响识别精度。
- **Windows**：普通终端运行即可；操控管理员权限窗口时以**管理员身份**运行。

### 3. 配置 `.env`（网关地址与专属 API Key）

在项目根目录（与 `requirements.txt` 同级）创建或编辑 `.env`（也可直接启动后在首次弹出的 GUI 体检框里图形化填写）：

```env
LITEDIVE_LOCAL_URL=https://你的服务端网关地址
LITEDIVE_API_KEY=ldk_你的专属API密钥
```

### 4. 自检与启动

```bash
conda activate dive
cd ~/Desktop/litedive

# 可选：环境体检 / 端到端链路测速 / 本地用量统计
python -m litedive doctor
python -m litedive probe
python -m litedive usage --days 7

# 直接启动（默认启动顶置灵动岛 HUD）
python -m litedive
```

终端提示 `[Audio] 麦克风通道已就绪` 即可开始语音操控；**右键点击灵动岛**可零重启调整全部设置。

### 5. 常用命令行参数与热键

| 常用命令 / 参数 | 说明 |
| :--- | :--- |
| `python -m litedive [--ptt] [--no-speak]` | 启动语音操控（可选默认开启按键说话 / 关闭语音播报） |
| `--noise-profile {off,quiet,standard,office}` | 本地降噪防误触档位（默认 `standard`） |
| `--monitor N` | 锁定指定显示器（`1`=主屏，`2`=副屏；默认自动跟随光标） |
| `--idle-sleep 300` | 连续无操作自动真断连休眠秒数（设为 `0` 关闭） |
| `--dry-run` / `--no-hud` | 仅解析不执行键鼠 / 无头模式关闭灵动岛 |

| 操作 | 快捷键 |
| :--- | :--- |
| **按键说话（开启 PTT 时）** | 按住 **右 Option（macOS）** / **右 Alt（Win）** 或 **`Ctrl+Shift+Space`** |
| **硬件急停 / 恢复控制** | 直接**晃动鼠标**、点击鼠标、双击 **`Esc`**，或按 **`Ctrl+Shift+X`** |
| **静音 / 恢复收音** | **`Ctrl+Shift+M`** |
| **批准高危确认** | 点击灵动岛 **✓** 或按 **`Ctrl+Shift+Y`** |
| **退出程序** | 终端按 **`Ctrl+C`** 或右键控制台点「退出」 |

### 6. 打包成独立桌面 App（macOS `.app`/`.dmg` & Windows `.exe`）

客户端已完成零 OpenCV 轻量化改造与 PyInstaller 精简裁剪（剔除 30+ 个未用 Qt 子模块，打包态自动将 `.env` 与日志写入系统用户应用目录，并内置首次启动 GUI 密钥配置弹窗），在目标系统本机一键打包：

```bash
# macOS（生成 dist/LiteDive.app 与压缩安装包 dist/LiteDive.dmg，约 30–45 MB）
conda activate dive && pip install -r requirements.txt
bash packaging/build_mac.sh

# Windows PowerShell（生成 dist/LiteDive/LiteDive.exe；装有 Inno Setup 自动生成 LiteDive-Setup.exe）
conda activate dive; pip install -r requirements.txt
powershell -ExecutionPolicy Bypass -File packaging/build_win.ps1
```

> macOS 未签名版本首次发给他人试用时，在目标 Mac 终端执行一次 `xattr -cr /Applications/LiteDive.app` 即可打开。

---

## 五、服务端部署与 `/admin` 运维（管理员）

### 1. 硬件与一键拉起

- **推荐硬件**：单张 48–96 GiB NVIDIA GPU（实测 RTX PRO 6000 96 GiB），CUDA 12.x；推理环境（`gga`）安装 `SGLang`，网关环境（`dive`）安装 `fastapi`、`uvicorn`、`httpx`、`websockets`。
- **模型路径**：`model/Qwen4-35B-A3B-NVFP4` 与 `model/Qwen3-ASR-1.7B`。

```bash
# 1. 一键拉起 Qwen4 (:30000)、Qwen3-ASR-1.7B (:30001) 与统一网关 (:6006)
bash server/launch_all.sh

# 2. 检查三引擎健康状态
curl -s http://127.0.0.1:6006/health

# 3. 查看首次启动自动生成的管理员令牌（也可通过 LITEDIVE_ADMIN_TOKEN 固定）
cat server/data/.admin_token
```

浏览器访问 `https://你的服务端网关地址/admin` 登录看板即可发放 API Key、调整用户额度、监控 GPU 与在线会话，以及导出单用户调用审计 CSV。

> 生产环境建议用 `screen` / `tmux` 分别托管 `qwen4`、`asr` 与 `gateway`，升级网关与看板逻辑时仅需热重启 `gateway`，**无需重载大模型**。

### 2. 服务端常用环境变量

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `LITEDIVE_GATEWAY_PORT` | `6006` | 统一网关对外监听端口 |
| `LITEDIVE_REQUIRE_AUTH` | `1` | 强制开启 API Key 鉴权与配额拦截（`0` 仅限内网调试） |
| `LITEDIVE_ADMIN_TOKEN` | 自动生成 | 固定 `/admin` 管理员令牌（默认持久于 `server/data/.admin_token`） |
| `LITEDIVE_SLOW_CONCURRENCY` | `2` | 慢脑 SSE 最大并发槽位，保护前台视觉快脑低延迟 |
| `SGLANG_QWEN4_URL` / `SGLANG_ASR_URL` | `:30000` / `:30001` | 内网 SGLang 双擎地址 |

---

## 六、项目目录结构

```text
litedive/
├── LICENSE                      # MIT 开源协议
├── README.md / README_EN.md     # 中英双语项目文档（含前后端实景截图）
├── requirements.txt             # 客户端轻量化依赖（Pillow + NumPy + PySide6，零 OpenCV）
├── litedive-showcase.html       # 全离线项目演示与压测交互单页
├── .github/workflows/           # GitHub Actions 跨平台自动编译与 Release 发布工作流
├── assets/                      # B1 品牌矢量 Logo (.svg/.png/.ico) 与文档截图 (screenshots/)
├── packaging/                   # PyInstaller 瘦身配置与 macOS/Windows 一键打包脚本
├── litedive/                    # 跨平台客户端源码（cli/config/engine/hud/screen/actuator/dsl/llm/local_wire/vad/speaker/usage/prefs/doctor）
└── server/                      # 单卡私有化服务端（gateway/sglang_client/session/fast_path/admin_store/admin_ui/launch_all.sh/bench_load_ramp.py）
```

---

## 七、常见问题（FAQ）

1. **提示「API Key 无效」或「Token 额度已用完」？**
   检查 `.env`（打包版在 GUI 体检弹窗或用户应用目录）中的 `LITEDIVE_API_KEY` 是否无多余空格；若额度耗尽，管理员在 `/admin` 提升额度后直接继续使用即可。
2. **macOS 已勾选权限但无法抓屏或控制键鼠？**
   修改「屏幕录制」或「辅助功能」权限后必须彻底退出并重开终端/应用（`Cmd+Q` 后重开）；更换终端软件需重新勾选。
3. **嘈杂环境下免手语音容易误触发？**
   推荐右键灵动岛开启 **按键说话（PTT）** 实现 100% 防误触；若偏好免手，可将降噪切为 **`office`** 档，或在 `.env` 配置 `LITEDIVE_VAD_ONNX_PATH=/path/to/silero_vad.onnx` 并安装 `onnxruntime` 开启 2MB 神经 VAD。
4. **云算力平台关机重启后外网地址变更？**
   只需更新客户端的 `LITEDIVE_LOCAL_URL`；原有 `LITEDIVE_API_KEY` 以及服务端 `server/data/litedive_admin.db` 内的所有用户数据、配额与消耗历史全部完整保留。

---

## 八、开源协议

本项目基于 **[MIT License](LICENSE)** 开源，可自由使用、修改与二次分发。第三方组件（如 `PySide6`、`SGLang`、`Qwen` 系列权重等）分别遵循其各自开源协议。
