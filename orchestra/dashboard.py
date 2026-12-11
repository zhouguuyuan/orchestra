"""LLM Gateway 实时看板页面生成器。

提供 Antigravity / Proxy / Claude 风格的前端仪表盘：
- 实时配额与余量柱状图 (Quota & Headroom Gauges)
- AgentOS 2.0 统一执行目标目录与优先级队列（成员、顺序和四属性由运行中配置数据驱动渲染）
- 活跃会话粘滞保护监控 (Session Affinity & Prefix Cache Protection)
- Gemini 削峰等待与熔断器健康状态 (Capacity Shedding & Circuit Breakers)
- 静态 HTML/CSS/JS，无外部页面资源；运行状态由管理接口提供
"""
from __future__ import annotations


def get_dashboard_html() -> str:
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>LLM Gateway Dashboard · 模型配额与调度中枢</title>
  <style>
    :root {
      --bg: #0b0f19;
      --card-bg: rgba(22, 30, 49, 0.75);
      --card-border: rgba(255, 255, 255, 0.08);
      --card-hover: rgba(255, 255, 255, 0.12);
      --text-main: #f3f4f6;
      --text-muted: #9ca3af;
      --primary: #6366f1;
      --primary-light: #818cf8;
      --accent: #38bdf8;
      --green: #10b981;
      --yellow: #f59e0b;
      --red: #ef4444;
      --purple: #a855f7;
      --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: radial-gradient(circle at 50% 0%, #1e1b4b 0%, var(--bg) 60%);
      color: var(--text-main);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      min-height: 100vh;
      padding: 24px;
      line-height: 1.5;
    }
    .container { max-width: 1400px; margin: 0 auto; }
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 24px;
      border-bottom: 1px solid var(--card-border);
      margin-bottom: 28px;
      flex-wrap: wrap;
      gap: 16px;
    }
    .brand { display: flex; align-items: center; gap: 14px; }
    .logo-badge {
      background: linear-gradient(135deg, var(--primary), var(--purple));
      width: 44px; height: 44px; border-radius: 12px;
      display: flex; align-items: center; justify-content: center;
      font-size: 22px; font-weight: bold; color: white;
      box-shadow: 0 4px 14px rgba(99, 102, 241, 0.4);
    }
    .brand h1 { font-size: 22px; font-weight: 700; letter-spacing: -0.5px; }
    .brand p { font-size: 13px; color: var(--text-muted); }
    .header-actions { display: flex; align-items: center; gap: 12px; }
    .status-pill {
      display: inline-flex; align-items: center; gap: 8px;
      padding: 6px 14px; border-radius: 9999px; font-size: 13px; font-weight: 600;
      background: rgba(16, 185, 129, 0.12); color: var(--green);
      border: 1px solid rgba(16, 185, 129, 0.25);
    }
    .status-dot {
      width: 8px; height: 8px; border-radius: 50%;
      background: currentColor; box-shadow: 0 0 10px currentColor;
    }
    .btn {
      background: rgba(255, 255, 255, 0.08);
      color: var(--text-main);
      border: 1px solid var(--card-border);
      padding: 8px 16px; border-radius: 8px; font-size: 13px; font-weight: 600;
      cursor: pointer; transition: all 0.2s; display: inline-flex; align-items: center; gap: 6px;
    }
    .btn:hover { background: rgba(255, 255, 255, 0.15); border-color: rgba(255, 255, 255, 0.25); }
    .btn-primary {
      background: linear-gradient(135deg, var(--primary), var(--purple));
      border: none; color: white;
      box-shadow: 0 2px 10px rgba(99, 102, 241, 0.3);
    }
    .btn-primary:hover { opacity: 0.9; transform: translateY(-1px); }

    .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(500px, 1fr)); gap: 20px; margin-bottom: 28px; }
    .grid-3 { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 18px; margin-bottom: 28px; }

    .card {
      background: var(--card-bg);
      backdrop-filter: blur(12px);
      border: 1px solid var(--card-border);
      border-radius: 14px;
      padding: 20px;
      transition: border-color 0.2s;
    }
    .card:hover { border-color: var(--card-hover); }
    .card-header {
      display: flex; justify-content: space-between; align-items: center;
      margin-bottom: 16px;
    }
    .card-title {
      font-size: 15px; font-weight: 700; display: flex; align-items: center; gap: 8px;
    }
    .section-title {
      font-size: 18px; font-weight: 700; margin-bottom: 16px;
      display: flex; align-items: center; gap: 8px;
    }

    /* Model Tier Matrix */
    .tier-box {
      border: 1px solid rgba(255, 255, 255, 0.06);
      background: rgba(0, 0, 0, 0.2);
      border-radius: 10px; padding: 14px; margin-bottom: 12px;
    }
    .tier-header {
      display: flex; justify-content: space-between; align-items: center;
      margin-bottom: 10px; font-size: 13px; font-weight: 700;
    }
    .tier-badge {
      padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: 700;
      text-transform: uppercase;
    }
    .tier-superior { background: rgba(168, 85, 247, 0.2); color: var(--purple); border: 1px solid rgba(168, 85, 247, 0.4); }
    .tier-subordinate { background: rgba(56, 189, 248, 0.2); color: var(--accent); border: 1px solid rgba(56, 189, 248, 0.4); }

    .model-row {
      display: flex; justify-content: space-between; align-items: center;
      padding: 8px 10px; border-radius: 6px; margin-bottom: 6px;
      background: rgba(255, 255, 255, 0.03); font-size: 13px;
    }
    .model-row.primary { border-left: 3px solid var(--green); }
    .model-row.secondary { border-left: 3px solid var(--yellow); }
    .model-name { font-family: var(--font-mono); font-weight: 600; }
    .model-role { font-size: 11px; color: var(--text-muted); }

    .principles-tag-bar {
      display: flex; gap: 10px; flex-wrap: wrap; margin-top: 14px;
    }
    .p-tag {
      font-size: 12px; padding: 4px 10px; border-radius: 6px;
      background: rgba(255, 255, 255, 0.05); color: var(--text-muted);
      display: flex; align-items: center; gap: 6px; border: 1px solid rgba(255, 255, 255, 0.05);
    }
    .p-tag.active { color: var(--green); border-color: rgba(16, 185, 129, 0.2); background: rgba(16, 185, 129, 0.08); }

    /* Quota Card */
    .quota-card {
      position: relative; overflow: hidden;
    }
    .quota-name { font-size: 15px; font-weight: 700; margin-bottom: 4px; display: flex; justify-content: space-between; }
    .quota-meta { font-size: 12px; color: var(--text-muted); margin-bottom: 12px; font-family: var(--font-mono); }
    .progress-bar-wrap {
      background: rgba(255, 255, 255, 0.06); height: 8px; border-radius: 4px;
      overflow: hidden; margin-bottom: 10px;
    }
    .progress-bar-fill {
      height: 100%; border-radius: 4px; transition: width 0.4s ease;
    }
    .fill-green { background: linear-gradient(90deg, #10b981, #34d399); }
    .fill-yellow { background: linear-gradient(90deg, #f59e0b, #fbbf24); }
    .fill-red { background: linear-gradient(90deg, #ef4444, #f87171); }

    .quota-stats {
      display: flex; justify-content: space-between; font-size: 12px;
    }
    .stat-val { font-weight: 700; font-family: var(--font-mono); }

    /* Table Styles */
    .table-wrap { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; text-align: left; }
    th {
      padding: 10px 14px; font-size: 11px; text-transform: uppercase;
      letter-spacing: 0.5px; color: var(--text-muted);
      border-bottom: 1px solid var(--card-border);
    }
    td {
      padding: 12px 14px; border-bottom: 1px solid rgba(255, 255, 255, 0.04);
      font-family: var(--font-mono);
    }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: rgba(255, 255, 255, 0.02); }

    .toast {
      position: fixed; bottom: 24px; right: 24px;
      background: rgba(16, 185, 129, 0.9); backdrop-filter: blur(8px);
      color: white; padding: 12px 20px; border-radius: 8px;
      font-size: 13px; font-weight: 600; box-shadow: 0 4px 16px rgba(0,0,0,0.4);
      opacity: 0; transform: translateY(10px); transition: all 0.3s;
      pointer-events: none; z-index: 9999;
    }
    .toast.show { opacity: 1; transform: translateY(0); }
    .toast.error { background: rgba(239, 68, 68, 0.92); }

    /* Provider Enable / Disable Controls */
    .provider-controls { display: flex; flex-direction: column; gap: 10px; }
    .provider-row {
      display: flex; justify-content: space-between; align-items: center; gap: 16px;
      padding: 12px 14px; border-radius: 10px; flex-wrap: wrap;
      background: rgba(255, 255, 255, 0.03); border: 1px solid rgba(255, 255, 255, 0.06);
    }
    .provider-main { min-width: 220px; flex: 1 1 320px; }
    .provider-id { font-family: var(--font-mono); font-weight: 700; font-size: 13px; overflow-wrap: anywhere; }
    .provider-meta { font-size: 11px; color: var(--text-muted); margin-top: 3px; overflow-wrap: anywhere; }
    .provider-state {
      font-size: 12px; font-weight: 700; padding: 3px 9px; border-radius: 9999px; border: 1px solid;
    }
    .provider-state.is-on { color: var(--green); background: rgba(16, 185, 129, 0.1); border-color: rgba(16, 185, 129, 0.25); }
    .provider-state.is-off { color: var(--red); background: rgba(239, 68, 68, 0.12); border-color: rgba(239, 68, 68, 0.3); }
    .provider-toggle {
      display: inline-flex; align-items: center; gap: 7px; padding: 5px 10px; border-radius: 8px;
      font-size: 12px; font-weight: 700; color: var(--text-main); cursor: pointer; user-select: none;
      border: 1px solid var(--card-border); background: rgba(255, 255, 255, 0.04);
    }
    .provider-toggle input { width: 16px; height: 16px; cursor: pointer; accent-color: var(--red); }
    .provider-toggle input:disabled { cursor: wait; opacity: 0.55; }
    .provider-note { font-size: 12px; color: var(--text-muted); margin-bottom: 14px; line-height: 1.65; }

    /* Manual model management (candidate only) */
    .model-form {
      display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-end;
      width: 100%; margin: 4px 0 16px;
    }
    .model-field {
      display: flex; flex-direction: column; gap: 5px;
      flex: 1 1 180px; min-width: 0;
      font-size: 12px; font-weight: 600; color: var(--text-muted);
    }
    .model-field input, .model-field select {
      width: 100%; min-width: 0; padding: 8px 10px; border-radius: 8px;
      border: 1px solid var(--card-border); background: rgba(255, 255, 255, 0.06);
      color: var(--text-main); font-size: 13px; font-family: inherit;
    }
    .model-field input:focus, .model-field select:focus {
      outline: 2px solid var(--primary-light); outline-offset: 1px;
    }
    .model-field input:disabled, .model-field select:disabled {
      opacity: 0.55; cursor: wait;
    }
    .model-delete-list {
      display: flex; flex-wrap: wrap; gap: 6px;
      justify-content: flex-end; min-width: 0;
    }
    .model-delete-list .btn {
      padding: 5px 10px; font-size: 12px; overflow-wrap: anywhere;
    }
    .grid-2 {grid-template-columns:repeat(auto-fit,minmax(min(100%,500px),1fr))}
    .grid-3 {grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr))}
    .card {min-width:0}
    .card-header,.tier-header,.header-actions {flex-wrap:wrap;gap:8px}
    .fill-stale { background: rgba(156, 163, 175, 0.55); }
    .fill-unknown { background: transparent; }
    .quota-windows {
      margin-top: 10px; padding-top: 8px; border-top: 1px solid rgba(255, 255, 255, 0.06);
      display: flex; flex-direction: column; gap: 4px; font-size: 12px;
    }
    .quota-win-row {
      display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap;
      color: var(--text-muted); font-family: var(--font-mono);
    }
    .account-pool-card { display: block; }
    .account-pool-header {
      display: flex; justify-content: space-between; align-items: center;
      flex-wrap: wrap; gap: 8px; margin-bottom: 10px;
    }
    .acc-state {
      display: inline-block; padding: 2px 8px; border-radius: 9999px;
      font-size: 11px; font-weight: 700; border: 1px solid;
    }
    .acc-state.is-ok { color: var(--green); background: rgba(16, 185, 129, 0.1); border-color: rgba(16, 185, 129, 0.25); }
    .acc-state.is-off { color: var(--red); background: rgba(239, 68, 68, 0.12); border-color: rgba(239, 68, 68, 0.3); }
    .acc-state.is-warn { color: var(--yellow); background: rgba(245, 158, 11, 0.12); border-color: rgba(245, 158, 11, 0.3); }
    .acc-state.is-muted { color: var(--text-muted); background: rgba(255, 255, 255, 0.04); border-color: var(--card-border); }
    .acc-win-list { display: flex; flex-direction: column; gap: 3px; font-size: 12px; }
    @media(max-width:600px){body{padding:16px}.brand{min-width:0}}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="brand">
        <div class="logo-badge">⚡</div>
        <div>
          <h1>LLM Gateway Dashboard</h1>
          <p>Super 主会话 · 统一 Sub 执行目标（HTTP 投影 / 原生任务）</p>
        </div>
      </div>
      <div class="header-actions">
        <a class="btn" href="/channels">渠道与认证</a>
        <div class="status-pill" id="sys-status">
          <span class="status-dot"></span>
          <span id="sys-status-text">检查网关中...</span>
        </div>
        <button class="btn btn-primary" onclick="refreshQuotas()">
          <span>🔄 刷新官方额度</span>
        </button>
      </div>
    </header>

    <!-- HTTP 活动不代表 SeatMux 的原生任务。 -->
    <details class="card" style="margin-bottom: 28px;">
      <summary style="cursor: pointer;">HTTP 兼容通道活动（不含 SeatMux 原生任务）</summary>
      <div class="card-header">
        <div class="card-title">
          <span>⚡ 正在使用的模型</span>
        </div>
      </div>
      <div id="current-models" style="overflow-wrap: anywhere;">正在读取运行状态…</div>
      <div style="margin-top: 20px;">
        <div class="card-header" style="margin-bottom: 12px; padding: 0;">
          <div class="card-title" style="font-size: 14px;">
            <span>最近成功调用（非运行中）</span>
          </div>
        </div>
        <div id="recent-models" style="overflow-wrap: anywhere;">正在读取运行状态…</div>
      </div>
    </details>

    <!-- 生效配置和原生任务通道分开呈现。 -->
    <div class="section-title">
      <span>📐 Super / Sub 实际执行通道</span>
    </div>
    <p class="provider-note">先从统一 execution_targets 选择目标，再按目标的 agent / gateway / model / account 选择策略执行；HTTP alias 只是其中 HTTP 目标的能力投影，不代表另一套 Sub 池。</p>
    <div class="grid-3">
      <!-- Superior Tier Card：成员与顺序由 /admin/model-config 的 running 配置渲染 -->
      <div class="card">
        <div class="card-header">
          <div class="card-title">
            <span>🛡️ Super 主会话 · agentos-superior</span>
          </div>
          <span class="tier-badge tier-superior">Superior Tier</span>
        </div>
        <div class="tier-box">
          <div class="tier-header">
            <span>运行中的 HTTP 模型池</span>
            <span style="color: var(--text-muted); font-size: 12px;">主会话负责集成，也可编码、调试与测试</span>
          </div>
          <div id="top-pool-superior" data-model-pool-card="agentos-superior">
            <div class="model-role">正在加载…</div>
          </div>
          <div id="top-pool-note-superior" class="model-role" style="margin-top: 8px;"></div>
        </div>
        <div class="principles-tag-bar">
          <div class="p-tag"><span>配置来源：进程运行配置，不是候选</span></div>
          <div class="p-tag"><span>角色是偏好，不是额外工具权限</span></div>
        </div>
      </div>

      <div class="card" id="http-sub-compat">
        <div class="card-header">
          <div class="card-title"><span>⚡ Sub · 统一执行池</span></div>
          <span class="tier-badge tier-subordinate">Unified Targets</span>
        </div>
        <div class="tier-box">
          <div class="tier-header"><span>agentos-subordinate</span><span>按 canonical 顺序选路</span></div>
          <p class="model-role">每个目标明确记录 agent、gateway、model、account；WK / CPA / SeatMux 归属只取服务端 gateway，不由前端猜测。</p>
          <div id="top-pool-subordinate" data-model-pool-card="agentos-subordinate">
            <div class="model-role">正在加载…</div>
          </div>
          <div id="top-pool-note-subordinate" class="model-role" style="margin-top: 8px;"></div>
        </div>
        <div class="principles-tag-bar"><div class="p-tag"><span>HTTP 派生 projection 只读，不是第二编辑池</span></div></div>
      </div>
    </div>

    <div class="section-title"><span>Sub 运行详情 · 外部原生任务只读状态与证据</span></div>
    <div class="grid-3">
      <div class="card"><div class="card-title">外部原生任务入口状态</div>
        <div id="external-sub-status" class="model-role" style="white-space: pre-line; overflow-wrap: anywhere; margin-top: 12px;">Hydrogen 外部 Sub：正在读取配置…</div>
      </div>
      <div class="card"><div class="card-title">外部原生任务账号状态</div>
        <div id="external-sub-accounts" class="model-role" style="white-space: pre-line; overflow-wrap: anywhere; margin-top: 12px;">正在读取 SeatMux 账号…</div>
      </div>
      <div class="card"><div class="card-title">外部原生任务官方额度快照</div>
        <div id="external-sub-quota" class="model-role" style="white-space: pre-line; margin-top: 12px;">正在读取快照…</div>
      </div>
      <div class="card"><div class="card-title">外部原生任务近期记录（非当前活动）</div>
        <div id="external-sub-runs" class="model-role" style="white-space: pre-line; overflow-wrap: anywhere; margin-top: 12px;">正在读取任务记录…</div>
      </div>
    </div>

    <!-- 以下额度只属于 HTTP provider，不代表 SeatMux 的原生任务。 -->
    <div class="section-title">
      <span>📊 HTTP 兼容通道额度 (Quota & Headroom)</span>
    </div>
    <div class="grid-3" id="quota-cards">
      <div class="card"><p style="color: var(--text-muted);">正在加载实时额度数据...</p></div>
    </div>

    <!-- Section 2a: Model Account Pools -->
    <div class="section-title">
      <span>👥 模型内多账户调度池 (Account Pools)</span>
    </div>
    <div id="account-pools" class="provider-controls" style="margin-bottom: 28px;">
      <p style="color: var(--text-muted); font-size: 13px;">正在加载账户池数据...</p>
    </div>

    <!-- Section 2b: Provider Enable / Disable -->
    <div class="section-title">
      <span>🛑 渠道启用 / 停用（勾选停用）</span>
    </div>
    <div class="card" style="margin-bottom: 28px;">
      <p class="provider-note">
        勾选某个渠道的「停用」即停用该渠道；取消勾选即恢复启用。停用后不再接新请求；已开始的请求会自然完成，
        不会中断进程。<strong>只有你点击勾选框时才会保存</strong>，页面加载与自动刷新都不会改变后端状态；状态由网关后端持久化。
      </p>
      <div id="provider-controls" class="provider-controls">
        <p style="color: var(--text-muted); font-size: 13px;">正在加载渠道状态...</p>
      </div>
    </div>

    <!-- Section 2c: Manual Model Management (candidate config only) -->
    <div class="section-title">
      <span>🧩 模型手动增删（只写 staging 候选）</span>
    </div>
    <div class="card" style="margin-bottom: 28px;">
      <p class="provider-note">
        这里增删的是 <code>staging/providers.candidate.yaml</code> 候选配置，
        <strong>不会热生效</strong>：运行中的网关继续使用启动时加载的配置。候选必须经
        <code>staging/stage.sh</code> 的 check → accept → verify → promote 发布后才会改变承重。
        模型按 provider 管理；新建 alias 是客户端的明确入口，<strong>不会</strong>自动加入
        Superior / Subordinate 池。
      </p>
      <div id="model-config-status" class="provider-note" style="margin-bottom: 10px;">正在加载候选模型配置...</div>
      <form id="model-add-form" class="model-form" autocomplete="off">
        <label class="model-field">provider
          <select id="model-provider" aria-label="选择 provider"></select>
        </label>
        <label class="model-field">模型名
          <input id="model-name" type="text" maxlength="256" placeholder="例如 deepseek-flash" aria-label="模型名">
        </label>
        <label class="model-field">客户端 alias
          <input id="model-alias" type="text" maxlength="128" placeholder="例如 smart" aria-label="客户端 alias">
        </label>
        <button class="btn btn-primary" id="model-add-btn" type="submit">添加到候选</button>
      </form>
      <div id="model-candidate-list" class="provider-controls">
        <p style="color: var(--text-muted); font-size: 13px;">正在加载候选模型...</p>
      </div>
    </div>

    <!-- Section 2d: Ordered Super/Sub role pools (candidate config only) -->
    <div class="section-title">
      <span>🎛️ Super / Sub 模型池（有序成员，只写 staging 候选）</span>
    </div>
    <div class="card" style="margin-bottom: 28px;">
      <p class="provider-note">
        这里编辑 <code>agentos-superior</code>（Super）与 <code>agentos-subordinate</code>（统一 Sub 执行目标）。有 canonical 目标时，HTTP 兼容模型只是后端派生 projection，不会成为第二个 Sub 池。
        保存只写 <code>staging/providers.candidate.yaml</code>，<strong>不会热生效</strong>，需经
        <code>staging/stage.sh</code> 的 check → accept → verify → promote 发布后生效。
        顺序对<strong>新会话</strong>选路生效；健康且已绑定的会话保持粘滞，不会因为改顺序被立刻迁移。
        套餐（Plan）优先于付费（PAYG）；排序<strong>不会</strong>绕过额度、熔断、费用保护，
        把 PAYG 移到顶部也不会越权付费。每次操作提交完整有序序列与当前 revision（CAS）。
      </p>
      <div id="model-pool-status" class="provider-note" style="margin-bottom: 10px;">正在加载候选模型池...</div>
      <div id="model-pool-list" class="provider-controls">
        <p style="color: var(--text-muted); font-size: 13px;">正在加载候选模型池...</p>
      </div>
    </div>

    <!-- Section 3: Sessions and Affinity -->
    <div class="section-title">
      <span>🔗 活跃会话粘滞看板 (Session Stickiness & Cache Affinity)</span>
    </div>
    <div class="card" style="margin-bottom: 28px;">
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>会话 ID</th>
              <th>绑定渠道</th>
              <th>绑定模型</th>
              <th>缓存域 (Cache Domain)</th>
              <th>创建时长</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody id="session-table-body">
            <tr><td colspan="6" style="text-align: center; color: var(--text-muted);">暂无活跃会话</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Section 4: Circuit Breakers & System Stats -->
    <div class="section-title">
      <span>🛡️ 渠道熔断器健康矩阵 (Circuit Breakers)</span>
    </div>
    <div class="card">
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>渠道名称</th>
              <th>熔断状态</th>
              <th>连续错误</th>
              <th>探测计数</th>
              <th>冷却剩余</th>
              <th>健康评价</th>
            </tr>
          </thead>
          <tbody id="breaker-table-body">
            <tr><td colspan="6" style="text-align: center; color: var(--text-muted);">正在加载熔断数据...</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="toast" class="toast">官方额度刷新成功</div>

  <script>
    function showToast(msg, isError) {
      const t = document.getElementById('toast');
      t.innerText = msg;
      if (isError) t.classList.add('error');
      else t.classList.remove('error');
      t.classList.add('show');
      setTimeout(() => {
        t.classList.remove('show');
        t.classList.remove('error');
      }, 3000);
    }

    function escapeHtml(value) {
      return String(value === undefined || value === null ? '' : value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    // 注意：这里列的是 GET /admin/providers 返回的真实 provider id，
    // 不是额度卡片上的 quota_key，也不能拿它去推断共享进程。
    const providerConfirmed = new Map();
    const providerPending = new Map();
    let providerWriteEpoch = 0;
    let providerLoadSeq = 0;
    let healthLoadSeq = 0;
    let lastHealthSuccessTime = 0;

    function normalizeProvider(raw) {
      if (!raw || typeof raw.id !== 'string' || typeof raw.disabled !== 'boolean') return null;
      return {
        id: raw.id,
        disabled: raw.disabled,
        enabled: typeof raw.enabled === 'boolean' ? raw.enabled : !raw.disabled,
        adapter: raw.adapter === undefined || raw.adapter === null ? '' : String(raw.adapter),
        models: Array.isArray(raw.models) ? raw.models.map(m => String(m)) : [],
      };
    }

    function renderProviderControls() {
      const box = document.getElementById('provider-controls');
      if (!box) return;
      const ids = Array.from(providerConfirmed.keys()).sort();
      if (ids.length === 0) {
        box.innerHTML = '<p style="color: var(--text-muted); font-size: 13px;">暂无渠道状态（等待 /admin/providers 返回）</p>';
        return;
      }
      let html = '';
      for (const id of ids) {
        const provider = providerConfirmed.get(id);
        const pending = providerPending.get(id);
        // pending 时用用户刚选中的值，轮询不得覆盖
        const disabled = pending ? pending.disabled : provider.disabled;
        const modelsText = provider.models.length ? provider.models.join(', ') : '-';
        html += `
          <div class="provider-row">
            <div class="provider-main">
              <div class="provider-id">${escapeHtml(id)}</div>
              <div class="provider-meta">adapter: ${escapeHtml(provider.adapter || '-')} · models: ${escapeHtml(modelsText)}</div>
            </div>
            <span class="provider-state ${disabled ? 'is-off' : 'is-on'}">${disabled ? '已停用' : '已启用'}</span>
            <label class="provider-toggle">
              <input type="checkbox" data-provider-id="${escapeHtml(id)}" ${disabled ? 'checked' : ''} ${pending ? 'disabled' : ''} aria-label="${escapeHtml(id)} 停用">
              <span>停用</span>
            </label>
          </div>
        `;
      }
      box.innerHTML = html;
    }

    function applyProviders(rawList) {
      const list = Array.isArray(rawList) ? rawList : [];
      const seen = new Set();
      for (const raw of list) {
        const provider = normalizeProvider(raw);
        if (!provider) continue;
        seen.add(provider.id);
        if (providerPending.has(provider.id)) continue; // 保存中：保留用户选择，不让轮询覆盖
        providerConfirmed.set(provider.id, provider);
      }
      for (const id of Array.from(providerConfirmed.keys())) {
        if (!seen.has(id) && !providerPending.has(id)) providerConfirmed.delete(id);
      }
      renderProviderControls();
    }

    async function saveProviderToggle(checkbox) {
      if (!checkbox || typeof checkbox.getAttribute !== 'function') return;
      const id = checkbox.getAttribute('data-provider-id');
      if (!id || providerPending.has(id)) {
        renderProviderControls(); // 保存中重复点击：恢复禁用态
        return;
      }
      const previous = providerConfirmed.get(id);
      if (!previous) {
        renderProviderControls();
        return;
      }
      const desiredDisabled = !!checkbox.checked;
      if (desiredDisabled === previous.disabled) {
        renderProviderControls();
        return;
      }
      providerPending.set(id, { disabled: desiredDisabled });
      providerWriteEpoch += 1;
      renderProviderControls(); // 保存中禁用该 checkbox
      try {
        const res = await fetch('/admin/providers/' + encodeURIComponent(id), {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ disabled: desiredDisabled }),
        });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const saved = normalizeProvider(await res.json());
        if (!saved || saved.id !== id) throw new Error('响应格式错误');
        providerPending.delete(id);
        providerWriteEpoch += 1; // 作废保存期间起飞的旧读，避免旧状态回灌
        providerConfirmed.set(id, saved); // 以后端持久化后的真实状态为准
        renderProviderControls();
        showToast(saved.id + (saved.disabled ? ' 已停用' : ' 已恢复启用'));
      } catch (err) {
        providerPending.delete(id);
        providerWriteEpoch += 1; // 失败也作废旧读；回滚以 confirmed 为准
        renderProviderControls(); // confirmed 未动 = 回滚到上一次已确认状态
        showToast(id + ' 保存失败，已回滚到上一次确认状态: ' + (err && err.message ? err.message : err), true);
      }
    }

    const providerControlsBox = document.getElementById('provider-controls');
    if (providerControlsBox) {
      providerControlsBox.addEventListener('change', function (event) {
        const target = event && event.target;
        if (!target || typeof target.matches !== 'function' || !target.matches('input[data-provider-id]')) return;
        saveProviderToggle(target);
      });
    }

    // ── 候选模型手动增删 ─────────────────────────────────────────────
    // 只读 GET /admin/model-config；写只发 POST/DELETE 到同一路径。
    // 保存成功 ≠ 生效：页面明确显示「候选已保存，运行中未变」，
    // 发布仍由 staging/stage.sh check → accept → verify → promote 完成。
    const modelConfigState = {
      revision: '',
      running: null,
      candidate: null,
      diff: null,
      candidateError: '',
      initializedFromLive: false,
      loaded: false,
      pending: false,
    };
    let modelWriteEpoch = 0;
    let modelLoadSeq = 0;

    function normalizeModelProviders(raw) {
      if (!Array.isArray(raw)) return null;
      const out = [];
      for (const item of raw) {
        if (!item || typeof item !== 'object') return null;
        if (typeof item.id !== 'string' || !item.id) return null;
        if (!Array.isArray(item.models)) return null;
        out.push({ id: item.id, models: item.models.map(m => String(m)) });
      }
      return out;
    }

    function normalizeModelAliases(raw) {
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
      const out = {};
      for (const [name, rows] of Object.entries(raw)) {
        if (!Array.isArray(rows)) return null;
        const targets = [];
        for (const row of rows) {
          if (!row || typeof row !== 'object') return null;
          if (typeof row.provider !== 'string' || typeof row.model !== 'string') return null;
          targets.push({ provider: row.provider, model: row.model });
        }
        out[name] = targets;
      }
      return out;
    }

    function normalizeExecutionTargets(raw) {
      if (!Array.isArray(raw)) return null;
      const out = [];
      for (const target of raw) {
        if (!target || typeof target !== 'object' || typeof target.id !== 'string'
          || !target.id || typeof target.agent !== 'string' || typeof target.gateway !== 'string'
          || typeof target.model !== 'string' || !target.agent || !target.gateway || !target.model) return null;
        const account = target.account;
        if (!account || typeof account !== 'object' || typeof account.mode !== 'string'
          || !account.mode || !(typeof account.ref === 'string' || account.ref === null)) return null;
        const provider = target.provider === undefined ? null : target.provider;
        const alias = target.alias === undefined ? null : target.alias;
        const capabilities = target.capabilities === undefined ? [] : target.capabilities;
        if (!(typeof provider === 'string' || provider === null)
          || !(typeof alias === 'string' || alias === null)
          || !Array.isArray(capabilities)
          || capabilities.some(capability => typeof capability !== 'string')) return null;
        out.push({
          id: target.id,
          agent: target.agent,
          gateway: target.gateway,
          model: target.model,
          account: { mode: account.mode, ref: account.ref },
          provider,
          capabilities: capabilities.slice(),
          alias,
        });
      }
      return out;
    }

    function normalizeModelPools(raw) {
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
      const out = {};
      for (const [name, ids] of Object.entries(raw)) {
        if (!Array.isArray(ids) || ids.some(id => typeof id !== 'string' || !id)) return null;
        out[name] = ids.slice();
      }
      return out;
    }

    function normalizeModelSide(raw) {
      if (!raw || typeof raw !== 'object') return null;
      const providers = normalizeModelProviders(raw.providers);
      const aliases = normalizeModelAliases(raw.aliases);
      if (!providers || !aliases) return null;
      const hasTargets = Object.prototype.hasOwnProperty.call(raw, 'execution_targets');
      const hasPools = Object.prototype.hasOwnProperty.call(raw, 'model_pools');
      if (hasTargets !== hasPools) return null;
      const executionTargets = hasTargets ? normalizeExecutionTargets(raw.execution_targets) : null;
      const modelPools = hasPools ? normalizeModelPools(raw.model_pools) : null;
      if (hasTargets && (!executionTargets || !modelPools)) return null;
      return { providers, aliases, executionTargets, modelPools };
    }

    function normalizeModelConfig(raw) {
      if (!raw || typeof raw !== 'object') return null;
      if (typeof raw.revision !== 'string' || !raw.revision) return null;
      const running = normalizeModelSide(raw.running);
      const candidate = normalizeModelSide(raw.candidate);
      if (!running || !candidate) return null;
      return {
        revision: raw.revision,
        running,
        candidate,
        diff: raw.diff && typeof raw.diff === 'object' ? raw.diff : null,
        candidateError: typeof raw.candidate_error === 'string' ? raw.candidate_error : '',
        initializedFromLive: raw.candidate_initialized_from_live === true,
      };
    }

    function modelAliasRefs(candidate, providerId) {
      const refs = [];
      for (const [name, targets] of Object.entries(candidate.aliases)) {
        for (const target of targets) {
          if (target.provider === providerId) refs.push(name + ' → ' + target.model);
        }
      }
      return refs;
    }

    // ── 顶部池卡片：按运行中真实配置数据驱动渲染 ────────────────────
    // 数据源固定为 /admin/model-config 的 running（进程启动时真实生效的配置）；
    // 候选只在「候选与运行中不一致」提示里出现，绝不用候选成员冒充运行中。
    const TOP_MODEL_POOLS = [
      { name: 'agentos-superior', membersId: 'top-pool-superior', noteId: 'top-pool-note-superior' },
      { name: 'agentos-subordinate', membersId: 'top-pool-subordinate', noteId: 'top-pool-note-subordinate' },
    ];
    const TOP_MODEL_MEDALS = ['🥇', '🥈', '🥉'];

    function modelSidePool(side, poolName) {
      if (!side || !side.aliases) return null;
      if (!Object.prototype.hasOwnProperty.call(side.aliases, poolName)) return null;
      const rows = side.aliases[poolName];
      return Array.isArray(rows) ? rows : null;
    }

    function canonicalModelSidePool(side, poolName) {
      if (!side || !side.modelPools || !side.executionTargets
        || !Object.prototype.hasOwnProperty.call(side.modelPools, poolName)) return null;
      const targets = new Map(side.executionTargets.map(target => [target.id, target]));
      return side.modelPools[poolName].map(id => targets.get(id) || { id, missing: true });
    }

    function usesCanonicalSubPool(side, poolName) {
      return poolName === 'agentos-subordinate' && canonicalModelSidePool(side, poolName) !== null;
    }

    function canonicalTargetAttributesDiffer(left, right) {
      if (!left || !right || left.missing || right.missing) return true;
      const leftAccount = left.account || {};
      const rightAccount = right.account || {};
      return left.agent !== right.agent
        || left.gateway !== right.gateway
        || left.model !== right.model
        || leftAccount.mode !== rightAccount.mode
        || leftAccount.ref !== rightAccount.ref;
    }

    function canonicalTargetAttributesChanged(left, right) {
      if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) return false;
      const rightById = new Map(right.map(target => [target.id, target]));
      return left.some(target => {
        const counterpart = rightById.get(target.id);
        return counterpart ? canonicalTargetAttributesDiffer(target, counterpart) : false;
      });
    }

    function canonicalDiffSummary(poolName, runningPool, candidatePool) {
      const diff = modelConfigState.diff;
      if (!diff || typeof diff !== 'object') return '';
      const ids = new Set();
      for (const target of (Array.isArray(runningPool) ? runningPool : [])) {
        if (target && typeof target.id === 'string') ids.add(target.id);
      }
      for (const target of (Array.isArray(candidatePool) ? candidatePool : [])) {
        if (target && typeof target.id === 'string') ids.add(target.id);
      }
      const targetChanges = Array.isArray(diff.execution_targets)
        ? diff.execution_targets.filter(row => row && ids.has(row.id)
          && row.changed && typeof row.changed === 'object' && !Array.isArray(row.changed))
        : [];
      const targetText = targetChanges.map(row => {
        const fields = Object.keys(row.changed).join(', ') || '属性';
        return row.id + ' [' + fields + ']';
      });
      const poolChanges = Array.isArray(diff.model_pools)
        ? diff.model_pools.filter(row => row && row.name === poolName
          && (row.reordered || (Array.isArray(row.added) && row.added.length)
            || (Array.isArray(row.removed) && row.removed.length)))
        : [];
      const parts = [];
      if (targetText.length) parts.push('execution_targets：' + targetText.join('、'));
      if (poolChanges.length) {
        const row = poolChanges[0];
        const actions = [];
        if (row.reordered) actions.push('reordered');
        if (Array.isArray(row.added) && row.added.length) actions.push('added');
        if (Array.isArray(row.removed) && row.removed.length) actions.push('removed');
        parts.push('model_pools.' + poolName + '：' + actions.join('/'));
      }
      return parts.join('；');
    }

    function modelPoolsDiffer(left, right, canonical = false) {
      if (!Array.isArray(left) || !Array.isArray(right)) return true;
      if (left.length !== right.length) return true;
      for (let i = 0; i < left.length; i += 1) {
        if (canonical
          ? (left[i].id !== right[i].id || canonicalTargetAttributesDiffer(left[i], right[i]))
          : (left[i].provider !== right[i].provider || left[i].model !== right[i].model)) return true;
      }
      return false;
    }

    function executionTargetAccountText(target) {
      if (!target || target.missing) return '选择策略未知（服务端目标详情缺失；实际账号：任务结果未知）';
      const ref = target.account.ref === null ? '未知' : target.account.ref;
      return target.account.mode + ' / ' + ref + '（实际选中账号：任务结果未知）';
    }

    function executionTargetHtml(target) {
      if (target.missing) {
        return '<div class="model-role" style="color: var(--red);">目标 '
          + escapeHtml(target.id) + '：服务端未返回完整 execution_target 详情。</div>';
      }
      return '<div class="model-name">' + escapeHtml(target.agent) + ' / '
        + escapeHtml(target.gateway) + ' / ' + escapeHtml(target.model) + '</div>'
        + '<div class="model-role">account 选择策略：' + escapeHtml(executionTargetAccountText(target))
        + ' · id：' + escapeHtml(target.id) + '</div>';
    }

    function renderTopModelPools() {
      const running = modelConfigState.running;
      const candidate = modelConfigState.candidate;
      for (const pool of TOP_MODEL_POOLS) {
        const membersBox = document.getElementById(pool.membersId);
        const noteBox = document.getElementById(pool.noteId);
        if (!membersBox && !noteBox) continue;

        const canonical = usesCanonicalSubPool(running, pool.name);
        const runningPool = canonical ? canonicalModelSidePool(running, pool.name) : modelSidePool(running, pool.name);
        let membersHtml;
        if (!running) {
          membersHtml = modelConfigState.loaded
            ? '<div class="model-role" style="color: var(--yellow);">'
              + '运行中模型配置缺失或尚未加载，暂无法展示真实池成员（不会用候选数据代替）。</div>'
            : '<div class="model-role">正在加载…</div>';
        } else if (runningPool === null) {
          membersHtml = '<div class="model-role" style="color: var(--red);">'
            + '运行中配置缺少该模型池，无法展示成员（不会用候选数据代替）。</div>';
        } else if (!runningPool.length) {
          membersHtml = '<div class="model-role" style="color: var(--red);">运行中该模型池为空。</div>';
        } else {
          membersHtml = runningPool.map((target, index) => {
            const medal = TOP_MODEL_MEDALS[index] || '🏅';
            const rowClass = index === 0 ? 'model-row primary' : 'model-row secondary';
            const roleText = index === 0
              ? '运行中第 1 优先级 · 主打'
              : '运行中第 ' + (index + 1) + ' 优先级 · 接替';
            const badge = index === 0
              ? '<span class="status-pill" style="padding: 2px 8px; font-size: 11px;">主打</span>'
              : '<span style="font-size: 11px; color: var(--yellow); font-weight: 600;">接替</span>';
            const memberTitle = canonical
              ? `${medal} ${index + 1}. agent ${escapeHtml(target.agent)} · gateway ${escapeHtml(target.gateway)} · model ${escapeHtml(target.model)}`
              : `${medal} ${index + 1}. ${escapeHtml(target.provider)} / ${escapeHtml(target.model)}`;
            const memberDetail = canonical
              ? `<div class="model-role">account 选择策略：${escapeHtml(executionTargetAccountText(target))} · id ${escapeHtml(target.id)} · ${escapeHtml(roleText)}</div>`
              : `<div class="model-role">${escapeHtml(roleText)}</div>`;
            return `
              <div class="${rowClass}" data-top-pool-member="${escapeHtml(pool.name)}"
                data-top-pool-index="${index}" data-top-pool-source="running">
                <div>
                  <div class="model-name">${memberTitle}</div>
                  ${memberDetail}
                </div>
                ${badge}
              </div>`;
          }).join('');
        }
        if (membersBox) membersBox.innerHTML = membersHtml;

        if (!noteBox) continue;
        let noteText = '';
        let noteColor = 'var(--text-muted)';
        if (running && runningPool && runningPool.length && candidate) {
          const candidatePool = canonical
            ? canonicalModelSidePool(candidate, pool.name)
            : modelSidePool(candidate, pool.name);
          if (modelPoolsDiffer(runningPool, candidatePool, canonical)) {
            const targetAttrsChanged = canonical && canonicalTargetAttributesChanged(runningPool, candidatePool);
            const diffSummary = canonical ? canonicalDiffSummary(pool.name, runningPool, candidatePool) : '';
            noteText = diffSummary
              ? '候选 diff：' + diffSummary + '；发布后生效；上方展示的是运行中成员。'
              : targetAttrsChanged
                ? '候选 execution_targets 的 agent / gateway / model / account 选择策略发生变化，发布后生效；上方展示的是运行中成员。'
                : '候选与运行中不一致，发布后生效；上方展示的是运行中成员。（成员或顺序不同）';
            noteColor = 'var(--yellow)';
          } else {
            noteText = '候选与运行中一致。';
          }
        } else if (running && runningPool && runningPool.length && modelConfigState.candidateError) {
          noteText = '候选不可用，无法对比运行中与候选。';
          noteColor = 'var(--yellow)';
        } else if (running && runningPool && runningPool.length) {
          noteText = '候选尚未加载，暂无法对比。';
        }
        noteBox.innerText = noteText;
        noteBox.style.color = noteColor;
      }
    }

    function renderModelConfig() {
      const statusBox = document.getElementById('model-config-status');
      const listBox = document.getElementById('model-candidate-list');
      const select = document.getElementById('model-provider');
      const addBtn = document.getElementById('model-add-btn');
      const pending = modelConfigState.pending;
      const candidate = modelConfigState.candidate;
      const disabled = pending || !candidate || !!modelConfigState.candidateError;

      if (statusBox) {
        let text;
        if (modelConfigState.candidateError) {
          text = '⚠️ ' + modelConfigState.candidateError;
        } else if (!candidate) {
          text = '正在加载候选模型配置...';
        } else if (modelConfigState.diff && modelConfigState.diff.changed) {
          text = '候选与运行中不同：候选不会热生效，需经 staging/stage.sh check → accept → verify → promote 发布后才会改变承重。';
        } else {
          text = '候选与运行中一致（当前没有待发布的差异）。';
        }
        if (candidate && modelConfigState.initializedFromLive) {
          text += ' 候选文件尚不存在：首次保存会从当前运行配置初始化（只读基线），生产配置不会被修改。';
        }
        if (pending) text = '正在保存候选... ' + text;
        statusBox.innerText = text;
        statusBox.style.color = modelConfigState.candidateError ? 'var(--red)' : 'var(--text-muted)';
      }

      if (select) {
        if (!candidate) {
          select.innerHTML = '';
          select.disabled = true;
        } else {
          const ids = candidate.providers.map(p => p.id);
          const current = String(select.value || '');
          const options = ids.map(id => `<option value="${escapeHtml(id)}">${escapeHtml(id)}</option>`).join('');
          if (select.innerHTML !== options) select.innerHTML = options;
          select.value = ids.includes(current) ? current : (ids.length ? ids[0] : '');
          select.disabled = disabled;
        }
      }

      if (listBox) {
        if (!candidate) {
          listBox.innerHTML = '';
        } else {
          let html = '';
          for (const provider of candidate.providers) {
            const refs = modelAliasRefs(candidate, provider.id);
            const modelsText = provider.models.length ? provider.models.map(m => escapeHtml(m)).join(', ') : '-';
            const refsText = refs.length ? escapeHtml(refs.join('; ')) : '-';
            const buttons = provider.models.map(model => `
              <button type="button" class="btn" data-model-delete="1"
                data-model-provider="${escapeHtml(provider.id)}"
                data-model-name="${escapeHtml(model)}"
                ${pending ? 'disabled' : ''}>删除 ${escapeHtml(model)}</button>
            `).join('');
            html += `
              <div class="provider-row">
                <div class="provider-main">
                  <div class="provider-id">${escapeHtml(provider.id)}</div>
                  <div class="provider-meta">候选模型：${modelsText}</div>
                  <div class="provider-meta">alias 引用：${refsText}</div>
                </div>
                <div class="model-delete-list">${buttons}</div>
              </div>
            `;
          }
          listBox.innerHTML = html || '<p style="color: var(--text-muted); font-size: 13px;">候选配置里还没有 provider。</p>';
        }
      }

      if (addBtn) addBtn.disabled = disabled;
      const nameInput = document.getElementById('model-name');
      const aliasInput = document.getElementById('model-alias');
      if (nameInput) nameInput.disabled = disabled;
      if (aliasInput) aliasInput.disabled = disabled;
      renderTopModelPools();
      renderModelPools();
    }

    function applyModelConfig(normalized) {
      modelConfigState.revision = normalized.revision;
      modelConfigState.running = normalized.running;
      modelConfigState.candidate = normalized.candidate;
      modelConfigState.diff = normalized.diff;
      modelConfigState.candidateError = normalized.candidateError;
      modelConfigState.initializedFromLive = normalized.initializedFromLive;
      modelConfigState.loaded = true;
      renderModelConfig();
    }

    async function loadModelConfig() {
      const epochAtStart = modelWriteEpoch;
      const seqAtStart = modelLoadSeq += 1;
      try {
        const res = await fetch('/admin/model-config');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        // 请求飞行期间有保存，或已有更新的轮询 ⇒ 丢弃这份可能过期的读
        if (epochAtStart !== modelWriteEpoch || seqAtStart !== modelLoadSeq) return;
        if (data && typeof data.candidate_error === 'string' && data.candidate_error) {
          modelConfigState.candidateError = data.candidate_error;
          modelConfigState.revision = typeof data.revision === 'string' ? data.revision : '';
          modelConfigState.candidate = null;
          modelConfigState.running = normalizeModelSide(data.running);
          modelConfigState.diff = null;
          modelConfigState.initializedFromLive = data.candidate_initialized_from_live === true;
          modelConfigState.loaded = true;
          renderModelConfig();
          return;
        }
        const normalized = normalizeModelConfig(data);
        if (!normalized) throw new Error('响应格式错误');
        applyModelConfig(normalized);
      } catch (err) {
        console.error('模型候选加载失败', err);
        modelConfigState.loaded = true; // 请求已结束：running 缺失是确凿状态，而非仍在加载
        if (!modelConfigState.candidate) {
          modelConfigState.candidateError = '模型候选加载失败：' + (err && err.message ? err.message : err);
          renderModelConfig();
        }
      }
    }

    async function modelConfigWrite(method, payload, successMessage, path) {
      const requestPath = path || '/admin/model-config';
      modelConfigState.pending = true;
      modelWriteEpoch += 1; // 作废保存期间起飞的旧读
      renderModelConfig();
      try {
        const res = await fetch(requestPath, {
          method,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        let data = null;
        try { data = await res.json(); } catch (parseErr) { data = null; }
        if (res.status === 409) {
          modelConfigState.pending = false;
          modelWriteEpoch += 1;
          renderModelConfig();
          showToast('候选已被其他修改（revision 冲突），正在刷新，请重试', true);
          await loadModelConfig();
          return false;
        }
        if (!res.ok) {
          const detail = data && typeof data.detail === 'string' ? data.detail : ('HTTP ' + res.status);
          modelConfigState.pending = false;
          modelWriteEpoch += 1;
          renderModelConfig();
          showToast('保存失败：' + detail, true);
          return false;
        }
        const normalized = normalizeModelConfig(data);
        if (!normalized) {
          // 2xx 但形状不对 ⇒ 不能假成功；保持上一份已确认的候选状态。
          modelConfigState.pending = false;
          modelWriteEpoch += 1;
          renderModelConfig();
          showToast('保存响应格式错误，候选状态未确认，请刷新后核对', true);
          return false;
        }
        modelConfigState.pending = false;
        modelWriteEpoch += 1; // 作废保存期间起飞的旧读
        applyModelConfig(normalized);
        if (requestPath === '/admin/model-config') {
          const nameInput = document.getElementById('model-name');
          if (nameInput) nameInput.value = '';
        }
        showToast(successMessage);
        return true;
      } catch (err) {
        modelConfigState.pending = false;
        modelWriteEpoch += 1;
        renderModelConfig();
        showToast('保存失败：' + (err && err.message ? err.message : err), true);
        return false;
      }
    }

    async function submitModelAdd(event) {
      if (event && typeof event.preventDefault === 'function') event.preventDefault();
      if (modelConfigState.pending) {
        showToast('保存中，请稍候', true);
        return;
      }
      const providerInput = document.getElementById('model-provider');
      const modelInput = document.getElementById('model-name');
      const aliasInput = document.getElementById('model-alias');
      const provider = providerInput ? String(providerInput.value || '').trim() : '';
      const model = modelInput ? String(modelInput.value || '').trim() : '';
      const alias = aliasInput ? String(aliasInput.value || '').trim() : '';
      if (!provider || !model || !alias) {
        showToast('请填写 provider、模型名与客户端 alias', true);
        return;
      }
      if (!modelConfigState.candidate || !modelConfigState.revision) {
        showToast('候选尚未加载，无法保存', true);
        return;
      }
      await modelConfigWrite(
        'POST',
        { provider, model, alias, revision: modelConfigState.revision },
        '候选已保存，运行中未变',
      );
    }

    async function handleModelListClick(event) {
      const target = event && event.target;
      const button = target && typeof target.closest === 'function'
        ? target.closest('button[data-model-delete]')
        : null;
      if (!button) return;
      if (modelConfigState.pending) {
        showToast('保存中，请稍候', true);
        return;
      }
      if (!modelConfigState.candidate || !modelConfigState.revision) {
        showToast('候选尚未加载，无法删除', true);
        return;
      }
      const provider = button.getAttribute('data-model-provider') || '';
      const model = button.getAttribute('data-model-name') || '';
      if (!provider || !model) return;
      await modelConfigWrite(
        'DELETE',
        { provider, model, revision: modelConfigState.revision },
        '已从候选删除 ' + provider + '/' + model + '，运行中未变',
      );
    }

    const modelAddForm = document.getElementById('model-add-form');
    if (modelAddForm) modelAddForm.addEventListener('submit', submitModelAdd);
    const modelListBox = document.getElementById('model-candidate-list');
    if (modelListBox) modelListBox.addEventListener('click', handleModelListClick);

    // ── Super / Sub 角色池：有序成员的增删与排序 ─────────────────────
    // 每次操作都把**完整有序序列** + 当前 revision PUT 到固定路径；
    // 成功只用服务端返回的确认态更新，失败不改本地状态。删除/排序只改
    // alias 成员，不调用 DELETE /admin/model-config（那会删全局模型）。
    const MODEL_POOLS = [
      {
        name: 'agentos-superior',
        label: 'Super（agentos-superior）',
        description: '架构设计、顶层规划、冲突裁决与高风险安全审验。',
      },
      {
        name: 'agentos-subordinate',
        label: 'Sub（agentos-subordinate）',
        description: '单点实现、重构、单测与自治自愈循环。',
      },
    ];
    const modelPoolAddSelection = new Map();

    function modelPoolIsCanonical(poolName) {
      const candidate = modelConfigState.candidate;
      return poolName === 'agentos-subordinate' && !!candidate && !!candidate.modelPools
        && Object.prototype.hasOwnProperty.call(candidate.modelPools, poolName);
    }

    function modelPoolTargets(poolName) {
      const candidate = modelConfigState.candidate;
      if (!candidate) return null;
      if (modelPoolIsCanonical(poolName)) {
        const ids = candidate.modelPools[poolName];
        if (!Array.isArray(ids) || !candidate.executionTargets) return null;
        const byId = new Map(candidate.executionTargets.map(target => [target.id, target]));
        return ids.map(id => byId.get(id) || { id, missing: true });
      }
      if (!candidate.aliases) return null;
      if (!Object.prototype.hasOwnProperty.call(candidate.aliases, poolName)) return null;
      const rows = candidate.aliases[poolName];
      return Array.isArray(rows) ? rows : null;
    }

    function modelPoolCandidateOptions() {
      const candidate = modelConfigState.candidate;
      if (!candidate) return [];
      const options = [];
      for (const provider of candidate.providers) {
        for (const model of provider.models) {
          options.push({ provider: provider.id, model });
        }
      }
      options.sort((a, b) => {
        if (a.provider !== b.provider) return a.provider < b.provider ? -1 : 1;
        return a.model < b.model ? -1 : (a.model > b.model ? 1 : 0);
      });
      return options;
    }

    function modelPoolOptionValue(provider, model) {
      return JSON.stringify([String(provider), String(model)]);
    }

    function parseModelPoolOptionValue(raw) {
      let parsed;
      try {
        parsed = JSON.parse(String(raw || ''));
      } catch (err) {
        return null;
      }
      if (!Array.isArray(parsed) || parsed.length !== 2) return null;
      if (typeof parsed[0] !== 'string' || typeof parsed[1] !== 'string') return null;
      if (!parsed[0] || !parsed[1]) return null;
      return { provider: parsed[0], model: parsed[1] };
    }

    function renderModelPools() {
      const statusBox = document.getElementById('model-pool-status');
      const listBox = document.getElementById('model-pool-list');
      const pending = modelConfigState.pending;
      const candidate = modelConfigState.candidate;
      const disabled = pending || !candidate || !!modelConfigState.candidateError;

      if (statusBox) {
        let text;
        if (modelConfigState.candidateError) {
          text = '⚠️ ' + modelConfigState.candidateError;
        } else if (!candidate) {
          text = '正在加载候选模型池...';
        } else {
          text = '顺序只对新会话选路生效；健康已绑定会话保持粘滞；套餐优先于付费，排序不绕过额度、熔断与费用保护。';
        }
        if (pending) text = '正在保存候选... ' + text;
        statusBox.innerText = text;
        statusBox.style.color = modelConfigState.candidateError ? 'var(--red)' : 'var(--text-muted)';
      }

      if (!listBox) return;
      if (!candidate) {
        listBox.innerHTML = '';
        return;
      }

      const options = modelPoolCandidateOptions()
        .map(option => `<option value="${escapeHtml(modelPoolOptionValue(option.provider, option.model))}">`
          + `${escapeHtml(option.provider)} / ${escapeHtml(option.model)}</option>`)
        .join('');
      const canonicalOptions = (candidate.executionTargets || []).slice()
        .sort((left, right) => left.id.localeCompare(right.id))
        .map(target => `<option value="target:${escapeHtml(target.id)}">`
          + `${escapeHtml(target.id)} · ${escapeHtml(target.agent)} / ${escapeHtml(target.gateway)} / ${escapeHtml(target.model)}</option>`)
        .join('');

      let html = '';
      for (const pool of MODEL_POOLS) {
        const canonical = modelPoolIsCanonical(pool.name);
        const targets = modelPoolTargets(pool.name);
        html += `
          <div class="provider-row" style="display:block; margin-bottom:16px;">
            <div class="provider-main">
              <div class="provider-id">${escapeHtml(pool.label)}</div>
              <div class="provider-meta">${escapeHtml(pool.description)}</div>
            </div>`;
        if (targets === null) {
          html += `
              <div class="provider-meta" style="color:var(--red); margin-top:8px;">
                候选配置中缺少该模型池；接口不会自动新建池。请先通过上方模型新增表单登记 alias 并发布候选。
              </div>`;
        } else if (!targets.length) {
          html += `
              <div class="provider-meta" style="color:var(--red); margin-top:8px;">
                池为空；接口要求至少保留一个成员。
              </div>`;
        } else {
          targets.forEach((target, index) => {
            const first = index === 0;
            const last = index === targets.length - 1;
            const only = targets.length === 1;
            const buttonDisabled = (when) => (when || disabled ? 'disabled' : '');
            const memberTitle = canonical
              ? `${index + 1}. ${escapeHtml(target.id)}`
              : `${index + 1}. ${escapeHtml(target.provider)} / ${escapeHtml(target.model)}`;
            const memberMeta = canonical
              ? `<div class="provider-meta">agent ${escapeHtml(target.agent || '未知')} · gateway ${escapeHtml(target.gateway || '未知')} · model ${escapeHtml(target.model || '未知')} · account 选择策略 ${escapeHtml(executionTargetAccountText(target))}</div>`
              : '';
            html += `
              <div class="provider-row" data-pool-member="${escapeHtml(pool.name)}" data-pool-index="${index}">
                <div class="provider-main">
                  <div class="provider-id">${memberTitle}</div>
                  ${memberMeta}
                </div>
                <div class="model-delete-list">
                  <button type="button" class="btn" data-pool-action="top"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(first)}>置顶</button>
                  <button type="button" class="btn" data-pool-action="up"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(first)}>上移</button>
                  <button type="button" class="btn" data-pool-action="down"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(last)}>下移</button>
                  <button type="button" class="btn" data-pool-action="bottom"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(last)}>置底</button>
                  <button type="button" class="btn" data-pool-action="remove"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(only)}>移除</button>
                </div>
              </div>`;
          });
        }
        html += `
            <div class="model-form" style="margin-top:10px;">
              <label class="model-field">添加到 ${escapeHtml(pool.label)}
                <select data-pool-add-select="${escapeHtml(pool.name)}" ${disabled ? 'disabled' : ''}>
                  <option value="">${canonical ? '选择统一执行目标' : '选择候选已有模型'}</option>${canonical ? canonicalOptions : options}
                </select>
              </label>
              <button type="button" class="btn btn-primary" data-pool-add="${escapeHtml(pool.name)}"
                ${disabled || targets === null ? 'disabled' : ''}>添加到池尾</button>
            </div>
          </div>`;
      }
      listBox.innerHTML = html;
    }

    async function submitModelPoolWrite(poolName, targets) {
      if (modelConfigState.pending) {
        showToast('保存中，请稍候', true);
        return false;
      }
      if (!modelConfigState.candidate || !modelConfigState.revision) {
        showToast('候选尚未加载，无法保存模型池', true);
        return false;
      }
      return modelConfigWrite(
        'PUT',
        { pool: poolName, targets, revision: modelConfigState.revision },
        '候选已保存，运行中未变，验收发布后生效',
        '/admin/model-config/pools',
      );
    }

    async function applyModelPoolAction(poolName, action, index) {
      if (modelConfigState.pending) {
        showToast('保存中，请稍候', true);
        return;
      }
      const targets = modelPoolTargets(poolName);
      if (!targets) {
        showToast('候选尚未加载或缺少该模型池，无法保存', true);
        return;
      }
      if (!Number.isInteger(index) || index < 0 || index >= targets.length) return;
      const canonical = modelPoolIsCanonical(poolName);
      const next = canonical
        ? targets.map(target => target.id)
        : targets.map(target => ({ provider: target.provider, model: target.model }));
      if (action === 'remove') {
        if (next.length <= 1) {
          showToast('模型池至少保留一个成员', true);
          return;
        }
        next.splice(index, 1);
      } else if (action === 'up') {
        if (index === 0) return;
        [next[index - 1], next[index]] = [next[index], next[index - 1]];
      } else if (action === 'down') {
        if (index === next.length - 1) return;
        [next[index], next[index + 1]] = [next[index + 1], next[index]];
      } else if (action === 'top') {
        if (index === 0) return;
        const [item] = next.splice(index, 1);
        next.unshift(item);
      } else if (action === 'bottom') {
        if (index === next.length - 1) return;
        const [item] = next.splice(index, 1);
        next.push(item);
      } else {
        return;
      }
      await submitModelPoolWrite(poolName, next);
    }

    async function submitModelPoolAdd(poolName) {
      if (modelConfigState.pending) {
        showToast('保存中，请稍候', true);
        return;
      }
      const targets = modelPoolTargets(poolName);
      if (!targets) {
        showToast('候选尚未加载或缺少该模型池，无法保存', true);
        return;
      }
      const canonical = modelPoolIsCanonical(poolName);
      const rawSelection = modelPoolAddSelection.get(poolName) || '';
      const chosen = canonical
        ? (rawSelection.startsWith('target:') ? { id: rawSelection.slice(7) } : null)
        : parseModelPoolOptionValue(rawSelection);
      if (!chosen) {
        showToast(canonical ? '请选择统一执行目标' : '请选择候选里已有的 provider/model', true);
        return;
      }
      if (canonical
        ? targets.some(target => target.id === chosen.id)
        : targets.some(target => target.provider === chosen.provider && target.model === chosen.model)) {
        showToast('该成员已在模型池中', true);
        return;
      }
      const next = canonical
        ? targets.map(target => target.id)
        : targets.map(target => ({ provider: target.provider, model: target.model }));
      next.push(canonical ? chosen.id : chosen);
      const ok = await submitModelPoolWrite(poolName, next);
      if (ok) modelPoolAddSelection.delete(poolName);
    }

    function handleModelPoolSelectChange(event) {
      const target = event && event.target;
      if (!target || typeof target.getAttribute !== 'function') return;
      const poolName = target.getAttribute('data-pool-add-select');
      if (!poolName) return;
      modelPoolAddSelection.set(poolName, String(target.value || ''));
    }

    async function handleModelPoolClick(event) {
      const target = event && event.target;
      if (!target || typeof target.closest !== 'function') return;
      const actionButton = target.closest('button[data-pool-action]');
      if (actionButton) {
        const poolName = actionButton.getAttribute('data-pool-name') || '';
        const action = actionButton.getAttribute('data-pool-action') || '';
        const index = Number(actionButton.getAttribute('data-pool-index'));
        if (!poolName || !action) return;
        await applyModelPoolAction(poolName, action, index);
        return;
      }
      const addButton = target.closest('button[data-pool-add]');
      if (!addButton) return;
      const poolName = addButton.getAttribute('data-pool-add') || '';
      if (!poolName) return;
      await submitModelPoolAdd(poolName);
    }

    const modelPoolListBox = document.getElementById('model-pool-list');
    if (modelPoolListBox) {
      modelPoolListBox.addEventListener('change', handleModelPoolSelectChange);
      modelPoolListBox.addEventListener('click', handleModelPoolClick);
    }

    let quotaLoadSeq = 0;

    function isRefreshEntryOk(status) {
      return typeof status === 'string' && /^ok(?:\\b|\\(|$)/i.test(status.trim());
    }

    async function refreshQuotas() {
      try {
        const res = await fetch('/admin/quota/refresh', { method: 'POST' });
        let data = null;
        try { data = await res.json(); } catch (parseErr) { data = null; }
        if (!res.ok) {
          const detail = data && typeof data.detail === 'string' ? data.detail : ('HTTP ' + res.status);
          throw new Error(detail);
        }
        const refreshMap = data && data.refresh && typeof data.refresh === 'object' && !Array.isArray(data.refresh)
          ? data.refresh
          : null;
        if (!refreshMap) {
          throw new Error('响应格式错误');
        }
        const entries = Object.entries(refreshMap);
        const failed = entries.filter(([, status]) => !isRefreshEntryOk(status));
        if (failed.length > 0 && failed.length < entries.length) {
          const preview = failed.slice(0, 2).map(([k, v]) => `${k}: ${v}`).join('; ');
          showToast(`官方额度部分刷新失败 (${failed.length}/${entries.length}): ${preview}`, true);
        } else if (failed.length > 0) {
          const preview = failed.slice(0, 2).map(([k, v]) => `${k}: ${v}`).join('; ');
          showToast(`官方额度刷新失败: ${preview}`, true);
        } else {
          showToast('官方额度刷新成功');
        }
        await loadAllData();
      } catch (e) {
        const msg = e && e.message ? e.message : String(e);
        showToast('刷新失败: ' + msg, true);
      }
    }

    function formatTime(seconds) {
      if (seconds === null || seconds === undefined || typeof seconds !== 'number' || !Number.isFinite(seconds)) {
        return '未知';
      }
      if (seconds <= 0) return '已重置';
      const h = Math.floor(seconds / 3600);
      const m = Math.floor((seconds % 3600) / 60);
      const s = Math.floor(seconds % 60);
      if (h > 0) return `${h}h ${m}m ${s}s`;
      return `${m}m ${s}s`;
    }

    function formatQuotaNum(value) {
      if (typeof value !== 'number' || !Number.isFinite(value)) return '-';
      if (Number.isInteger(value)) return String(value);
      return value.toFixed(4).replace(/\\.?0+$/, '');
    }

    function isUnavailableSource(source) {
      if (source === null || source === undefined) return false;
      const s = String(source).trim().toLowerCase();
      return s === 'official_unavailable' || s === 'unknown' || s === 'unavailable';
    }

    function windowRemainingFraction(w) {
      if (!w || typeof w !== 'object') return null;
      if (isUnavailableSource(w.source)) return null;
      if (typeof w.official_percent === 'number' && Number.isFinite(w.official_percent)) {
        return Math.max(0, Math.min(1, 1 - w.official_percent / 100));
      }
      if (typeof w.headroom === 'number' && Number.isFinite(w.headroom)) {
        return Math.max(0, Math.min(1, w.headroom));
      }
      if (typeof w.limit === 'number' && Number.isFinite(w.limit) && w.limit > 0
          && typeof w.used === 'number' && Number.isFinite(w.used)) {
        return Math.max(0, Math.min(1, (w.limit - w.used) / w.limit));
      }
      return null;
    }

    function renderWindowListHtml(windows) {
      if (!Array.isArray(windows) || windows.length === 0) return '';
      return windows.map(w => {
        const winName = escapeHtml((w && w.window) || '-');
        const sourceText = escapeHtml((w && w.source) || 'unknown');
        const staleTag = w && w.stale ? ' · 已过期' : '';
        const remFrac = windowRemainingFraction(w);
        let usageText;
        if (remFrac === null) {
          usageText = '读数未知';
        } else if (typeof w.official_percent === 'number' && Number.isFinite(w.official_percent)) {
          usageText = `已用 ${w.official_percent}% · 余 ${Math.round(remFrac * 100)}%`;
        } else if (typeof w.limit === 'number' && Number.isFinite(w.limit) && w.limit > 0 && typeof w.used === 'number') {
          usageText = `已用 ${formatQuotaNum(w.used)}/${formatQuotaNum(w.limit)} · 余 ${Math.round(remFrac * 100)}%`;
        } else {
          usageText = `余 ${Math.round(remFrac * 100)}%`;
        }
        const resetText = '重置 ' + formatTime(w ? w.reset_in_s : null);
        return `
          <div class="quota-win-row">
            <span>${winName}: ${usageText}</span>
            <span>${resetText} · ${sourceText}${staleTag}</span>
          </div>`;
      }).join('');
    }

    function renderQuotaProviders(providers) {
      const quotaCards = document.getElementById('quota-cards');
      if (!quotaCards) return;
      const entries = providers && typeof providers === 'object' ? Object.entries(providers) : [];
      if (entries.length === 0) {
        quotaCards.innerHTML = '<div class="card">暂无渠道信息</div>';
        return;
      }
      let qHtml = '';
      for (const [name, p] of entries) {
        const windows = p && Array.isArray(p.windows) ? p.windows : [];
        const billing = p && p.billing ? String(p.billing).toUpperCase() : '-';
        const cacheDomain = p && p.cache_domain ? String(p.cache_domain) : '-';
        const unmetered = Boolean(p && p.metered === false) || windows.length === 0;
        const validFracs = windows.map(windowRemainingFraction).filter(v => v !== null);
        const anyStale = Boolean(p && p.stale) || windows.some(w => Boolean(w && w.stale));

        let barWidth = 0;
        let fillClass = 'fill-unknown';
        let headroomLabel = '未知';
        let statusSummary = '未知';
        let resetSummary = '未知';

        if (unmetered) {
          headroomLabel = '未知（未计量）';
          statusSummary = billing === 'PAYG' ? '按量计费 (PAYG) · 无额度窗' : '未计量（无额度窗）';
          resetSummary = '-';
        } else if (validFracs.length < windows.length) {
          // 一窗有余量不能证明整体有余量；逐窗详情仍保留已有读数。
          const partiallyKnown = validFracs.length > 0;
          headroomLabel = partiallyKnown ? '未知（部分窗口无读数）'
            : anyStale ? '未知（已过期）' : '未知（无有效读数）';
          statusSummary = partiallyKnown ? '部分窗口读数未知' : '读数未知';
          if (anyStale) statusSummary += ' · 已过期';
          const firstKnownReset = windows.find(w => w && typeof w.reset_in_s === 'number' && Number.isFinite(w.reset_in_s));
          resetSummary = firstKnownReset ? formatTime(firstKnownReset.reset_in_s) : '未知';
        } else {
          const minFrac = Math.min(...validFracs);
          const percent = Math.round(minFrac * 100);
          barWidth = percent;
          if (anyStale) {
            fillClass = percent < 15 ? 'fill-red' : 'fill-stale';
            statusSummary = percent < 15 ? '紧缺（已过期）' : '已过期';
            headroomLabel = `${percent}%（已过期）`;
          } else {
            if (percent < 15) {
              fillClass = 'fill-red';
              statusSummary = '紧缺';
            } else if (percent < 40) {
              fillClass = 'fill-yellow';
              statusSummary = '偏低';
            } else {
              fillClass = 'fill-green';
              statusSummary = '正常';
            }
            headroomLabel = `${percent}%`;
          }
          const knownResets = windows
            .map(w => w && w.reset_in_s)
            .filter(v => typeof v === 'number' && Number.isFinite(v));
          resetSummary = knownResets.length > 0 ? formatTime(Math.min(...knownResets)) : '未知';
        }

        const winListHtml = renderWindowListHtml(windows);
        const noteHtml = p && p.note
          ? `<div class="provider-meta" style="margin-top: 6px;">${escapeHtml(p.note)}</div>`
          : '';

        qHtml += `
          <div class="card quota-card">
            <div class="quota-name">
              <span>${escapeHtml(name)}</span>
              <span style="font-size: 11px; padding: 2px 6px; border-radius: 4px; background: rgba(255,255,255,0.06);">${escapeHtml(billing)}</span>
            </div>
            <div class="quota-meta">域: ${escapeHtml(cacheDomain)}</div>
            <div class="progress-bar-wrap">
              <div class="progress-bar-fill ${fillClass}" style="width: ${barWidth}%;"></div>
            </div>
            <div class="quota-stats">
              <div>余量水位: <span class="stat-val">${headroomLabel}</span></div>
              <div>状态: <span class="stat-val">${statusSummary}</span></div>
            </div>
            <div class="quota-stats" style="margin-top: 6px; color: var(--text-muted);">
              <div>最近重置:</div>
              <div class="stat-val">${resetSummary}</div>
            </div>
            ${winListHtml ? `<div class="quota-windows">${winListHtml}</div>` : ''}
            ${noteHtml}
          </div>
        `;
      }
      quotaCards.innerHTML = qHtml;
    }

    function renderAccountPools(accountPools) {
      const box = document.getElementById('account-pools');
      if (!box) return;
      const entries = accountPools && typeof accountPools === 'object' ? Object.entries(accountPools) : [];
      if (entries.length === 0) {
        box.innerHTML = '<div class="card" style="color: var(--text-muted); font-size: 13px;">当前无模型内多账户池配置</div>';
        return;
      }
      let html = '';
      for (const [providerId, pool] of entries) {
        const p = pool && typeof pool === 'object' ? pool : {};
        const managed = p.managed === true;
        const group = p.group ? String(p.group) : '-';
        const model = p.model ? String(p.model) : '-';
        const policy = p.policy ? String(p.policy) : '-';
        const poolNote = p.note ? String(p.note) : '';
        const accounts = Array.isArray(p.accounts) ? p.accounts : [];

        const statePill = managed
          ? '<span class="acc-state is-ok">已接管本地调度</span>'
          : '<span class="acc-state is-muted">CPA 原生调度／未接管账户绑定</span>';

        const unmanagedHint = managed
          ? ''
          : '<div class="provider-meta" style="margin-bottom: 8px;">调度说明：CPA 原生调度／未接管账户绑定（网关不追踪单账号本地 sticky 绑定）</div>';

        const noteHtml = poolNote
          ? `<div class="provider-meta" style="margin-bottom: 8px;">备注：${escapeHtml(poolNote)}</div>`
          : '';

        let bodyHtml = '';
        if (accounts.length === 0) {
          bodyHtml = managed
            ? '<div class="provider-meta">暂无账户状态记录</div>'
            : '<div class="provider-meta">CPA 原生调度／未接管账户绑定 · 无本地账号明细</div>';
        } else {
          const rowsHtml = accounts.map(acc => {
            const a = acc && typeof acc === 'object' ? acc : {};
            const accId = escapeHtml(a.id || '-');
            const eligibleBadge = a.eligible === true
              ? '<span class="acc-state is-ok">可选</span>'
              : '<span class="acc-state is-off">不可选</span>';
            const staleBadge = a.stale
              ? ' <span class="acc-state is-warn">已过期</span>'
              : '';
            const accountReasons = {disabled: '已禁用', invalid: '认证无效', quota_exhausted: '额度耗尽', model_unavailable: '该模型暂不可用', cooldown: '冷却中', unknown: '额度未知', ready: '健康可用', unmanaged: '未接管'};
            const reasonText = escapeHtml(accountReasons[a.reason] || a.reason || '-');
            const accNoteHtml = a.note
              ? `<div class="provider-meta">${escapeHtml(a.note)}</div>`
              : '';

            let remHtml;
            if (typeof a.remaining_fraction === 'number' && Number.isFinite(a.remaining_fraction)) {
              const pct = Math.round(Math.max(0, Math.min(1, a.remaining_fraction)) * 100);
              if (a.stale) {
                remHtml = `<span class="acc-state is-warn">${pct}%（已过期）</span>`;
              } else if (pct < 15) {
                remHtml = `<span class="acc-state is-off">${pct}%（紧缺）</span>`;
              } else if (pct < 40) {
                remHtml = `<span class="acc-state is-warn">${pct}%（偏低）</span>`;
              } else {
                remHtml = `<span class="acc-state is-ok">${pct}%（充足）</span>`;
              }
            } else {
              remHtml = a.stale
                ? '<span class="acc-state is-warn">未知（已过期）</span>'
                : '<span class="acc-state is-muted">未知</span>';
            }

            const windowsHtml = Array.isArray(a.windows) && a.windows.length > 0
              ? `<div class="acc-win-list">${renderWindowListHtml(a.windows)}</div>`
              : '<span style="color: var(--text-muted);">无窗口读数</span>';

            let cooldownText = '无';
            if (typeof a.cooldown_remaining_s === 'number' && Number.isFinite(a.cooldown_remaining_s) && a.cooldown_remaining_s > 0) {
              cooldownText = '冷却 ' + formatTime(a.cooldown_remaining_s);
            } else if (a.cooldown_until !== null && a.cooldown_until !== undefined && a.cooldown_until !== '' && a.cooldown_until !== 0 && a.cooldown_remaining_s !== 0) {
              cooldownText = '冷却至 ' + escapeHtml(String(a.cooldown_until));
            }

            const bindingsText = managed
              ? (typeof a.bindings === 'number' && Number.isFinite(a.bindings) ? String(a.bindings) : '0')
              : '未接管';

            return `
              <tr>
                <td><strong>${accId}</strong></td>
                <td>${eligibleBadge}${staleBadge}</td>
                <td>${reasonText}${accNoteHtml}</td>
                <td>${remHtml}</td>
                <td>${windowsHtml}</td>
                <td>${cooldownText}</td>
                <td>${bindingsText}</td>
              </tr>`;
          }).join('');

          bodyHtml = `
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>账户 ID</th>
                    <th>可选状态</th>
                    <th>原因</th>
                    <th>余量</th>
                    <th>窗口明细</th>
                    <th>冷却</th>
                    <th>绑定数</th>
                  </tr>
                </thead>
                <tbody>${rowsHtml}</tbody>
              </table>
            </div>`;
        }

        html += `
          <div class="card account-pool-card">
            <div class="account-pool-header">
              <div>
                <div class="provider-id">${escapeHtml(providerId)}</div>
                <div class="provider-meta">group: ${escapeHtml(group)} · model: ${escapeHtml(model)} · policy: ${escapeHtml(policy)}</div>
              </div>
              ${statePill}
            </div>
            ${unmanagedHint}
            ${noteHtml}
            ${bodyHtml}
          </div>`;
      }
      box.innerHTML = html;
    }

    let externalSubLoadSeq = 0;
    function externalText(id, text) {
      const element = document.getElementById(id);
      if (element) element.textContent = text;
    }
    function externalTime(value) {
      return typeof value === 'number' && Number.isFinite(value) && value > 0
        ? new Date(value * 1000).toLocaleString() : '未知';
    }
    async function loadExternalSub() {
      const box = document.getElementById('external-sub-status');
      if (!box) return;
      const seq = ++externalSubLoadSeq;
      try {
        const response = await fetch('/admin/external-sub', { cache: 'no-store' });
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const data = await response.json();
        if (seq !== externalSubLoadSeq) return;
        if (!data || typeof data.configured !== 'boolean') throw new Error('状态格式错误');
        const runs = Array.isArray(data.recent_runs) ? data.recent_runs : [];
        box.textContent = (data.configured ? '外部原生 Sub：' + data.label : '外部 Sub 未配置')
          + '\\n通道：SeatMux → ' + (data.native_cli || '未知') + ' / ' + (data.agent || '未知')
          + '\\n请求模型：' + (data.requested_model || '未知') + '；实际 served model：' + (data.served_model || '未知')
          + '\\n任务结果 selected_account：' + (data.selected_account || '未知')
          + '\\n入口：' + (data.ready ? '已就绪（真实配额/认证以任务结果为准；失败不自动跨目标重放）' : (data.error || '未知'));
        const accounts = Array.isArray(data.accounts) ? data.accounts : [];
        externalText('external-sub-accounts', !data.configured ? '外部 Sub 未配置，账号未知'
          : data.error && data.error !== 'no_enabled_accounts' ? '账号状态未知：' + data.error
          : '启用账号：' + (Number.isInteger(data.enabled_accounts) ? data.enabled_accounts : '未知')
            + '\\n' + accounts.map(a => a.name + ' · ' + (a.max_parallel === 0 ? '不设账号并发上限' : Number.isInteger(a.max_parallel) && a.max_parallel > 0 ? '并发上限 ' + a.max_parallel : '并发上限未知')).join('\\n')
            + '\\n选号、租约与工作区隔离由 SeatMux 负责');
        const q = data.quota;
        externalText('external-sub-quota', !q ? '官方额度未知（未取得有效快照）'
          : '来源：' + (q.source || '未知') + ' · ' + (q.group || '未知')
            + '\\n新鲜账号：' + q.fresh_accounts + '；过期：' + q.stale_accounts + '；未知：' + q.unknown_accounts
            + '\\n最佳可用账号余量：' + (typeof q.best_headroom === 'number' && Number.isFinite(q.best_headroom) && q.best_headroom >= 0 && q.best_headroom <= 1 ? Math.round(q.best_headroom * 100) + '%' : '未知')
            + '\\n最近观测：' + externalTime(q.last_observed_at)
            + '\\n只读快照，不在页面刷新时调用厂商；余量不等于实时生成可用');
        externalText('external-sub-runs', (runs.length ? runs.map(r => r.status + ' / native exit ' + r.native_exit_code
          + '\\nselected_account：' + (r.selected_account || '未知') + '（记录账号：' + (r.account || '未知') + '） · ' + r.model
          + '\\n完成：' + externalTime(r.finished)).join('\\n\\n') : '尚无该模型任务记录，结果未知')
          + '\\n\\n' + (data.history_source || '历史来源未知')
          + '\\n当前原生任务活动：未知（账号租约不包含模型，不能据此推断；失败不自动跨目标重放）');
      } catch (error) {
        if (seq !== externalSubLoadSeq) return;
        box.textContent = '外部 Sub 状态读取失败：' + error.message + '；不能据此认定 Hydrogen 可用';
        for (const id of ['external-sub-accounts', 'external-sub-quota', 'external-sub-runs']) {
          externalText(id, '外部 Sub 状态未知：读取失败；上次数据不代表当前状态');
        }
      }
    }

    function markHealthUnknown(message) {
      for (const id of ['current-models', 'recent-models', 'sys-status-text']) {
        const element = document.getElementById(id);
        if (element) element.innerText = message;
      }
      for (const [id, label] of [['session-table-body', '绑定'], ['breaker-table-body', '熔断']]) {
        const element = document.getElementById(id);
        if (element) element.innerHTML = '<tr><td colspan="6" style="color: var(--text-muted);">'
          + escapeHtml(message) + '；当前' + label + '状态未知</td></tr>';
      }
      const status = document.getElementById('sys-status');
      if (status) status.style.color = 'var(--text-muted)';
    }

    async function loadAllData() {
      loadExternalSub();
      // 渠道开关只读；与额度/健康分开，避免 /admin/providers 故障拖垮既有图表
      const providerEpochAtStart = providerWriteEpoch;
      const providerLoadSeqAtStart = providerLoadSeq += 1;
      const providersPromise = fetch('/admin/providers')
        .then(r => {
          if (!r.ok) throw new Error('HTTP ' + r.status);
          return r.json();
        })
        .then(data => {
          // 请求飞行期间若有用户保存，或已有更新的轮询，丢弃这份可能过期的读
          if (providerEpochAtStart !== providerWriteEpoch) return;
          if (providerLoadSeqAtStart !== providerLoadSeq) return;
          applyProviders(data && data.providers);
        })
        .catch(err => {
          console.error('渠道状态加载失败', err);
          renderProviderControls();
        });
      // 候选模型同样只读；单独一条链，失败不拖垮额度/健康图
      const modelConfigPromise = loadModelConfig();
      // 配额与健康来自独立接口；一条链的失败或等待不能阻断另一条。
      const quotaSeq = ++quotaLoadSeq;
      const quotaPromise = fetch('/admin/quota').then(r => {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      }).then(quotaRes => {
        if (quotaSeq !== quotaLoadSeq) return;
        renderQuotaProviders(quotaRes && quotaRes.providers);
        renderAccountPools(quotaRes && quotaRes.account_pools);
      }).catch(quotaErr => {
        console.error('额度数据加载失败', quotaErr);
        if (quotaSeq !== quotaLoadSeq) return;
        const msg = escapeHtml(quotaErr && quotaErr.message ? quotaErr.message : quotaErr);
        const quotaCards = document.getElementById('quota-cards');
        if (quotaCards) quotaCards.innerHTML = `<div class="card" style="color: var(--red);">额度数据读取失败：${msg}</div>`;
        const accountPoolsBox = document.getElementById('account-pools');
        if (accountPoolsBox) accountPoolsBox.innerHTML = `<div class="card" style="color: var(--red);">账户池数据读取失败：${msg}</div>`;
      });
      try {
        const healthSeq = ++healthLoadSeq;
        const healthRes = await fetch('/admin/health').then(r => {
          if (!r.ok) throw new Error('HTTP ' + r.status);
          return r.json();
        }).catch(err => {
          if (healthSeq === healthLoadSeq) {
            lastHealthSuccessTime = 0;
            markHealthUnknown('健康状态读取失败，请等待刷新');
          }
          throw err;
        });
        if (healthSeq !== healthLoadSeq) return;
        lastHealthSuccessTime = Date.now();

        const currentModels = document.getElementById('current-models');
        if (currentModels) {
          currentModels.innerText = !Array.isArray(healthRes.stats?.active) ? '运行状态未知' : healthRes.stats.active.length === 0 ? '当前空闲，没有正在执行的调用' : healthRes.stats.active.map(m => `${m.alias} → ${m.provider} / ${m.model}${m.account ? ' [账户 ' + m.account + ']' : ''}`).join('\\n');
        }

        const recentModels = document.getElementById('recent-models');
        if (recentModels) {
          const recentList = Array.isArray(healthRes.stats?.recent) ? healthRes.stats.recent.filter(m => m.status >= 200 && m.status < 300 && m.error_class === 'ok') : [];
          recentModels.innerText = recentList.length === 0 ? '暂无成功调用' : recentList.slice(-5).reverse().map(m => `${m.alias} → ${m.provider} / ${m.model}${m.account ? ' [账户 ' + m.account + ']' : ''}`).join('\\n');
        }

        // 1. 系统状态
        const sysStatus = document.getElementById('sys-status');
        const sysText = document.getElementById('sys-status-text');
        if (sysStatus) {
          sysStatus.style.display = 'inline-flex';
          sysStatus.style.color = '';
        }
        if (sysText) sysText.innerText = '网关在线';

        // 2. 渲染 Sessions
        const sBody = document.getElementById('session-table-body');
        if (sBody) {
          const rawSessions = healthRes.sessions || [];
          const sessionList = Array.isArray(rawSessions) ? rawSessions : Object.values(rawSessions);
          if (sessionList.length === 0) {
            sBody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 18px;">当前无活跃会话绑定 (新请求将依据首选模型智能绑定)</td></tr>';
          } else {
            let sHtml = '';
            for (const b of sessionList) {
              const sid = String(b.session_id || 'unknown');
              const provider = String(b.provider || b.provider_id || '-');
              const model = String(b.model || '-');
              const domain = String(b.cache_domain || '-');
              const age = b.age_s !== undefined ? Math.round(b.age_s) : '-';
              const state = b.routing_state;
              const stateLabel = state === 'preferred' ? 'Sticky 保持中'
                : state === 'degraded' ? '降级粘滞，等待恢复检查'
                : state === 'reselect' ? '绑定失效，等待重新选路' : '绑定状态未知';
              const stateClass = state === 'preferred' ? 'is-ok'
                : state === 'degraded' || state === 'reselect' ? 'is-warn' : 'is-muted';
              sHtml += `
                <tr>
                  <td><strong>${escapeHtml(sid.slice(0, 16))}...</strong></td>
                  <td><span style="color: var(--primary-light);">${escapeHtml(provider)}</span></td>
                  <td>${escapeHtml(model)}</td>
                  <td>${escapeHtml(domain)}</td>
                  <td>${escapeHtml(age)}s 前</td>
                  <td><span class="acc-state ${stateClass}">${stateLabel}</span></td>
                </tr>
              `;
            }
            sBody.innerHTML = sHtml;
          }
        }

        // 3. 渲染 Breakers
        const bBody = document.getElementById('breaker-table-body');
        if (bBody) {
          const breakers = healthRes.breakers || {};
          const bKeys = Object.keys(breakers);
          if (bKeys.length === 0) {
            bBody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 18px;">所有熔断器处于正常闭合状态</td></tr>';
          } else {
            let bHtml = '';
            for (const [pname, b] of Object.entries(breakers)) {
              const state = String(b.state || 'CLOSED');
              let pillColor = 'color: var(--green); background: rgba(16, 185, 129, 0.1); border-color: rgba(16, 185, 129, 0.2);';
              if (state === 'OPEN') pillColor = 'color: var(--red); background: rgba(239, 68, 68, 0.1); border-color: rgba(239, 68, 68, 0.2);';
              else if (state === 'HALF_OPEN') pillColor = 'color: var(--yellow); background: rgba(245, 158, 11, 0.1); border-color: rgba(245, 158, 11, 0.2);';

              bHtml += `
                <tr>
                  <td><strong>${escapeHtml(pname)}</strong></td>
                  <td><span class="status-pill" style="${pillColor}">${escapeHtml(state)}</span></td>
                  <td>${escapeHtml(b.consecutive_failures || 0)}</td>
                  <td>${escapeHtml(b.probe_counter || 0)}</td>
                  <td>${b.cooldown_remaining ? escapeHtml(b.cooldown_remaining.toFixed(1)) + 's' : '-'}</td>
                  <td>${state === 'CLOSED' ? '✅ 健康可用' : '⚠️ 熔断或降级中'}</td>
                </tr>
              `;
            }
            bBody.innerHTML = bHtml;
          }
        }

      } catch (err) {
        console.error(err);
      }
      await Promise.all([providersPromise, modelConfigPromise, quotaPromise]);
    }

    renderTopModelPools();
    loadAllData();
    setInterval(loadAllData, 5000);
    setInterval(() => {
      if (!lastHealthSuccessTime) return;
      const timeLabel = new Date(lastHealthSuccessTime).toLocaleTimeString();
      const sysText = document.getElementById("sys-status-text");
      if (Date.now() - lastHealthSuccessTime > 15000) {
        markHealthUnknown('健康状态已过期（上次读取：' + timeLabel + '）');
      } else if (sysText) {
        sysText.innerText = "网关在线（上次读取：" + timeLabel + "）";
      }
    }, 1000);
  </script>
</body>
</html>
"""
