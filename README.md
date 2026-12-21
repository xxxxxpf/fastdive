# FastDive

FastDive 是一个面向 macOS 与 Windows 的**超低延迟全双工语音桌面操控引擎**，采用「**快眼主脑 + 慢脑流式写作/代码协处理器**」双脑架构：
- **快眼实时主脑**：基于阿里云百炼 `qwen3.8-omni-flash-realtime` 实时多模态 WebSocket 协议，端到端完成全双工听觉理解、屏幕视觉感知与键鼠实时操控；
- **慢脑内容协处理器**：无缝复用同一百炼空间调用 `deepseek-v4.1-flash-1214`，在需要写长文、写代码或总结屏幕内容时后台流式生成，并与桌面窗口切换并行衔接，流式写入编辑器、直接落盘或流式朗读给用户。

整体坚持**100% 纯视觉 + 通用操作系统键鼠操控**（不绑定任何特定软件私有插件/API），核心仅 14 个轻量 Python 模块，跨平台开箱即用。

---

## 一、项目介绍与核心功能

### 1. 核心特性

- **全双工纯端到端语音交互（`voice` 默认模式）**
  - 单模型端到端聆听与推理，默认不挂载额外旁路云端 ASR（按需可通过 `--transcript` 开启只读字幕日志用于排错）。
  - 支持服务端 VAD 断句、随时开口 `<50ms` 语音打断、**零费用本地系统原生语音播报**（`LocalSpeaker`，默认，macOS `say` / Windows 常驻 SAPI）与可选百炼云端语音（`--tts cloud`）及回声屏蔽。
  - **四档本地降噪防误触**（`关 / 安静 / 标准 / 办公`）：零依赖 `100Hz` 高通滤波 + 自适应噪底门控 + 起始防抖（自动过滤键盘敲击、碰桌等 20ms 瞬时脉冲），配合语义级 `ignore` 静默忽略旁人闲聊与可选**按键说话（`--ptt`）**，大幅降低杂音误触发和云端 Token 消耗。
- **流式逐行 DSL 并发执行与双脑协作**
  - 模型以极简行式 DSL 输出指令（`c` 单击、`dc` 双击、`rc` 右键、`m` 悬停、`d` 平滑插值拖拽、`s` 滚动、`z` 3× 放大、`scr` 切屏、`t` 输入、`p` 剪贴板直贴、`k` 快捷键、`o` 打开应用/网址、`w` 等待、`llm`/`flush`/`read` 双脑协作、`confirm` 确认、`done`/`ignore`/`ask`/`stop` 终结），每收到一个换行符即刻并发执行，支持单轮确定性多步连招、3 周期循环守卫与异常熔断。
  - **`llm [text|code|screen|think] "要求"`**：`0ms` 后台非阻塞启动 DeepSeek 流式生成；`screen` 模式或提及屏幕内容时自动附带 `1024px` 截图看屏起草，主脑可在生成期间并行打开软件或定位光标。
  - **`flush` / `flush "路径"`**：面向编辑器按段落实时流式粘贴（带前台窗口焦点变更保护，代码模式自动去围栏整块粘贴防缩进错乱）；指定路径时直接 UTF-8 安全落盘，拦截系统目录与 `.env`/`.ssh` 等敏感路径，覆盖已有非空文件自动触发确认闸门。
  - **`read` / `read "内容"`**：用于总结网页/讲解内容等只读场景，将 DeepSeek 内容按自然短句流式朗读，绝不往只读页面乱贴文字。
- **ChangeGate 视觉门控 + 统一局部坐标系精瞄**
  - **ChangeGate**：动作执行后以 `25Hz` 轻量 `96×60` 灰度缩略图监测画面变化，稳定后仅编码一次 JPEG 推送，静止时零推帧，视频/动效页面支持早退防卡顿；`speech_started` 时支持 `<6s` 静态画面复用免重复传图。
  - **右边缘无遮挡刻度 + 红十字回显 + 统一 ROI 反投影**：全局 `0..1000` 网格 Y 轴数字对齐最右侧避免遮挡行号/侧边栏；所有局部放大视图（手动 `z` / `[WindowZoom]` / `[AutoZoom]` / `[PopupZoom]`）均在裁切区域内重绘精细 `0..1000` 刻度并精确反投影回全局屏幕坐标。
  - **Auto-Zoom 与 Delta 弹窗自动放大（`[PopupZoom]`）**：点击未命中或仅引起 `≤ 1.2%` 微小变化（如 Excel 切单元格、小控件）时自动 3× 精瞄放大；点击弹出紧凑下拉菜单/右键菜单/浮层时，自动检测变化包围盒并裁切放大至 `1024px` 高清视图。
  - **Active-Window Zoom（`[WindowZoom]`）**：焦点处于中小型弹窗或对话框时，自动按原生分辨率裁切并放大至 `1024px`。
- **多显示器自动跟随与显式切屏**
  - 说话、按键或恢复接管时自动跟随光标/前台窗口所在显示器，始终保持单屏 `1024px` 清晰度；也支持语音切屏（`scr 1 / 2 / next / left / right`）、右键控制中心实时切换或 `--monitor N` 锁定指定屏幕。
- **跨平台统一 PySide6 灵动岛 HUD、视觉反馈与右键控制中心**
  - macOS 与 Windows 统一使用轻量 `PySide6-Essentials` 独立子进程渲染（`398×46` Retina 抗锯齿胶囊），支持跨 macOS 原生全屏 Space 悬浮且不抢占当前应用焦点，对截屏自动隐身（macOS `NSWindowSharingNone` / Windows `WDA_EXCLUDEFROMCAPTURE`），支持鼠标自由拖拽并持久化记忆位置（`.local/prefs.json`）。
  - **实时真音频波形**：左侧 3 条波形柱由降噪后真实麦克风 RMS 音量实时驱动，静音/暂停/隐私保护/休眠态自动归平。
  - **操作可视化反馈**：普通点击/拖拽在目标落点弹出 `220ms` 轻量青绿色波纹（Click Ripple）；高危待确认态在灵动岛底部展示 15 秒倒计时进度条，并在目标坐标叠加呼吸琥珀色光环（Target Halo）。
  - **右键控制中心**：右键点击灵动岛即可零重启实时切换按键说话（PTT）、语音播报模式（本地零费/云端/关闭）、4 档降噪防误触、隐私护盾与**自定义隐私避让词**、抢鼠标自动让权、高危物理确认、活跃显示器、手动休眠/唤醒、环境体检与位置复位，并实时展示今日预估花费。
- **三重人机协同安全护盾**
  - **不可逆操作物理确认闸门**：删除文件、清空废纸篓、覆盖已有文件、发送邮件/消息、付款/提交等动作先悬停目标并挂起 15 秒（超时自动取消）；语音模式下**仅接受物理确认**（点击 `✓`/`✗` 或 `Ctrl+Shift+Y` / `Ctrl+Shift+X`），批准前自动校验 TOCTOU 画面偏移（`≥ 8%` 拒执行）并还原原窗口焦点。
  - **抢鼠标自动让权**：AI 操控期间若用户主动移动物理鼠标（默认位移 `≥ 90px`），立即中止当前推理与动作队列并让出控制权。
  - **隐私护盾（Privacy Shield）**：自动识别密码管理器、系统授权框、浏览器无痕/隐私窗口、网银/支付页及用户自定义避让词，自动暂停抓屏、麦克风上传与 AI 动作并进入紫色「隐私保护」态；切离敏感窗口后自动恢复。
- **启动 1 秒环境体检、空闲自动休眠、0ms 热切与费用统计**
  - 启动前自动静默体检 API 凭证、屏幕录制、辅助功能、麦克风与本地语音；缺失关键项时弹出图形化引导窗口（支持界面内直接填写保存 `.env` 与一键直达系统隐私设置）。
  - 默认连续 `300s` 无指令自动休眠断开云端 WebSocket（零费用零推帧），点击 `▶` / 热键 / PTT 键瞬间唤醒重连；长会话每 `18` 帧或 `180s` 自动后台预热 `0ms` 热切，连续 `ignore` 早期收口；自动记录各模型 Token 用量并估算近似人民币花费（`.local/usage.jsonl`）。

### 2. 核心代码结构

```text
fastdive/
├── fastdive/
│   ├── __init__.py   # 包公共导出接口
│   ├── cli.py        # 命令行入口（voice / probe / usage / doctor）、麦克风采集与四档降噪滤波、日志落盘
│   ├── config.py     # 环境变量、.env 与本地偏好加载、百炼 Realtime 与 LLM 端点构建
│   ├── wire.py       # 百炼 Realtime WebSocket 协议封装、原子提交与内容审核软处理
│   ├── engine.py     # 核心全双工语音调度引擎（双脑衔接、确认闸门、Auto/PopupZoom、让权、隐私护盾、热切休眠）
│   ├── dsl.py        # 流式行式 DSL 解析器、安全与路径/命令注入校验、用户否定识别
│   ├── llm.py        # 零依赖 OpenAI-SSE 流式慢脑协处理器（DeepSeek-V4.1-Flash-1214）
│   ├── screen.py     # 跨平台抓屏、局部/全局坐标映射、ChangeGate、Delta 弹窗放大、多屏跟随、隐私窗口检测
│   ├── actuator.py   # macOS (CoreGraphics/AppKit) 与 Windows (Win32) 原生键鼠、平滑拖拽、滚动与焦点控制
│   ├── speaker.py    # 跨平台本地原生语音播报（默认，零费用）与可选百炼云端播报、长文分句朗读与 <1ms 打断
│   ├── hud.py        # 统一 PySide6 灵动岛胶囊、右键控制中心、真波形、点击波纹/确认光环、全局热键与 PTT
│   ├── doctor.py     # 启动 1 秒环境体检与图形化配置/权限引导弹窗
│   ├── prefs.py      # 本地持久化偏好（.local/prefs.json：灵动岛位置、降噪档位、自定义避让词）与 .env 安全写入
│   └── usage.py      # 线程安全本地 JSONL Token 用量统计、人民币费用估算与报表格式化
└── requirements.txt  # Python 依赖清单（仅 6 个核心依赖）
```

---

## 二、环境搭建与启动方式

### 1. 基础环境要求

- **操作系统**：macOS（Apple Silicon / Intel）或 Windows 10 / 11
- **Python 版本**：**Python 3.10 及以上**（推荐 Python 3.11；不支持 3.8 / 3.9）

### 2. 安装依赖

```bash
git clone https://github.com/xxxxxpf/fastdive.git
cd fastdive

# 建议使用 conda 或 venv 创建独立环境（以 conda 为例）
conda create -n fastdive python=3.11 -y
conda activate fastdive

pip install -r requirements.txt
```

> 仅依赖 `websockets`、`mss`、`opencv-python-headless`、`numpy`、`sounddevice`、`PySide6-Essentials`（macOS 与 Windows 统一使用 PySide6 渲染灵动岛，无需安装 `pywin32` 或 `pyobjc`）。

### 3. 配置环境变量（`.env`）

在仓库根目录创建 `.env` 文件（已在 `.gitignore` 中忽略，**请勿提交到仓库**），填入百炼凭证（也可直接运行 `python -m fastdive.cli doctor` 在图形窗口中填写保存）：

```ini
DASHSCOPE_API_KEY=sk-你的百炼APIKey
DASHSCOPE_WORKSPACE_ID=你的百炼北京业务空间ID

# 以下均为可选项（不填则使用默认值）
# DASHSCOPE_REALTIME_URL=wss://...          # 自定义完整 Realtime WebSocket 地址
# DASHSCOPE_REALTIME_MODEL=qwen3.8-omni-flash-realtime
# FASTDIVE_VAD_TYPE=server_vad              # server_vad（默认）或 semantic_vad
# FASTDIVE_TTS=local                        # local（默认，系统原生零费用）或 cloud（百炼云端语音）
# FASTDIVE_VOICE=                           # 播报音色名（本地如 Tingting，云端留空用默认）
# FASTDIVE_VIDEO_COMPACT=                   # 可选 none / normal
# FASTDIVE_PTT=0                            # 设为 1 默认开启按键说话
# FASTDIVE_TRANSCRIPT=0                     # 设为 1 开启旁路云端 ASR 调试字幕（默认关闭）
# FASTDIVE_NOISE_GATE=1                     # 设为 0 关闭本地高通滤波与噪底门控
# FASTDIVE_NOISE_PROFILE=standard           # 降噪防误触档位：off / quiet / standard（默认）/ office
# FASTDIVE_MOUSE_TAKEOVER=1                 # 设为 0 关闭抢鼠标自动让权
# FASTDIVE_MOUSE_TAKEOVER_PX=90             # 触发抢鼠标让权的位移阈值（逻辑像素，默认 90）
# FASTDIVE_PRIVACY_SHIELD=1                 # 设为 0 关闭敏感窗口隐私护盾
# FASTDIVE_PRIVACY_KEYWORDS=                # 额外自定义隐私避让词（逗号分隔，也可在灵动岛右键菜单可视化编辑）
# FASTDIVE_IDLE_SLEEP_SECONDS=300           # 连续无指令自动休眠秒数（默认 300，设为 0 关闭）

# DeepSeek 慢脑协处理器（默认复用上方百炼 API Key 与同一业务空间，无需额外配置）
# FASTDIVE_LLM_ENABLED=1                    # 设为 0 关闭双脑写作/写代码
# FASTDIVE_LLM_MODEL=deepseek-v4.1-flash-1214
# FASTDIVE_LLM_API_KEY=                     # 如需独立 Key 可单独指定
# FASTDIVE_LLM_BASE_URL=                    # 如需自定义 OpenAI 兼容接口地址
```

### 4. 系统权限配置

- **macOS**（必须在「系统设置 → 隐私与安全性」中为你运行命令的终端 App 如 Terminal / iTerm / VS Code 授权，授权后重启终端）：
  1. **屏幕录制**（用于实时抓屏）
  2. **辅助功能**（用于发送鼠标点击、滚动、键盘输入及全局热键/按键说话）
  3. **麦克风**（语音交互必需）
  - *音频提示*：部分 3.5mm 有线耳机存在模拟地线串音导致视频人声串入麦克风；如遇此现象，可在 macOS 声音设置中将「输入」设为内置麦克风、「输出」保持耳机，或右键灵动岛切到「办公」降噪档位 / 开启「按键说话」。
- **Windows**：
  1. 确保系统「隐私与安全性 → 麦克风」允许桌面应用访问。
  2. 如需操控管理员权限软件，请以管理员身份运行终端启动 FastDive。

### 5. 启动方式

#### ① 环境体检与连通性探针（首次搭建强烈建议先跑）

一键检查凭证、系统权限、麦克风与本地语音，并验证截屏耗时、WebSocket 握手和首字推理延迟（TTFT）：

```bash
python -m fastdive.cli doctor
python -m fastdive.cli probe
```

#### ② 全双工语音模式（默认模式，主力使用方式）

统一使用以下命令启动（开启旁路字幕日志以便日志中记录每句语音输入，方便问题反馈与定位）：

```bash
python -m fastdive.cli voice --transcript
```

语音模式快捷键与灵动岛 HUD 操作：

| 热键 | 灵动岛交互 | 作用 |
| :--- | :--- | :--- |
| `Ctrl + Shift + M` | 麦克风图标 | 静音 / 取消静音（休眠态可直接唤醒） |
| `Ctrl + Shift + X` | 停止 `■` / 播放 `▶` | 急停（用户接手）/ 恢复继续 / 唤醒休眠；处于「待确认」态时为**取消动作** |
| `Ctrl + Shift + Y` | 绿色 `✓`（待确认时出现） | 确认执行高危/不可逆动作（待确认时左侧 `✓` 确认，右侧 `✗` 取消） |
| 按住 `右 Option`（Mac）/ `右 Alt`（Win）或 `Ctrl + Shift + Space` | — | 开启按键说话（PTT）时按住收音、松开发送 |
| — | **左键拖拽胶囊** | 自由移动灵动岛位置并自动记住 |
| — | **右键点击胶囊** | 打开控制中心（实时开关 PTT / TTS / 4 档降噪 / 隐私护盾与避让词 / 抢鼠标让权 / 切屏 / 休眠 / 体检 / 查看今日花费） |
| — | 最右侧 `×` 图标 | 退出 FastDive |

#### ③ 查看本地 API Token 用量与费用估算

每次语音会话结束后会自动在日志末尾打印本次 `[Usage]` 汇总与近似人民币花费，并累计写入 `.local/usage.jsonl`，随时可查看报表：

```bash
python -m fastdive.cli usage
# 指定查看最近 30 天
python -m fastdive.cli usage --days 30
```

#### ④ 常用命令行参数

| 参数 | 说明 |
| :--- | :--- |
| `--transcript` | 开启旁路云端 ASR 字幕日志（默认关闭，仅调试/排错打印 `[You]`，不拦截主脑） |
| `--ptt` | 开启按键说话（按住右 Option / 右 Alt 或 `Ctrl+Shift+Space` 说话，松开后自动提交） |
| `--tts {local,cloud}` | 语音播报后端：`local`（默认，系统原生零费用极速播报）或 `cloud`（百炼云端语音） |
| `--no-speak` | 关闭语音播报 |
| `--noise-profile {off,quiet,standard,office}` | 本地降噪防误触档位（默认 `standard`） |
| `--no-noise-gate` | 关闭本地 `100Hz` 高通滤波与噪底门控 |
| `--no-mouse-takeover` | 关闭抢鼠标自动让权机制 |
| `--no-privacy-shield` | 关闭敏感窗口隐私护盾自动避让 |
| `--idle-sleep N` | 连续无指令自动休眠秒数（默认 `300`，设为 `0` 关闭） |
| `--skip-doctor` | 跳过启动前环境体检弹窗 |
| `--dry-run` | 仅推理与打印动作，不实际发送键鼠事件 |
| `--no-hud` | 关闭顶置灵动岛悬浮状态条与全局热键 |
| `--no-llm` | 关闭 DeepSeek 流式写作/写代码协处理器 |
| `--no-grid` | 关闭截图上的 `0..1000` 视觉坐标刻度网格 |
| `--monitor N` | 锁定指定显示器编号（`1`=主屏，`2`=副屏；默认自动跟随光标/活动窗口） |
| `--vad {server_vad,semantic_vad}` | 切换语音活动检测模式（默认 `server_vad`） |
| `--compact {none,normal}` | 设置百炼视频紧凑聚合模式 |
| `--days N` | `usage` 模式下展示最近天数（默认 `7`） |

> **日志与本地状态位置**：每次运行都会实时将带毫秒时间戳的完整日志写入根目录 `last_run.log`（**下次启动会覆盖**，复现到问题后请先保存或复制内容）；Token 用量累计在 `.local/usage.jsonl`，灵动岛位置与个人偏好保存在 `.local/prefs.json`。以上文件均已在 `.gitignore` 中忽略。

---

## 三、错误反馈规范

为了高效定位和同步问题，合作测试期间统一采用 **「一个错误 = 一个独立 Markdown 文件」** 的反馈方式：

- **文件命名建议**：`YYYYMMDD_<平台>_<简短现象>.md`
  - 示例：`20261221_win_scroll_too_fast.md`、`20261221_mac_excel_wrong_row.md`
- **提交/同步要求**：
  1. 一次反馈只聚焦**一个核心问题**，避免把多个不相关现象混在同一个文档里。
  2. 必须附带**该错误对应那次完整运行的 `last_run.log`**（从 `[Start]` 到结束/退出，**不要只截取报错的最后几行**；排错时统一使用 `python -m fastdive.cli voice --transcript` 启动，方便日志里对照你说了什么）。
  3. 粘贴日志前确认不包含任何真实 API Key（正常日志本身不打印 Key，如额外附带配置请先脱敏）。

### 标准错误反馈模板（直接复制填写）

````markdown
# [简明问题标题，例如：Windows Excel 复制多行偏移一行]

## 1. 错误描述

- **发生时间**：YYYY-MM-DD HH:MM
- **运行环境**：
  - 操作系统：macOS xx.x / Windows 11 23H2
  - 屏幕与缩放：例如 2560×1600，缩放 150%（单屏 / 双屏）
  - Python 版本：例如 3.11.x
  - 启动命令：`python -m fastdive.cli voice --transcript`（如有额外参数请写全）
- **复现频率**：必现 / 偶现（约 X/Y 次）
- **目标应用与场景**：例如 Safari 浏览器 / Excel / VS Code / 微信
- **复现步骤 / 说出的指令**：
  1. ...
  2. ...
- **预期行为**：
  （应当发生什么）
- **实际现象**：
  （实际发生了什么，如有关键时间点可在日志中标注）

## 2. 推荐修改

- **怀疑涉及模块**：例如 `fastdive/actuator.py` / `fastdive/engine.py`（不确定可写「待排查」）
- **原因推测 / 建议改法**：
  - ...
  - ...

## 3. 完整运行日志（last_run.log）

```log
[在这里粘贴触发该错误的当次完整 last_run.log，从 [Start] 到运行结束]
```
````
