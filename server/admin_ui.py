"""Self-contained, zero-CDN Admin Monitoring & API Key Management Dashboard for LiteDive Gateway (/admin)."""

from __future__ import annotations

_ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>LiteDive Admin · 服务监控与配额控制台</title>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 256 256'%3E%3Cdefs%3E%3ClinearGradient id='bg' x1='20' y1='12' x2='236' y2='244' gradientUnits='userSpaceOnUse'%3E%3Cstop offset='0%25' stop-color='%23152038'/%3E%3Cstop offset='100%25' stop-color='%23080D1A'/%3E%3C/linearGradient%3E%3ClinearGradient id='m' x1='56' y1='62' x2='206' y2='194' gradientUnits='userSpaceOnUse'%3E%3Cstop offset='0%25' stop-color='%2338BDF8'/%3E%3Cstop offset='100%25' stop-color='%2334D399'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect x='8' y='8' width='240' height='240' rx='56' fill='url(%23bg)'/%3E%3Cg fill='url(%23m)'%3E%3Cpath d='M80 62H106L84 168H122L116.6 194H52.6Z'/%3E%3Cpath d='M120 62H140A66 66 0 0 1 140 194H130.6L136 168H140A40 40 0 0 0 140 88H114.6Z'/%3E%3Ccircle cx='134' cy='128' r='15.5'/%3E%3C/g%3E%3C/svg%3E" />
  <style>
    :root {
      --bg: #070b14;
      --bg-card: rgba(15, 23, 42, 0.84);
      --bg-solid: #0f172a;
      --bg-sub: rgba(30, 41, 59, 0.55);
      --border: rgba(148, 163, 184, 0.16);
      --border-hi: rgba(56, 189, 248, 0.42);
      --text: #eef2ff;
      --muted: #94a3b8;
      --dim: #64748b;
      --cyan: #38bdf8;
      --mint: #34d399;
      --purple: #a78bfa;
      --amber: #fbbf24;
      --rose: #f87171;
      --blue: #60a5fa;
      --shadow: 0 16px 40px rgba(0,0,0,0.42);
      --mono: ui-monospace, "SF Mono", Menlo, Monaco, Consolas, monospace;
      --sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", "Segoe UI", sans-serif;
    }
    [data-theme="light"] {
      --bg: #f1f5f9;
      --bg-card: rgba(255, 255, 255, 0.94);
      --bg-solid: #ffffff;
      --bg-sub: rgba(241, 245, 249, 0.9);
      --border: rgba(15, 23, 42, 0.10);
      --border-hi: rgba(2, 132, 199, 0.40);
      --text: #0f172a;
      --muted: #475569;
      --dim: #64748b;
      --cyan: #0284c7;
      --mint: #059669;
      --purple: #7c3aed;
      --amber: #d97706;
      --rose: #dc2626;
      --blue: #2563eb;
      --shadow: 0 10px 28px rgba(15,23,42,0.08);
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: var(--sans);
      background:
        radial-gradient(880px 440px at 10% -8%, rgba(56,189,248,0.12), transparent 60%),
        radial-gradient(760px 420px at 90% 0%, rgba(52,211,153,0.10), transparent 55%),
        var(--bg);
      color: var(--text);
      min-height: 100vh;
      line-height: 1.5;
    }
    .topbar {
      position: sticky; top: 0; z-index: 50;
      backdrop-filter: blur(14px);
      background: color-mix(in srgb, var(--bg) 85%, transparent);
      border-bottom: 1px solid var(--border);
    }
    .topbar-inner {
      max-width: 1420px; margin: 0 auto; padding: 11px 22px;
      display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 800; font-size: 16px; }
    .brand svg { width: 30px; height: 30px; flex-shrink: 0; }
    .brand-sub { font-size: 11.5px; color: var(--muted); font-weight: 500; }
    .status-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .pill-dot {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: var(--bg-sub); border: 1px solid var(--border); color: var(--muted);
    }
    .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--dim); }
    .dot.ok { background: var(--mint); box-shadow: 0 0 8px var(--mint); }
    .dot.err { background: var(--rose); box-shadow: 0 0 8px var(--rose); }

    .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .seg {
      display: inline-flex; background: var(--bg-sub); border: 1px solid var(--border);
      border-radius: 9px; padding: 2px; gap: 2px;
    }
    .seg button {
      border: none; background: transparent; color: var(--muted);
      padding: 5px 10px; border-radius: 7px; font-size: 12px; font-weight: 600; cursor: pointer;
    }
    .seg button.active { background: var(--cyan); color: #041018; }
    select, input[type="text"], input[type="number"], input[type="password"] {
      background: var(--bg-solid); color: var(--text); border: 1px solid var(--border);
      border-radius: 9px; padding: 6px 10px; font-size: 12.5px; font-family: inherit; outline: none;
    }
    select:focus, input:focus { border-color: var(--cyan); }
    .btn {
      border: 1px solid var(--border); background: var(--bg-card); color: var(--text);
      padding: 6px 12px; border-radius: 9px; font-size: 12.5px; font-weight: 600;
      cursor: pointer; transition: all .15s ease; display: inline-flex; align-items: center; gap: 5px;
    }
    .btn:hover { border-color: var(--border-hi); transform: translateY(-1px); }
    .btn-primary {
      background: linear-gradient(135deg, #0ea5e9, #10b981); border-color: transparent; color: #041018; font-weight: 700;
    }
    .btn-primary:hover { filter: brightness(1.08); }
    .btn-sm { padding: 3px 8px; font-size: 11.5px; border-radius: 7px; }
    .btn-danger { border-color: rgba(248,113,113,0.4); color: var(--rose); }
    .btn-danger:hover { background: rgba(248,113,113,0.14); }
    .btn-mint { border-color: rgba(52,211,153,0.45); color: var(--mint); }
    .btn-mint:hover { background: rgba(52,211,153,0.14); }

    .wrap { max-width: 1420px; margin: 0 auto; padding: 20px 22px 48px; }

    /* KPI Strip */
    .kpi-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-bottom: 18px; }
    .kpi {
      background: var(--bg-card); border: 1px solid var(--border); border-radius: 15px;
      padding: 16px 18px; box-shadow: var(--shadow); position: relative; overflow: hidden;
    }
    .kpi::before {
      content: ""; position: absolute; inset: 0 0 auto 0; height: 2px;
      background: linear-gradient(90deg, var(--cyan), var(--mint)); opacity: .65;
    }
    .kpi-head { display: flex; justify-content: space-between; align-items: center; font-size: 12px; color: var(--muted); font-weight: 600; }
    .kpi-val { font-size: 26px; font-weight: 800; font-family: var(--mono); margin: 6px 0 4px; letter-spacing: -0.02em; }
    .kpi-sub { font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .c-cyan { color: var(--cyan); }
    .c-mint { color: var(--mint); }
    .c-purple { color: var(--purple); }
    .c-amber { color: var(--amber); }
    .c-rose { color: var(--rose); }

    .bar-track { height: 7px; border-radius: 99px; background: rgba(148,163,184,0.16); overflow: hidden; margin-top: 6px; }
    .bar-fill { height: 100%; border-radius: 99px; background: linear-gradient(90deg, var(--cyan), var(--mint)); transition: width .3s ease; }
    .bar-fill.warn { background: linear-gradient(90deg, #f59e0b, #fbbf24); }
    .bar-fill.danger { background: linear-gradient(90deg, #ef4444, #f87171); }

    /* Panels */
    .grid-2 { display: grid; grid-template-columns: 1.55fr 1fr; gap: 16px; margin-bottom: 16px; }
    .grid-2-eq { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }
    .card {
      background: var(--bg-card); border: 1px solid var(--border); border-radius: 16px;
      padding: 18px 20px; box-shadow: var(--shadow); margin-bottom: 16px;
    }
    .grid-2 .card, .grid-2-eq .card { margin-bottom: 0; }
    .card-head {
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      margin-bottom: 14px; flex-wrap: wrap;
    }
    .card-title { font-size: 15px; font-weight: 750; display: flex; align-items: center; gap: 8px; }
    .card-desc { font-size: 12px; color: var(--muted); }

    /* Charts */
    .chart-wrap { position: relative; width: 100%; }
    .chart-svg { width: 100%; height: auto; display: block; }
    .legend { display: flex; gap: 14px; flex-wrap: wrap; font-size: 11.5px; color: var(--muted); margin-bottom: 8px; }
    .legend-i { display: inline-flex; align-items: center; gap: 6px; }
    .swatch { width: 10px; height: 10px; border-radius: 3px; }
    .tip {
      position: absolute; pointer-events: none; z-index: 30; opacity: 0;
      background: rgba(7,11,20,0.96); color: #f8fafc; border: 1px solid rgba(56,189,248,0.45);
      border-radius: 10px; padding: 9px 12px; font-size: 11.5px; font-family: var(--mono);
      line-height: 1.55; white-space: nowrap; box-shadow: 0 12px 30px rgba(0,0,0,0.5);
      transform: translate(-50%, -108%); transition: opacity .1s ease;
    }

    /* Tables */
    .tbl-wrap { overflow-x: auto; border: 1px solid var(--border); border-radius: 12px; }
    table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
    th, td { padding: 10px 12px; text-align: left; border-bottom: 1px solid var(--border); white-space: nowrap; }
    th { background: var(--bg-sub); color: var(--muted); font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: rgba(56,189,248,0.04); }
    .mono { font-family: var(--mono); }
    .badge {
      display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px;
      font-size: 11px; font-weight: 700;
    }
    .b-green { background: rgba(52,211,153,0.16); color: var(--mint); }
    .b-blue { background: rgba(56,189,248,0.16); color: var(--cyan); }
    .b-purple { background: rgba(167,139,250,0.18); color: var(--purple); }
    .b-amber { background: rgba(251,191,36,0.18); color: var(--amber); }
    .b-rose { background: rgba(248,113,113,0.18); color: var(--rose); }
    .b-gray { background: rgba(148,163,184,0.16); color: var(--muted); }

    .rank-list { display: grid; gap: 11px; }
    .rank-item { display: grid; gap: 4px; }
    .rank-top { display: flex; justify-content: space-between; font-size: 12.5px; }

    /* Donut Layout */
    .donut-grid { display: grid; grid-template-columns: 170px 1fr; gap: 18px; align-items: center; }
    .donut-legend { display: grid; gap: 9px; font-size: 12.5px; }
    .donut-row { display: flex; justify-content: space-between; align-items: center; gap: 10px; }

    /* Modal & Login Overlay */
    .overlay {
      position: fixed; inset: 0; z-index: 200;
      background: rgba(4, 7, 15, 0.80); backdrop-filter: blur(10px);
      display: none; place-items: center; padding: 20px;
    }
    .overlay.show { display: grid; }
    .modal {
      width: 100%; max-width: 480px; background: var(--bg-solid); border: 1px solid var(--border-hi);
      border-radius: 18px; padding: 24px; box-shadow: 0 24px 60px rgba(0,0,0,0.6);
    }
    .modal-wide {
      max-width: 980px; max-height: 88vh; display: flex; flex-direction: column;
    }
    .hist-stats {
      display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 12px;
    }
    .hist-stat {
      background: var(--bg-sub); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px;
    }
    .hist-stat .lbl { font-size: 11px; color: var(--muted); }
    .hist-stat .val { font-size: 16px; font-weight: 800; font-family: var(--mono); margin-top: 2px; }
    .hist-scroll { overflow: auto; flex: 1; min-height: 220px; border: 1px solid var(--border); border-radius: 12px; }
    .pager {
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      margin-top: 12px; font-size: 12px; color: var(--muted); flex-wrap: wrap;
    }
    @media (max-width: 720px) {
      .hist-stats { grid-template-columns: repeat(2, 1fr); }
    }
    .modal h3 { font-size: 17px; margin-bottom: 6px; }
    .modal p.sub { font-size: 12.5px; color: var(--muted); margin-bottom: 16px; }
    .field { display: grid; gap: 5px; margin-bottom: 12px; }
    .field label { font-size: 12px; color: var(--muted); font-weight: 600; }
    .field input { width: 100%; padding: 8px 11px; font-size: 13px; }
    .presets { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 4px; }
    .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 18px; }
    .code-box {
      background: rgba(2,6,23,0.85); color: #6ee7b7; border: 1px solid var(--border);
      border-radius: 10px; padding: 11px 12px; font-family: var(--mono); font-size: 12px;
      word-break: break-all; margin: 10px 0; user-select: all;
    }
    .toast-bar {
      position: fixed; right: 20px; bottom: 20px; z-index: 300;
      background: #0b1120; color: #f8fafc; border: 1px solid var(--cyan);
      padding: 10px 16px; border-radius: 11px; font-size: 13px; font-weight: 600;
      box-shadow: 0 12px 32px rgba(0,0,0,0.45); opacity: 0; pointer-events: none;
      transition: opacity .2s ease, transform .2s ease; transform: translateY(10px);
    }
    .toast-bar.show { opacity: 1; transform: translateY(0); }

    @media (max-width: 1120px) {
      .kpi-grid { grid-template-columns: repeat(2, 1fr); }
      .grid-2, .grid-2-eq { grid-template-columns: 1fr; }
    }
    @media (max-width: 640px) {
      .kpi-grid { grid-template-columns: 1fr; }
      .donut-grid { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <svg viewBox="0 0 256 256" fill="none" xmlns="http://www.w3.org/2000/svg">
          <defs>
            <linearGradient id="lb" x1="20" y1="12" x2="236" y2="244" gradientUnits="userSpaceOnUse">
              <stop offset="0%" stop-color="#152038"/><stop offset="100%" stop-color="#080D1A"/>
            </linearGradient>
            <linearGradient id="lm" x1="56" y1="62" x2="206" y2="194" gradientUnits="userSpaceOnUse">
              <stop offset="0%" stop-color="#38BDF8"/><stop offset="100%" stop-color="#34D399"/>
            </linearGradient>
          </defs>
          <rect x="8" y="8" width="240" height="240" rx="56" fill="url(#lb)" stroke="#38BDF8" stroke-opacity="0.35" stroke-width="5"/>
          <g fill="url(#lm)">
            <path d="M80 62H106L84 168H122L116.6 194H52.6Z"/>
            <path d="M120 62H140A66 66 0 0 1 140 194H130.6L136 168H140A40 40 0 0 0 140 88H114.6Z"/>
            <circle cx="134" cy="128" r="15.5"/>
          </g>
        </svg>
        <div>
          <div>LiteDive Admin</div>
          <div class="brand-sub" id="uptimeLbl">服务端监控与配额中心</div>
        </div>
      </div>

      <div class="status-bar">
        <span class="pill-dot"><span class="dot" id="dotGw"></span>Gateway :6006</span>
        <span class="pill-dot"><span class="dot" id="dotQ4"></span>Qwen4 :30000</span>
        <span class="pill-dot"><span class="dot" id="dotAsr"></span>ASR 1.7B :30001</span>
        <span class="pill-dot" id="authBadge">鉴权检查中</span>
      </div>

      <div class="controls">
        <div class="seg" id="rangeSeg">
          <button data-r="1h">1小时</button>
          <button data-r="24h" class="active">24小时</button>
          <button data-r="7d">7天</button>
          <button data-r="30d">30天</button>
        </div>
        <select id="userFilter"><option value="">全部用户</option></select>
        <button class="btn" id="autoBtn">自动刷新: 开</button>
        <button class="btn" id="refreshBtn">刷新</button>
        <button class="btn btn-primary" id="newKeyBtn">+ 发放 API Key</button>
        <button class="btn" id="themeBtn">浅色</button>
        <button class="btn" id="logoutBtn">退出</button>
      </div>
    </div>
  </header>

  <main class="wrap">
    <!-- 8 Live KPI Cards -->
    <section class="kpi-grid">
      <div class="kpi">
        <div class="kpi-head"><span>当前活跃会话</span><span class="badge b-green" id="kpiLiveTag">实时</span></div>
        <div class="kpi-val c-mint" id="kActive">0</div>
        <div class="kpi-sub"><span>慢脑并发中: <strong id="kSlow">0</strong></span><span id="kKeysStat">Key: 0 正常</span></div>
      </div>
      <div class="kpi">
        <div class="kpi-head"><span>服务器累计总 Token</span><span class="mono" style="font-size:11px" id="kReqsAll">0 次调用</span></div>
        <div class="kpi-val c-cyan" id="kTotalTok">0</div>
        <div class="kpi-sub"><span id="kInOut">输入 0 / 输出 0</span></div>
      </div>
      <div class="kpi">
        <div class="kpi-head"><span>今日 Token 消耗</span><span class="mono" style="font-size:11px" id="kReqsToday">今日 0 次</span></div>
        <div class="kpi-val c-purple" id="kTodayTok">0</div>
        <div class="kpi-sub"><span id="kTodaySplit">输入 0 / 输出 0</span></div>
      </div>
      <div class="kpi">
        <div class="kpi-head"><span>RadixCache 缓存命中率</span><span class="badge b-blue">O(1) 前缀树</span></div>
        <div class="kpi-val c-mint" id="kCachePct">0%</div>
        <div class="kpi-sub"><span id="kCachedTok">累计复用 0 tokens</span></div>
      </div>
      <div class="kpi">
        <div class="kpi-head"><span>视觉快脑平均 TTFT</span><span class="mono" style="font-size:11px">首字延迟</span></div>
        <div class="kpi-val c-cyan" id="kTtft">0 ms</div>
        <div class="kpi-sub"><span>平均生成速度: <strong id="kTps">0 tok/s</strong></span></div>
      </div>
      <div class="kpi">
        <div class="kpi-head"><span>语音识别平均 ASR</span><span class="mono" style="font-size:11px">Qwen3-ASR-1.7B</span></div>
        <div class="kpi-val c-amber" id="kAsr">0 ms</div>
        <div class="kpi-sub"><span id="kOsMix">macOS 0 · Windows 0</span></div>
      </div>
      <div class="kpi">
        <div class="kpi-head"><span id="kGpuName">GPU 显存占用</span><span class="mono" style="font-size:11px" id="kGpuTemp">--°C</span></div>
        <div class="kpi-val c-purple" id="kGpuMem">-- / -- GiB</div>
        <div class="bar-track"><div class="bar-fill" id="kGpuMemBar" style="width:0%"></div></div>
      </div>
      <div class="kpi">
        <div class="kpi-head"><span>GPU 算力利用率 &amp; 功耗</span><span class="mono" style="font-size:11px" id="kGpuPwr">-- W</span></div>
        <div class="kpi-val c-mint" id="kGpuUtil">--%</div>
        <div class="bar-track"><div class="bar-fill" id="kGpuUtilBar" style="width:0%"></div></div>
      </div>
    </section>

    <!-- Row 1 Charts: Token Curve + User Quota Ranking -->
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">Token 消耗趋势曲线</div>
            <div class="card-desc" id="curveSubtitle">全服实时消耗走势（鼠标悬停查看精确数值）</div>
          </div>
          <div class="seg" id="curveModeSeg">
            <button data-m="total" class="active">全服总计 / 缓存</button>
            <button data-m="users">按用户分色曲线</button>
          </div>
        </div>
        <div class="legend" id="tokLegend"></div>
        <div class="chart-wrap">
          <svg id="tokChart" class="chart-svg" viewBox="0 0 860 270"></svg>
          <div class="tip" id="tokTip"></div>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">用户配额消耗排行</div>
            <div class="card-desc">实时显示已用额度百分比与剩余预警</div>
          </div>
        </div>
        <div class="rank-list" id="rankList"></div>
      </div>
    </div>

    <!-- Row 2 Charts: Latency & QPM + Kind Breakdown Donut -->
    <div class="grid-2-eq">
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">延迟与请求量监控（TTFT / ASR / 请求数）</div>
            <div class="card-desc">柱状为请求次数，折线为视觉 TTFT 与语音 ASR 延迟</div>
          </div>
        </div>
        <div class="legend">
          <span class="legend-i"><span class="swatch" style="background:#38bdf8"></span>请求数</span>
          <span class="legend-i"><span class="swatch" style="background:#a78bfa"></span>平均 TTFT (ms)</span>
          <span class="legend-i"><span class="swatch" style="background:#fbbf24"></span>平均 ASR (ms)</span>
        </div>
        <div class="chart-wrap">
          <svg id="latChart" class="chart-svg" viewBox="0 0 640 240"></svg>
          <div class="tip" id="latTip"></div>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">调用类型分布（视觉快脑 / 续步 / 慢脑 / 极速）</div>
            <div class="card-desc">当前时间范围内各类请求占比与 Token 贡献</div>
          </div>
        </div>
        <div class="donut-grid">
          <svg id="donutChart" viewBox="0 0 180 180" width="168" height="168"></svg>
          <div class="donut-legend" id="donutLegend"></div>
        </div>
      </div>
    </div>

    <!-- Live Online Sessions -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title">实时在线会话（Live Sessions）</div>
          <div class="card-desc">展示当前保持 WebSocket 连接的客户端，支持管理员一键断开</div>
        </div>
        <span class="badge b-green" id="liveCountBadge">0 个在线</span>
      </div>
      <div class="tbl-wrap">
        <table>
          <thead>
            <tr>
              <th>会话 ID</th>
              <th>用户 / Key</th>
              <th>系统</th>
              <th>当前状态</th>
              <th>当前前台应用</th>
              <th>已连时长</th>
              <th>本会话轮数</th>
              <th>本会话 Token</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="liveBody"></tbody>
        </table>
      </div>
    </section>

    <!-- API Key Management Table -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title">API Key 分发与 Token 额度管理</div>
          <div class="card-desc">支持生成新 Key、修改总额度、禁用/启用（即时生效）、查看单用户消耗历史与筛选曲线</div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <input type="text" id="keySearch" placeholder="搜索用户名 / Key / 备注..." style="width:210px" />
          <select id="keyStatusFilter">
            <option value="">全部状态</option>
            <option value="active">正常</option>
            <option value="exhausted">已超额</option>
            <option value="disabled">已禁用</option>
          </select>
          <button class="btn btn-primary" id="newKeyBtn2">+ 发放新 Key</button>
        </div>
      </div>
      <div class="tbl-wrap">
        <table>
          <thead>
            <tr>
              <th>用户名称 / 备注</th>
              <th>API Key</th>
              <th>Token 额度进度（已用 / 总额 / 剩余）</th>
              <th>今日消耗</th>
              <th>调用 / 在线</th>
              <th>状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="keysBody"></tbody>
        </table>
      </div>
    </section>

    <!-- Recent Audit Stream -->
    <section class="card">
      <div class="card-head">
        <div>
          <div class="card-title">最近调用流水（最新 60 条 · 仅统计指标，不留存对话与截图）</div>
          <div class="card-desc">实时审计每次视觉操控与慢脑写作的 Token 扣除与延迟表现</div>
        </div>
      </div>
      <div class="tbl-wrap">
        <table>
          <thead>
            <tr>
              <th>时间</th>
              <th>用户</th>
              <th>类型</th>
              <th>系统</th>
              <th>Prompt</th>
              <th>Output</th>
              <th>Cached</th>
              <th>总扣减</th>
              <th>ASR / TTFT / TPS</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody id="eventsBody"></tbody>
        </table>
      </div>
    </section>
  </main>

  <!-- Login Modal -->
  <div class="overlay" id="loginOverlay">
    <div class="modal">
      <h3>LiteDive 管理控制台登录</h3>
      <p class="sub">请输入服务端管理员令牌（<code>LITEDIVE_ADMIN_TOKEN</code>，默认位于服务器 <code>server/data/.admin_token</code>）。</p>
      <div class="field">
        <label>管理员令牌</label>
        <input type="password" id="loginTokenInput" placeholder="lda_..." />
      </div>
      <div id="loginErr" style="color:var(--rose);font-size:12px;min-height:18px"></div>
      <div class="modal-actions">
        <button class="btn btn-primary" id="loginSubmitBtn">登录看板</button>
      </div>
    </div>
  </div>

  <!-- Create Key Modal -->
  <div class="overlay" id="createModal">
    <div class="modal">
      <h3>发放新 API Key</h3>
      <p class="sub">为新用户或团队成员创建专属密钥与 Token 额度上限。</p>
      <div class="field">
        <label>用户 / 团队名称</label>
        <input type="text" id="cName" placeholder="例如：张三-Mac / 测试组A" />
      </div>
      <div class="field">
        <label>备注（可选）</label>
        <input type="text" id="cNote" placeholder="用途、部门或到期说明" />
      </div>
      <div class="field">
        <label>Token 总额度（填 0 表示不限额度）</label>
        <input type="number" id="cLimit" value="1000000" min="0" step="100000" />
        <div class="presets">
          <button class="btn btn-sm" type="button" onclick="setCLimit(100000)">10万</button>
          <button class="btn btn-sm" type="button" onclick="setCLimit(500000)">50万</button>
          <button class="btn btn-sm" type="button" onclick="setCLimit(1000000)">100万</button>
          <button class="btn btn-sm" type="button" onclick="setCLimit(5000000)">500万</button>
          <button class="btn btn-sm" type="button" onclick="setCLimit(10000000)">1000万</button>
          <button class="btn btn-sm" type="button" onclick="setCLimit(0)">不限额度</button>
        </div>
      </div>
      <div class="field">
        <label>单 Key 最大并发在线会话数（0 为不限）</label>
        <input type="number" id="cMaxSess" value="3" min="0" max="50" />
      </div>
      <div class="modal-actions">
        <button class="btn" onclick="closeModal('createModal')">取消</button>
        <button class="btn btn-primary" id="cSubmitBtn">立即生成</button>
      </div>
    </div>
  </div>

  <!-- Created Key Result Modal -->
  <div class="overlay" id="createdModal">
    <div class="modal">
      <h3>API Key 发放成功</h3>
      <p class="sub">将下方配置发给用户写入客户端 <code>.env</code> 文件即可直接连接：</p>
      <div class="code-box" id="createdEnvText"></div>
      <div class="modal-actions">
        <button class="btn btn-mint" id="copyCreatedKeyBtn">仅复制 API Key</button>
        <button class="btn btn-primary" id="copyCreatedEnvBtn">复制完整 .env 配置</button>
        <button class="btn" onclick="closeModal('createdModal')">完成</button>
      </div>
    </div>
  </div>

  <!-- Edit Quota Modal -->
  <div class="overlay" id="editModal">
    <div class="modal">
      <h3>调整用户配额与设置</h3>
      <p class="sub" id="eSub"></p>
      <input type="hidden" id="eKeyId" />
      <div class="field">
        <label>用户名称</label>
        <input type="text" id="eName" />
      </div>
      <div class="field">
        <label>备注</label>
        <input type="text" id="eNote" />
      </div>
      <div class="field">
        <label>总 Token 额度（0 = 不限额度）</label>
        <input type="number" id="eLimit" min="0" step="100000" />
        <div class="presets">
          <button class="btn btn-sm" type="button" onclick="bumpELimit(500000)">+50万</button>
          <button class="btn btn-sm" type="button" onclick="bumpELimit(2000000)">+200万</button>
          <button class="btn btn-sm" type="button" onclick="bumpELimit(10000000)">+1000万</button>
          <button class="btn btn-sm" type="button" onclick="document.getElementById('eLimit').value=0">设为不限</button>
        </div>
      </div>
      <div class="field">
        <label>最大并发会话数</label>
        <input type="number" id="eMaxSess" min="0" max="50" />
      </div>
      <div style="display:flex;align-items:center;gap:8px;margin-top:8px;font-size:12.5px">
        <input type="checkbox" id="eResetUsed" />
        <label for="eResetUsed" style="cursor:pointer;color:var(--amber)">同时将「已用 Token」清零（重新计费周期）</label>
      </div>
      <div class="modal-actions">
        <button class="btn" onclick="closeModal('editModal')">取消</button>
        <button class="btn btn-primary" id="eSubmitBtn">保存修改</button>
      </div>
    </div>
  </div>

  <!-- User Consumption History Modal -->
  <div class="overlay" id="historyModal">
    <div class="modal modal-wide">
      <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:10px;flex-wrap:wrap">
        <div>
          <h3 id="hTitle">用户消耗历史</h3>
          <p class="sub" id="hSub" style="margin-bottom:0"></p>
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <select id="hDaysFilter">
            <option value="0">全部时间</option>
            <option value="1">近 24 小时</option>
            <option value="7">近 7 天</option>
            <option value="30">近 30 天</option>
          </select>
          <select id="hKindFilter">
            <option value="">全部类型</option>
            <option value="vision">视觉首轮 (vision)</option>
            <option value="step">多步续跑 (step)</option>
            <option value="slow">慢脑写作 (slow)</option>
            <option value="fast_path">极速直出 (fast_path)</option>
          </select>
          <button class="btn btn-sm" id="hRefreshBtn">刷新</button>
          <button class="btn btn-sm btn-mint" id="hExportBtn">导出 CSV</button>
          <button class="btn btn-sm" onclick="closeModal('historyModal')">关闭</button>
        </div>
      </div>

      <div class="hist-stats">
        <div class="hist-stat"><div class="lbl">筛选内调用次数</div><div class="val c-cyan" id="hStatReqs">0</div></div>
        <div class="hist-stat"><div class="lbl">筛选内总消耗 Token</div><div class="val c-purple" id="hStatTok">0</div></div>
        <div class="hist-stat"><div class="lbl">输入 / 输出拆分</div><div class="val" style="font-size:13.5px" id="hStatInOut">0 / 0</div></div>
        <div class="hist-stat"><div class="lbl">缓存命中率 / 平均延迟</div><div class="val c-mint" style="font-size:13.5px" id="hStatCache">0%</div></div>
      </div>

      <div class="hist-scroll">
        <table>
          <thead>
            <tr>
              <th>调用时间</th>
              <th>类型</th>
              <th>系统</th>
              <th>会话 ID</th>
              <th>Prompt</th>
              <th>Output</th>
              <th>Cached</th>
              <th>本次消耗</th>
              <th>ASR / TTFT / TPS</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody id="hBody"></tbody>
        </table>
      </div>

      <div class="pager">
        <span id="hPageInfo">共 0 条记录</span>
        <div style="display:flex;gap:6px">
          <button class="btn btn-sm" id="hPrevBtn">上一页</button>
          <button class="btn btn-sm" id="hNextBtn">下一页</button>
        </div>
      </div>
    </div>
  </div>

  <div class="toast-bar" id="toastBar"></div>

  <script>
    const COLORS = ["#38bdf8", "#34d399", "#a78bfa", "#fbbf24", "#f472b6", "#fb923c"];
    let adminToken = localStorage.getItem("litedive_admin_token") || "";
    let curRange = "24h";
    let curKeyFilter = "";
    let curveMode = "total";
    let autoRefresh = true;
    let lastData = null;
    let revealedKeys = new Set();
    let createdKeyObj = null;

    function showToast(msg) {
      const el = document.getElementById("toastBar");
      el.textContent = msg;
      el.classList.add("show");
      clearTimeout(el._t);
      el._t = setTimeout(() => el.classList.remove("show"), 2400);
    }

    function fmtTok(n) {
      n = Number(n || 0);
      if (n >= 1e8) return (n / 1e8).toFixed(2) + "亿";
      if (n >= 1e4) return (n / 1e4).toFixed(1) + "万";
      return n.toLocaleString("en-US");
    }
    function fmtDur(sec) {
      sec = Math.max(0, Math.floor(Number(sec || 0)));
      const d = Math.floor(sec / 86400);
      const h = Math.floor((sec % 86400) / 3600);
      const m = Math.floor((sec % 3600) / 60);
      const s = sec % 60;
      if (d > 0) return `${d}天 ${h}时`;
      if (h > 0) return `${h}时 ${m}分`;
      if (m > 0) return `${m}分 ${s}秒`;
      return `${s}秒`;
    }
    function fmtTime(ts) {
      if (!ts) return "-";
      const d = new Date(ts * 1000);
      const p = v => String(v).padStart(2, "0");
      return `${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    }
    function esc(s) {
      return String(s || "").replace(/[&<>"']/g, m => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[m]));
    }
    function openModal(id) { document.getElementById(id).classList.add("show"); }
    function closeModal(id) { document.getElementById(id).classList.remove("show"); }
    function setCLimit(v) { document.getElementById("cLimit").value = v; }
    function bumpELimit(delta) {
      const el = document.getElementById("eLimit");
      el.value = Math.max(0, Number(el.value || 0) + delta);
    }

    async function apiFetch(url, opts = {}) {
      const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
      if (adminToken) headers["X-Admin-Token"] = adminToken;
      const resp = await fetch(url, Object.assign({}, opts, { headers }));
      if (resp.status === 401) {
        openModal("loginOverlay");
        throw new Error("Unauthorized");
      }
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
      return data;
    }

    async function loadOverview() {
      if (!adminToken) { openModal("loginOverlay"); return; }
      try {
        const qs = new URLSearchParams({ range: curRange, key_id: curKeyFilter });
        const data = await apiFetch("/admin/api/overview?" + qs.toString());
        lastData = data;
        renderAll(data);
      } catch (e) {
        if (e.message !== "Unauthorized") console.warn(e);
      }
    }

    function svgEl(tag, attrs = {}, text = "") {
      const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
      if (text) el.textContent = text;
      return el;
    }

    function renderAll(d) {
      const s = d.summary || {};
      const g = d.gpu || {};
      const h = d.health || {};

      document.getElementById("uptimeLbl").textContent = `网关运行时长 ${fmtDur(d.uptime_s)} · ${fmtTime(d.server_time)}`;
      document.getElementById("dotGw").className = "dot " + (h.gateway_ok ? "ok" : "err");
      document.getElementById("dotQ4").className = "dot " + (h.qwen4 && h.qwen4.ok ? "ok" : "err");
      document.getElementById("dotAsr").className = "dot " + (h.asr && h.asr.ok ? "ok" : "err");
      document.getElementById("authBadge").textContent = h.auth_required ? "API Key 强鉴权" : "开放模式";

      // KPIs
      document.getElementById("kActive").textContent = s.active_sessions;
      document.getElementById("kSlow").textContent = s.slow_inflight;
      document.getElementById("kKeysStat").textContent = `Key: ${s.keys_active}正常 / ${s.keys_exhausted}超额 / ${s.keys_disabled}禁用`;

      document.getElementById("kTotalTok").textContent = fmtTok(s.total_tokens);
      document.getElementById("kReqsAll").textContent = `${(s.total_requests || 0).toLocaleString()} 次调用`;
      document.getElementById("kInOut").textContent = `输入 ${fmtTok(s.prompt_tokens)} / 输出 ${fmtTok(s.completion_tokens)}`;

      document.getElementById("kTodayTok").textContent = fmtTok(s.today_tokens);
      document.getElementById("kReqsToday").textContent = `今日 ${(s.today_requests || 0).toLocaleString()} 次`;
      document.getElementById("kTodaySplit").textContent = `输入 ${fmtTok(s.today_prompt_tokens)} / 输出 ${fmtTok(s.today_completion_tokens)}`;

      document.getElementById("kCachePct").textContent = `${(s.cache_hit_pct || 0).toFixed(1)}%`;
      document.getElementById("kCachedTok").textContent = `累计复用 ${fmtTok(s.cached_tokens)} tokens`;

      document.getElementById("kTtft").textContent = `${(s.avg_ttft_ms || 0).toFixed(1)} ms`;
      document.getElementById("kTps").textContent = `${(s.avg_tps || 0).toFixed(1)} tok/s`;
      document.getElementById("kAsr").textContent = `${(s.avg_asr_ms || 0).toFixed(1)} ms`;

      const osb = d.os_breakdown || {};
      document.getElementById("kOsMix").textContent = `macOS ${osb.darwin || 0} · Windows ${osb.win32 || 0}`;

      if (g.available) {
        const usedG = g.mem_used_mb / 1024;
        const totG = g.mem_total_mb / 1024;
        const memPct = Math.min(100, (usedG / Math.max(1, totG)) * 100);
        document.getElementById("kGpuName").textContent = g.name.replace("NVIDIA ", "");
        document.getElementById("kGpuTemp").textContent = `${Math.round(g.temp_c)}°C`;
        document.getElementById("kGpuMem").textContent = `${usedG.toFixed(1)} / ${totG.toFixed(1)} GiB`;
        const mb = document.getElementById("kGpuMemBar");
        mb.style.width = memPct.toFixed(1) + "%";
        mb.className = "bar-fill" + (memPct > 94 ? " danger" : memPct > 85 ? " warn" : "");

        document.getElementById("kGpuUtil").textContent = `${Math.round(g.util_pct)}%`;
        document.getElementById("kGpuPwr").textContent = `${Math.round(g.power_w)} / ${Math.round(g.power_limit_w)} W`;
        document.getElementById("kGpuUtilBar").style.width = Math.min(100, g.util_pct) + "%";
      }

      // Sync user filter dropdown
      const sel = document.getElementById("userFilter");
      const prev = sel.value;
      sel.innerHTML = `<option value="">全部用户 (${(d.keys || []).length})</option>` +
        (d.keys || []).map(k => `<option value="${esc(k.id)}">${esc(k.name)} (${fmtTok(k.used_tokens)})</option>`).join("");
      sel.value = curKeyFilter || prev;

      renderTokenChart(d);
      renderRankList(d.keys || []);
      renderLatencyChart(d.timeseries || []);
      renderDonut(d.kind_breakdown || {});
      renderLiveSessions(d.live_sessions || []);
      renderKeysTable(d.keys || []);
      renderEventsTable(d.recent_events || []);
    }

    function renderTokenChart(d) {
      const svg = document.getElementById("tokChart");
      const tip = document.getElementById("tokTip");
      const leg = document.getElementById("tokLegend");
      svg.innerHTML = "";
      const ts = d.timeseries || [];
      if (!ts.length) return;

      const W = 860, H = 270, pad = { l: 58, r: 22, t: 18, b: 34 };
      const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;

      let series = [];
      if (curveMode === "users" && (d.per_user_series || []).length) {
        series = d.per_user_series.map((u, idx) => ({
          name: u.name, color: COLORS[idx % COLORS.length], values: u.values, fill: false
        }));
      } else {
        series = [
          { name: "总 Token", color: "#38bdf8", values: ts.map(x => x.total_tokens), fill: true },
          { name: "Cached 复用", color: "#34d399", values: ts.map(x => x.cached_tokens), fill: false },
          { name: "Completion 输出", color: "#a78bfa", values: ts.map(x => x.completion_tokens), fill: false }
        ];
      }
      leg.innerHTML = series.map(s => `<span class="legend-i"><span class="swatch" style="background:${s.color}"></span>${esc(s.name)}</span>`).join("");

      const maxV = Math.max(100, ...series.flatMap(s => s.values)) * 1.15;
      const xPos = i => pad.l + (ts.length > 1 ? (pw * i) / (ts.length - 1) : pw / 2);
      const yPos = v => pad.t + ph - (v / maxV) * ph;

      for (let g = 0; g <= 4; g++) {
        const val = (maxV * g) / 4;
        const y = yPos(val);
        svg.appendChild(svgEl("line", { x1: pad.l, x2: W - pad.r, y1: y, y2: y, stroke: "rgba(148,163,184,0.15)", "stroke-dasharray": g ? "3 4" : "" }));
        svg.appendChild(svgEl("text", { x: pad.l - 8, y: y + 4, "text-anchor": "end", fill: "var(--muted)", "font-size": 10.5, "font-family": "monospace" }, fmtTok(Math.round(val))));
      }

      const stepLbl = Math.max(1, Math.ceil(ts.length / 10));
      ts.forEach((b, i) => {
        if (i % stepLbl === 0 || i === ts.length - 1) {
          svg.appendChild(svgEl("text", { x: xPos(i), y: H - 10, "text-anchor": "middle", fill: "var(--muted)", "font-size": 10.5, "font-family": "monospace" }, b.label));
        }
      });

      series.forEach(s => {
        const pts = s.values.map((v, i) => `${xPos(i).toFixed(1)},${yPos(v).toFixed(1)}`).join(" ");
        if (s.fill) {
          const area = `${pad.l},${pad.t + ph} ${pts} ${xPos(ts.length - 1).toFixed(1)},${pad.t + ph}`;
          svg.appendChild(svgEl("polygon", { points: area, fill: s.color, "fill-opacity": 0.12 }));
        }
        svg.appendChild(svgEl("polyline", {
          points: pts, fill: "none", stroke: s.color, "stroke-width": 2.4,
          "stroke-linecap": "round", "stroke-linejoin": "round"
        }));
      });

      const hitW = pw / Math.max(1, ts.length);
      ts.forEach((b, i) => {
        const x = xPos(i);
        const hit = svgEl("rect", { x: x - hitW / 2, y: pad.t, width: Math.max(8, hitW), height: ph, fill: "transparent", style: "cursor:pointer" });
        hit.addEventListener("mouseenter", () => {
          const rows = series.map(s => `<span style="color:${s.color}">●</span> ${esc(s.name)}: <strong>${fmtTok(s.values[i])}</strong>`).join("<br/>");
          tip.innerHTML = `<div style="color:#94a3b8;margin-bottom:3px">${b.label} · ${b.requests} 次请求</div>${rows}`;
          tip.style.left = `${(x / W) * 100}%`;
          tip.style.top = `${(yPos(series[0].values[i]) / H) * 100}%`;
          tip.style.opacity = "1";
        });
        hit.addEventListener("mouseleave", () => { tip.style.opacity = "0"; });
        svg.appendChild(hit);
      });
    }

    function renderLatencyChart(ts) {
      const svg = document.getElementById("latChart");
      const tip = document.getElementById("latTip");
      svg.innerHTML = "";
      if (!ts.length) return;

      const W = 640, H = 240, pad = { l: 48, r: 44, t: 16, b: 32 };
      const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;
      const maxLat = Math.max(200, ...ts.map(x => Math.max(x.avg_ttft_ms, x.avg_asr_ms))) * 1.2;
      const maxReq = Math.max(5, ...ts.map(x => x.requests)) * 1.2;

      const xPos = i => pad.l + (pw * (i + 0.5)) / ts.length;
      const yLat = v => pad.t + ph - (v / maxLat) * ph;
      const yReq = v => pad.t + ph - (v / maxReq) * ph;

      for (let g = 0; g <= 4; g++) {
        const y = pad.t + (ph * (4 - g)) / 4;
        svg.appendChild(svgEl("line", { x1: pad.l, x2: W - pad.r, y1: y, y2: y, stroke: "rgba(148,163,184,0.14)", "stroke-dasharray": g ? "3 4" : "" }));
        svg.appendChild(svgEl("text", { x: pad.l - 6, y: y + 4, "text-anchor": "end", fill: "var(--muted)", "font-size": 10, "font-family": "monospace" }, `${Math.round((maxLat * g) / 4)}ms`));
        svg.appendChild(svgEl("text", { x: W - pad.r + 6, y: y + 4, "text-anchor": "start", fill: "#38bdf8", "font-size": 10, "font-family": "monospace" }, `${Math.round((maxReq * g) / 4)}`));
      }

      const bw = Math.max(3, Math.min(18, (pw / ts.length) * 0.55));
      ts.forEach((b, i) => {
        const x = xPos(i);
        const hBar = pad.t + ph - yReq(b.requests);
        svg.appendChild(svgEl("rect", { x: x - bw / 2, y: yReq(b.requests), width: bw, height: Math.max(0, hBar), rx: 2, fill: "rgba(56,189,248,0.28)" }));
      });

      const drawLine = (key, color) => {
        const pts = ts.map((b, i) => `${xPos(i).toFixed(1)},${yLat(b[key]).toFixed(1)}`).join(" ");
        svg.appendChild(svgEl("polyline", { points: pts, fill: "none", stroke: color, "stroke-width": 2.2, "stroke-linecap": "round", "stroke-linejoin": "round" }));
      };
      drawLine("avg_ttft_ms", "#a78bfa");
      drawLine("avg_asr_ms", "#fbbf24");

      const stepLbl = Math.max(1, Math.ceil(ts.length / 8));
      ts.forEach((b, i) => {
        const x = xPos(i);
        if (i % stepLbl === 0 || i === ts.length - 1) {
          svg.appendChild(svgEl("text", { x, y: H - 10, "text-anchor": "middle", fill: "var(--muted)", "font-size": 10, "font-family": "monospace" }, b.label));
        }
        const hit = svgEl("rect", { x: x - pw / (2 * ts.length), y: pad.t, width: pw / ts.length, height: ph, fill: "transparent", style: "cursor:pointer" });
        hit.addEventListener("mouseenter", () => {
          tip.innerHTML = `<div style="color:#94a3b8">${b.label}</div>请求数: <strong>${b.requests}</strong><br/>平均 TTFT: <strong>${b.avg_ttft_ms} ms</strong><br/>平均 ASR: <strong>${b.avg_asr_ms} ms</strong>`;
          tip.style.left = `${(x / W) * 100}%`;
          tip.style.top = `${(yLat(Math.max(b.avg_ttft_ms, b.avg_asr_ms)) / H) * 100}%`;
          tip.style.opacity = "1";
        });
        hit.addEventListener("mouseleave", () => { tip.style.opacity = "0"; });
        svg.appendChild(hit);
      });
    }

    function renderDonut(kb) {
      const svg = document.getElementById("donutChart");
      const leg = document.getElementById("donutLegend");
      svg.innerHTML = "";
      const meta = [
        { k: "vision", label: "视觉操控首轮 (vision)", color: "#38bdf8" },
        { k: "step", label: "多步续跑 (step)", color: "#a78bfa" },
        { k: "slow", label: "慢脑写作/代码 (slow)", color: "#34d399" },
        { k: "fast_path", label: "极速直出 (fast_path)", color: "#fbbf24" }
      ];
      const items = meta.map(m => ({ ...m, reqs: (kb[m.k] || {}).requests || 0, toks: (kb[m.k] || {}).tokens || 0 }));
      const totalReqs = items.reduce((a, b) => a + b.reqs, 0);
      const r = 64, cx = 90, cy = 90, C = 2 * Math.PI * r;

      svg.appendChild(svgEl("circle", { cx, cy, r, fill: "none", stroke: "rgba(148,163,184,0.15)", "stroke-width": 20 }));
      let offset = 0;
      items.forEach(it => {
        if (!totalReqs || !it.reqs) return;
        const frac = it.reqs / totalReqs;
        const dash = frac * C;
        svg.appendChild(svgEl("circle", {
          cx, cy, r, fill: "none", stroke: it.color, "stroke-width": 20,
          "stroke-dasharray": `${dash} ${C - dash}`,
          "stroke-dashoffset": -offset,
          transform: `rotate(-90 ${cx} ${cy})`
        }));
        offset += dash;
      });
      svg.appendChild(svgEl("text", { x: cx, y: cy - 3, "text-anchor": "middle", fill: "var(--text)", "font-size": 20, "font-weight": 800, "font-family": "monospace" }, totalReqs));
      svg.appendChild(svgEl("text", { x: cx, y: cy + 16, "text-anchor": "middle", fill: "var(--muted)", "font-size": 11 }, "总请求"));

      leg.innerHTML = items.map(it => {
        const pct = totalReqs ? ((it.reqs * 100) / totalReqs).toFixed(1) : "0.0";
        return `<div class="donut-row">
          <span class="legend-i"><span class="swatch" style="background:${it.color}"></span>${it.label}</span>
          <span class="mono"><strong>${it.reqs}</strong> (${pct}%) · ${fmtTok(it.toks)}</span>
        </div>`;
      }).join("");
    }

    function renderRankList(keys) {
      const el = document.getElementById("rankList");
      const sorted = [...keys].sort((a, b) => b.used_tokens - a.used_tokens).slice(0, 7);
      if (!sorted.length) { el.innerHTML = `<div style="color:var(--muted);font-size:13px">暂无用户 Key</div>`; return; }
      const maxU = Math.max(1, sorted[0].used_tokens);
      el.innerHTML = sorted.map(k => {
        const pct = k.unlimited ? Math.min(100, (k.used_tokens / maxU) * 100) : Math.min(100, (k.used_tokens / Math.max(1, k.token_limit)) * 100);
        const cls = !k.unlimited && pct >= 98 ? "danger" : (!k.unlimited && pct >= 85 ? "warn" : "");
        const limTxt = k.unlimited ? "不限" : fmtTok(k.token_limit);
        return `<div class="rank-item">
          <div class="rank-top">
            <span><strong>${esc(k.name)}</strong> <span style="color:var(--muted);font-size:11.5px">(今日 ${fmtTok(k.today_used)})</span></span>
            <span class="mono">${fmtTok(k.used_tokens)} / ${limTxt}</span>
          </div>
          <div class="bar-track"><div class="bar-fill ${cls}" style="width:${pct.toFixed(1)}%"></div></div>
        </div>`;
      }).join("");
    }

    function renderLiveSessions(list) {
      document.getElementById("liveCountBadge").textContent = `${list.length} 个在线`;
      const tb = document.getElementById("liveBody");
      if (!list.length) {
        tb.innerHTML = `<tr><td colspan="9" style="text-align:center;color:var(--muted);padding:18px">当前暂无在线客户端会话</td></tr>`;
        return;
      }
      tb.innerHTML = list.map(s => `
        <tr>
          <td class="mono">${esc(s.session_id)}</td>
          <td><strong>${esc(s.key_name)}</strong> <span class="mono" style="color:var(--muted);font-size:11px">(${esc(s.key_id)})</span></td>
          <td>${s.os === "darwin" ? "macOS" : (s.os === "win32" ? "Windows" : esc(s.os))}</td>
          <td>${s.state === "inferring" ? '<span class="badge b-amber">推理中</span>' : '<span class="badge b-green">在线待命</span>'}</td>
          <td>${esc(s.last_app || "-")}</td>
          <td class="mono">${fmtDur(s.uptime_s)}</td>
          <td class="mono">${s.turns} 轮</td>
          <td class="mono">${fmtTok(s.session_tokens)}</td>
          <td><button class="btn btn-sm btn-danger" onclick="kickSession('${esc(s.session_id)}')">强制下线</button></td>
        </tr>
      `).join("");
    }

    function renderKeysTable(keys) {
      const q = (document.getElementById("keySearch").value || "").trim().toLowerCase();
      const sf = document.getElementById("keyStatusFilter").value;
      const filtered = keys.filter(k => {
        if (sf && k.status !== sf) return false;
        if (q && !(k.name.toLowerCase().includes(q) || k.api_key.toLowerCase().includes(q) || (k.note || "").toLowerCase().includes(q))) return false;
        return true;
      });
      const tb = document.getElementById("keysBody");
      if (!filtered.length) {
        tb.innerHTML = `<tr><td colspan="7" style="text-align:center;color:var(--muted);padding:18px">没有匹配的 API Key</td></tr>`;
        return;
      }
      tb.innerHTML = filtered.map(k => {
        const masked = revealedKeys.has(k.id) ? k.api_key : (k.api_key.slice(0, 10) + "••••••••" + k.api_key.slice(-4));
        const pct = k.unlimited ? 0 : Math.min(100, (k.used_tokens / Math.max(1, k.token_limit)) * 100);
        const barCls = !k.unlimited && pct >= 98 ? "danger" : (!k.unlimited && pct >= 85 ? "warn" : "");
        const stBadge = k.status === "active"
          ? '<span class="badge b-green">正常</span>'
          : (k.status === "exhausted" ? '<span class="badge b-rose">已超额</span>' : '<span class="badge b-gray">已禁用</span>');
        const quotaTxt = k.unlimited
          ? `已用 <strong>${fmtTok(k.used_tokens)}</strong> · <span style="color:var(--mint)">不限额度</span>`
          : `已用 <strong>${fmtTok(k.used_tokens)}</strong> / ${fmtTok(k.token_limit)} · 剩 <strong style="color:${k.remaining_tokens===0?'var(--rose)':'var(--mint)'}">${fmtTok(k.remaining_tokens)}</strong>`;
        return `<tr>
          <td>
            <div><strong>${esc(k.name)}</strong></div>
            <div style="font-size:11px;color:var(--muted)">${esc(k.note || "创建于 " + fmtTime(k.created_at))}</div>
          </td>
          <td>
            <div class="mono" style="font-size:12px">${esc(masked)}</div>
            <div style="display:flex;gap:4px;margin-top:4px">
              <button class="btn btn-sm" onclick="toggleReveal('${esc(k.id)}')">${revealedKeys.has(k.id) ? "隐藏" : "显示"}</button>
              <button class="btn btn-sm" onclick="copyText('${esc(k.api_key)}','已复制 API Key')">复制Key</button>
              <button class="btn btn-sm" onclick="copyEnv('${esc(k.api_key)}')">复制.env</button>
            </div>
          </td>
          <td style="min-width:210px">
            <div class="mono" style="font-size:12px">${quotaTxt}</div>
            ${k.unlimited ? "" : `<div class="bar-track"><div class="bar-fill ${barCls}" style="width:${pct.toFixed(1)}%"></div></div>`}
          </td>
          <td class="mono">${fmtTok(k.today_used)}</td>
          <td class="mono">${k.total_requests} 次 / ${k.active_sessions} 在线<div style="font-size:10.5px;color:var(--muted)">上限 ${k.max_sessions || "不限"} 路</div></td>
          <td>${stBadge}</td>
          <td>
            <div style="display:flex;gap:5px;flex-wrap:wrap">
              <button class="btn btn-sm btn-mint" onclick="openHistoryModal('${esc(k.id)}')">消耗历史</button>
              <button class="btn btn-sm" onclick="openEditModal('${esc(k.id)}')">改额度</button>
              <button class="btn btn-sm" onclick="toggleEnable('${esc(k.id)}', ${!k.enabled})">${k.enabled ? "禁用" : "启用"}</button>
              <button class="btn btn-sm" onclick="filterByUser('${esc(k.id)}')">看曲线</button>
              <button class="btn btn-sm btn-danger" onclick="deleteKey('${esc(k.id)}','${esc(k.name)}')">删除</button>
            </div>
          </td>
        </tr>`;
      }).join("");
    }

    function renderEventsTable(list) {
      const tb = document.getElementById("eventsBody");
      if (!list.length) {
        tb.innerHTML = `<tr><td colspan="10" style="text-align:center;color:var(--muted);padding:18px">暂无调用记录</td></tr>`;
        return;
      }
      const kindMap = {
        vision: ['视觉首轮', 'b-blue'],
        step: ['多步续跑', 'b-purple'],
        slow: ['慢脑写作', 'b-green'],
        fast_path: ['极速直出', 'b-amber']
      };
      tb.innerHTML = list.map(ev => {
        const km = kindMap[ev.kind] || [ev.kind, 'b-gray'];
        const stCls = ev.status === "completed" ? "b-green" : "b-rose";
        return `<tr>
          <td class="mono" style="font-size:11.5px">${fmtTime(ev.ts)}</td>
          <td><strong>${esc(ev.key_name)}</strong></td>
          <td><span class="badge ${km[1]}">${km[0]}</span></td>
          <td>${ev.os_name === "darwin" ? "macOS" : (ev.os_name === "win32" ? "Win" : esc(ev.os_name || "-"))}</td>
          <td class="mono">${ev.prompt_tokens.toLocaleString()}</td>
          <td class="mono">${ev.completion_tokens.toLocaleString()}</td>
          <td class="mono" style="color:var(--mint)">${ev.cached_tokens.toLocaleString()}</td>
          <td class="mono"><strong>${ev.total_tokens.toLocaleString()}</strong></td>
          <td class="mono" style="font-size:11.5px">${ev.asr_ms || "-"}ms / ${ev.ttft_ms || "-"}ms / ${ev.tps || "-"}</td>
          <td><span class="badge ${stCls}">${esc(ev.status)}</span></td>
        </tr>`;
      }).join("");
    }

    function toggleReveal(id) {
      if (revealedKeys.has(id)) revealedKeys.delete(id); else revealedKeys.add(id);
      if (lastData) renderKeysTable(lastData.keys || []);
    }
    function copyText(txt, tip) {
      navigator.clipboard.writeText(txt).then(() => showToast(tip || "已复制")).catch(() => showToast("复制失败，请手动复制"));
    }
    function copyEnv(key) {
      const origin = window.location.origin;
      const envTxt = `LITEDIVE_LOCAL_URL=${origin}\nLITEDIVE_API_KEY=${key}`;
      copyText(envTxt, "已复制完整 .env 配置");
    }
    function filterByUser(kid) {
      curKeyFilter = (curKeyFilter === kid) ? "" : kid;
      document.getElementById("userFilter").value = curKeyFilter;
      loadOverview();
      window.scrollTo({ top: 0, behavior: "smooth" });
    }

    let histState = { keyId: "", offset: 0, limit: 50, total: 0, lastResp: null };

    function fmtFullTime(ts) {
      if (!ts) return "-";
      const d = new Date(ts * 1000);
      const p = v => String(v).padStart(2, "0");
      return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    }

    async function loadUserHistory() {
      if (!histState.keyId) return;
      const days = document.getElementById("hDaysFilter").value || "0";
      const kind = document.getElementById("hKindFilter").value || "";
      const qs = new URLSearchParams({
        limit: String(histState.limit),
        offset: String(histState.offset),
        days,
        kind
      });
      try {
        const res = await apiFetch(`/admin/api/keys/${histState.keyId}/history?` + qs.toString());
        histState.total = res.total || 0;
        histState.lastResp = res;
        const k = res.key || {};
        const sm = res.summary || {};
        document.getElementById("hTitle").textContent = `${k.name || "用户"} · Token 消耗历史`;
        const quotaDesc = k.unlimited
          ? `累计已用 ${fmtTok(k.used_tokens)} · 不限额度 · 今日 ${fmtTok(k.today_used)}`
          : `累计已用 ${fmtTok(k.used_tokens)} / 总额 ${fmtTok(k.token_limit)} · 剩余 ${fmtTok(k.remaining_tokens)} · 今日 ${fmtTok(k.today_used)}`;
        document.getElementById("hSub").textContent = `Key ID: ${k.id} · ${quotaDesc}`;
        document.getElementById("hStatReqs").textContent = (sm.requests || 0).toLocaleString();
        document.getElementById("hStatTok").textContent = fmtTok(sm.total_tokens || 0);
        document.getElementById("hStatInOut").textContent = `${fmtTok(sm.prompt_tokens || 0)} / ${fmtTok(sm.completion_tokens || 0)}`;
        document.getElementById("hStatCache").textContent = `${(sm.cache_hit_pct || 0).toFixed(1)}% · TTFT ${(sm.avg_ttft_ms || 0).toFixed(0)}ms`;

        const kindMap = {
          vision: ["视觉首轮", "b-blue"],
          step: ["多步续跑", "b-purple"],
          slow: ["慢脑写作", "b-green"],
          fast_path: ["极速直出", "b-amber"]
        };
        const tb = document.getElementById("hBody");
        const items = res.items || [];
        if (!items.length) {
          tb.innerHTML = `<tr><td colspan="10" style="text-align:center;color:var(--muted);padding:24px">该筛选条件下暂无消耗记录</td></tr>`;
        } else {
          tb.innerHTML = items.map(ev => {
            const km = kindMap[ev.kind] || [ev.kind, "b-gray"];
            const stCls = ev.status === "completed" ? "b-green" : "b-rose";
            return `<tr>
              <td class="mono" style="font-size:11.5px">${fmtFullTime(ev.ts)}</td>
              <td><span class="badge ${km[1]}">${km[0]}</span></td>
              <td>${ev.os_name === "darwin" ? "macOS" : (ev.os_name === "win32" ? "Win" : esc(ev.os_name || "-"))}</td>
              <td class="mono" style="font-size:11px;color:var(--muted)">${esc((ev.session_id || "-").slice(0, 14))}</td>
              <td class="mono">${ev.prompt_tokens.toLocaleString()}</td>
              <td class="mono">${ev.completion_tokens.toLocaleString()}</td>
              <td class="mono" style="color:var(--mint)">${ev.cached_tokens.toLocaleString()}</td>
              <td class="mono"><strong>${ev.total_tokens.toLocaleString()}</strong></td>
              <td class="mono" style="font-size:11.5px">${ev.asr_ms || "-"}ms / ${ev.ttft_ms || "-"}ms / ${ev.tps || "-"}</td>
              <td><span class="badge ${stCls}">${esc(ev.status)}</span></td>
            </tr>`;
          }).join("");
        }

        const page = Math.floor(histState.offset / histState.limit) + 1;
        const pages = Math.max(1, Math.ceil(histState.total / histState.limit));
        document.getElementById("hPageInfo").textContent = `共 ${histState.total.toLocaleString()} 条记录 · 第 ${page} / ${pages} 页`;
        document.getElementById("hPrevBtn").disabled = histState.offset <= 0;
        document.getElementById("hNextBtn").disabled = (histState.offset + histState.limit) >= histState.total;
      } catch (e) {
        showToast("加载历史失败: " + e.message);
      }
    }

    function openHistoryModal(keyId) {
      histState.keyId = keyId;
      histState.offset = 0;
      document.getElementById("hDaysFilter").value = "0";
      document.getElementById("hKindFilter").value = "";
      openModal("historyModal");
      loadUserHistory();
    }

    document.getElementById("hDaysFilter").addEventListener("change", () => { histState.offset = 0; loadUserHistory(); });
    document.getElementById("hKindFilter").addEventListener("change", () => { histState.offset = 0; loadUserHistory(); });
    document.getElementById("hRefreshBtn").addEventListener("click", () => { loadUserHistory(); showToast("历史已刷新"); });
    document.getElementById("hPrevBtn").addEventListener("click", () => {
      histState.offset = Math.max(0, histState.offset - histState.limit);
      loadUserHistory();
    });
    document.getElementById("hNextBtn").addEventListener("click", () => {
      if (histState.offset + histState.limit < histState.total) {
        histState.offset += histState.limit;
        loadUserHistory();
      }
    });
    document.getElementById("hExportBtn").addEventListener("click", async () => {
      if (!histState.keyId) return;
      const days = document.getElementById("hDaysFilter").value || "0";
      const kind = document.getElementById("hKindFilter").value || "";
      try {
        const res = await apiFetch(`/admin/api/keys/${histState.keyId}/history?limit=500&offset=0&days=${days}&kind=${encodeURIComponent(kind)}`);
        const header = ["时间","用户","类型","系统","会话ID","Prompt","Output","Cached","总Token","ASR_ms","TTFT_ms","TPS","状态"];
        const lines = [header.join(",")].concat((res.items || []).map(ev => [
          fmtFullTime(ev.ts), `"${String(ev.key_name || "").replace(/"/g, '""')}"`, ev.kind, ev.os_name || "",
          ev.session_id || "", ev.prompt_tokens, ev.completion_tokens, ev.cached_tokens, ev.total_tokens,
          ev.asr_ms, ev.ttft_ms, ev.tps, ev.status
        ].join(",")));
        const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = `litedive_${(res.key && res.key.name) || histState.keyId}_history.csv`;
        a.click();
        URL.revokeObjectURL(a.href);
        showToast(`已导出 ${(res.items || []).length} 条记录`);
      } catch (e) { showToast("导出失败: " + e.message); }
    });
    async function toggleEnable(keyId, enabled) {
      try {
        await apiFetch(`/admin/api/keys/${keyId}`, { method: "PATCH", body: JSON.stringify({ enabled }) });
        showToast(enabled ? "已重新启用 API Key" : "已禁用 API Key 并断开在线会话");
        loadOverview();
      } catch (e) { showToast("操作失败: " + e.message); }
    }
    async function deleteKey(keyId, name) {
      if (!confirm(`确认永久删除「${name}」的 API Key？该用户将立即无法继续连接。`)) return;
      try {
        await apiFetch(`/admin/api/keys/${keyId}`, { method: "DELETE" });
        showToast(`已删除 ${name}`);
        loadOverview();
      } catch (e) { showToast("删除失败: " + e.message); }
    }
    async function kickSession(sid) {
      try {
        await apiFetch(`/admin/api/sessions/${sid}/kick`, { method: "POST" });
        showToast(`已强制下线会话 ${sid}`);
        loadOverview();
      } catch (e) { showToast("下线失败: " + e.message); }
    }
    function openEditModal(keyId) {
      const k = (lastData && lastData.keys || []).find(x => x.id === keyId);
      if (!k) return;
      document.getElementById("eKeyId").value = k.id;
      document.getElementById("eSub").textContent = `Key ID: ${k.id} · 当前已用 ${k.used_tokens.toLocaleString()} tokens`;
      document.getElementById("eName").value = k.name;
      document.getElementById("eNote").value = k.note || "";
      document.getElementById("eLimit").value = k.token_limit;
      document.getElementById("eMaxSess").value = k.max_sessions;
      document.getElementById("eResetUsed").checked = false;
      openModal("editModal");
    }

    // Event bindings
    document.getElementById("loginSubmitBtn").addEventListener("click", async () => {
      const tok = document.getElementById("loginTokenInput").value.trim();
      document.getElementById("loginErr").textContent = "";
      try {
        const resp = await fetch("/admin/api/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: tok })
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) throw new Error(data.error || "管理密码错误");
        adminToken = tok;
        localStorage.setItem("litedive_admin_token", tok);
        closeModal("loginOverlay");
        showToast("登录成功");
        loadOverview();
      } catch (e) {
        document.getElementById("loginErr").textContent = e.message;
      }
    });
    document.getElementById("loginTokenInput").addEventListener("keydown", e => {
      if (e.key === "Enter") document.getElementById("loginSubmitBtn").click();
    });
    document.getElementById("logoutBtn").addEventListener("click", () => {
      adminToken = "";
      localStorage.removeItem("litedive_admin_token");
      openModal("loginOverlay");
    });

    document.querySelectorAll("#rangeSeg button").forEach(btn => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#rangeSeg button").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        curRange = btn.dataset.r;
        loadOverview();
      });
    });
    document.querySelectorAll("#curveModeSeg button").forEach(btn => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#curveModeSeg button").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        curveMode = btn.dataset.m;
        if (lastData) renderTokenChart(lastData);
      });
    });
    document.getElementById("userFilter").addEventListener("change", e => {
      curKeyFilter = e.target.value;
      loadOverview();
    });
    document.getElementById("keySearch").addEventListener("input", () => { if (lastData) renderKeysTable(lastData.keys || []); });
    document.getElementById("keyStatusFilter").addEventListener("change", () => { if (lastData) renderKeysTable(lastData.keys || []); });
    document.getElementById("refreshBtn").addEventListener("click", () => { loadOverview(); showToast("数据已刷新"); });
    document.getElementById("autoBtn").addEventListener("click", () => {
      autoRefresh = !autoRefresh;
      document.getElementById("autoBtn").textContent = "自动刷新: " + (autoRefresh ? "开" : "关");
    });
    document.getElementById("themeBtn").addEventListener("click", () => {
      const root = document.documentElement;
      const toLight = root.getAttribute("data-theme") !== "light";
      root.setAttribute("data-theme", toLight ? "light" : "dark");
      document.getElementById("themeBtn").textContent = toLight ? "深色" : "浅色";
    });

    const openCreate = () => {
      document.getElementById("cName").value = "";
      document.getElementById("cNote").value = "";
      document.getElementById("cLimit").value = "1000000";
      document.getElementById("cMaxSess").value = "3";
      openModal("createModal");
    };
    document.getElementById("newKeyBtn").addEventListener("click", openCreate);
    document.getElementById("newKeyBtn2").addEventListener("click", openCreate);

    document.getElementById("cSubmitBtn").addEventListener("click", async () => {
      const name = document.getElementById("cName").value.trim();
      if (!name) { showToast("请填写用户名称"); return; }
      try {
        const res = await apiFetch("/admin/api/keys", {
          method: "POST",
          body: JSON.stringify({
            name,
            note: document.getElementById("cNote").value.trim(),
            token_limit: Number(document.getElementById("cLimit").value || 0),
            max_sessions: Number(document.getElementById("cMaxSess").value || 3)
          })
        });
        createdKeyObj = res.key;
        closeModal("createModal");
        const origin = window.location.origin;
        document.getElementById("createdEnvText").textContent =
          `LITEDIVE_LOCAL_URL=${origin}\nLITEDIVE_API_KEY=${res.key.api_key}`;
        openModal("createdModal");
        loadOverview();
      } catch (e) { showToast("生成失败: " + e.message); }
    });
    document.getElementById("copyCreatedKeyBtn").addEventListener("click", () => {
      if (createdKeyObj) copyText(createdKeyObj.api_key, "已复制 API Key");
    });
    document.getElementById("copyCreatedEnvBtn").addEventListener("click", () => {
      if (createdKeyObj) copyEnv(createdKeyObj.api_key);
    });

    document.getElementById("eSubmitBtn").addEventListener("click", async () => {
      const kid = document.getElementById("eKeyId").value;
      try {
        await apiFetch(`/admin/api/keys/${kid}`, {
          method: "PATCH",
          body: JSON.stringify({
            name: document.getElementById("eName").value.trim(),
            note: document.getElementById("eNote").value.trim(),
            token_limit: Number(document.getElementById("eLimit").value || 0),
            max_sessions: Number(document.getElementById("eMaxSess").value || 0),
            reset_used: document.getElementById("eResetUsed").checked
          })
        });
        closeModal("editModal");
        showToast("已更新用户额度与配置");
        loadOverview();
      } catch (e) { showToast("更新失败: " + e.message); }
    });

    // Init
    if (!adminToken) {
      openModal("loginOverlay");
    } else {
      loadOverview();
    }
    setInterval(() => { if (autoRefresh && adminToken) loadOverview(); }, 3000);
  </script>
</body>
</html>
"""


def render_admin_html() -> str:
    return _ADMIN_HTML
