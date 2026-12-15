"""Live LLM Gateway dashboard page generator.

Provides a dashboard with Antigravity / Proxy / Claude-inspired presentation:
- Live quota and headroom gauges.
- AgentOS 2.0 unified execution catalog and priority queues, rendered from runtime members, order, and four attributes.
- Active-session affinity and prefix-cache protection.
- Gemini capacity-shedding waits and circuit-breaker health.
- Static HTML/CSS/JS without external page assets; management APIs supply runtime state.
"""
from __future__ import annotations


def get_dashboard_html() -> str:
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>LLM Gateway Dashboard · Quota and routing</title>
  <style>
    :root {
      --bg: #1d0f1a;
      --card-bg: rgba(47, 25, 39, 0.94);
      --card-border: rgba(255, 255, 255, 0.08);
      --card-hover: rgba(255, 255, 255, 0.12);
      --text-main: #fff3df;
      --text-muted: #cbb9bf;
      --primary: #9b3356;
      --primary-light: #f1c482;
      --accent: #38bdf8;
      --green: #10b981;
      --yellow: #f59e0b;
      --red: #ef4444;
      --purple: #a855f7;
      --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: radial-gradient(circle at 50% 0%, #581735 0%, var(--bg) 60%);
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
      background: transparent;
      width: 44px; height: 44px; border-radius: 12px;
      display: flex; align-items: center; justify-content: center;
      flex: none; color: #edc380;
    }
    .brand h1 { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
    .brand .type-art { width: min(190px, 60vw); color: #ffdfa5; }
    .brand h1 span { color: var(--text-muted); font-size: 16px; font-weight: 500; }
    .logo-badge svg { width: 40px; }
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
        <div class="logo-badge"><svg viewBox="0 0 48 48" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-linecap="round" stroke-width="2.5" d="M20 32C10 24 33 14 34 28C35 41 9 40 12 26C13 18 32 11 26 2Q19 8 23 22L27 39C28 47 18 47 18 41"/><circle fill="currentColor" cx="19" cy="41" r="3"/></svg></div>
        <div>
          <h1 aria-label="Orchestra gateway dashboard"><svg class="type-art" viewBox="-6 -346 1692 360" aria-hidden="true"><path fill="currentColor" d="M244 -296C202 -296 149 -274 114 -245C74 -210 52 -154 52 -92C52 -28 82 6 137 6C183 6 232 -15 270 -51C306 -86 326 -138 326 -198C326 -262 297 -296 244 -296ZM215 -276C259 -276 285 -242 285 -183C285 -144 275 -102 258 -74C237 -36 203 -14 166 -14C120 -14 93 -50 93 -111C93 -204 146 -276 215 -276Z
M339 5 378 -10 415 -152C432 -165 444 -170 457 -170C468 -170 474 -166 484 -154L498 -202C490 -204 485 -206 480 -206C470 -206 460 -201 447 -192C440 -186 434 -182 427 -177C424 -174 420 -172 418 -170L424 -200C424 -203 420 -206 417 -206C410 -206 366 -184 336 -166L334 -152C364 -166 364 -167 370 -167C377 -167 380 -164 380 -156C380 -150 375 -126 369 -104Z
M630 -64C592 -36 564 -22 548 -22C530 -22 520 -36 520 -60C520 -84 526 -116 536 -140C546 -166 558 -180 573 -180C585 -180 592 -170 594 -148L623 -165C624 -168 624 -170 624 -171C624 -192 612 -206 595 -206C586 -206 581 -204 562 -192C525 -168 517 -160 506 -140C492 -113 482 -70 482 -40C482 -10 494 6 518 6C542 6 582 -13 628 -48Z
M640 4 675 -10 704 -126C710 -130 714 -132 716 -134C730 -142 738 -148 740 -149C774 -167 774 -167 778 -167C781 -167 784 -164 784 -160C784 -152 782 -143 774 -116C760 -60 753 -28 753 -14C753 -8 755 -2 760 8C788 -6 824 -30 852 -50L855 -64C814 -40 806 -36 799 -36C794 -36 792 -40 792 -48C792 -62 794 -72 814 -146C827 -194 827 -194 827 -197C827 -202 823 -206 816 -206C806 -206 773 -188 709 -146L726 -213C738 -262 743 -278 750 -290C756 -304 767 -310 780 -310C787 -310 791 -310 810 -306L832 -336C823 -338 819 -339 811 -339C784 -339 770 -332 733 -300C707 -276 703 -268 688 -202Z
M1006 -68C966 -34 944 -22 926 -22C912 -22 902 -30 899 -44C897 -52 896 -57 896 -72C920 -86 934 -96 963 -118C990 -138 1000 -155 1000 -178C1000 -195 990 -206 972 -206C961 -206 954 -203 942 -196C922 -186 906 -172 896 -160C876 -137 860 -82 860 -42C860 -12 875 6 900 6C930 6 968 -16 1006 -54ZM898 -90C906 -144 929 -184 951 -184C959 -184 964 -176 964 -164C964 -139 950 -123 898 -90Z
M1002 -42C1001 -37 1000 -33 1000 -30C1000 -8 1016 6 1038 6C1054 6 1074 0 1090 -9C1120 -26 1138 -52 1138 -76C1138 -95 1135 -99 1106 -116C1090 -128 1082 -137 1082 -150C1082 -167 1097 -182 1114 -182C1126 -182 1134 -176 1145 -162C1162 -179 1162 -179 1168 -188C1158 -200 1149 -206 1135 -206C1098 -206 1052 -162 1052 -129C1052 -114 1060 -102 1078 -88C1104 -70 1107 -66 1107 -54C1107 -36 1084 -14 1064 -14C1054 -14 1045 -20 1040 -32C1036 -39 1036 -46 1035 -64C1030 -60 1026 -57 1024 -56C1020 -53 1015 -50 1010 -48C1010 -48 1006 -44 1002 -42Z
M1316 -63C1278 -40 1262 -32 1254 -32C1248 -32 1240 -44 1240 -56C1240 -62 1240 -64 1252 -112C1254 -120 1256 -130 1258 -140C1258 -141 1260 -149 1262 -154C1278 -154 1294 -155 1311 -156L1330 -170H1266C1268 -182 1270 -186 1271 -193C1272 -198 1276 -212 1283 -238L1286 -252L1278 -247C1274 -246 1270 -244 1265 -242C1262 -240 1258 -238 1254 -236C1252 -235 1250 -234 1246 -233L1242 -212L1236 -188L1232 -170C1228 -170 1225 -170 1224 -170H1212C1210 -170 1208 -170 1204 -170C1202 -168 1200 -166 1199 -166C1198 -166 1194 -163 1190 -159C1188 -158 1186 -156 1182 -154H1194H1217H1228L1223 -132C1202 -43 1202 -43 1202 -27C1202 -11 1212 6 1222 6C1232 6 1266 -14 1314 -50Z
M1333 5 1372 -10 1409 -152C1426 -165 1438 -170 1451 -170C1462 -170 1468 -166 1478 -154L1492 -202C1484 -204 1479 -206 1474 -206C1464 -206 1454 -201 1441 -192C1434 -186 1428 -182 1421 -177C1418 -174 1414 -172 1412 -170L1418 -200C1418 -203 1414 -206 1411 -206C1404 -206 1360 -184 1330 -166L1328 -152C1358 -166 1358 -167 1364 -167C1371 -167 1374 -164 1374 -156C1374 -150 1369 -126 1363 -104Z
M1678 -66C1642 -40 1633 -36 1628 -36C1624 -36 1622 -40 1622 -46C1622 -59 1634 -112 1652 -180C1658 -188 1658 -189 1666 -198C1642 -204 1626 -206 1604 -206C1583 -206 1573 -204 1560 -196C1542 -185 1522 -170 1515 -162C1496 -142 1476 -74 1476 -34C1476 -10 1484 6 1496 6C1507 6 1524 -4 1586 -48C1580 -23 1578 -10 1578 -4C1578 3 1582 6 1586 6C1593 6 1597 4 1632 -19C1650 -30 1659 -37 1678 -50ZM1590 -69C1572 -56 1564 -50 1563 -49C1546 -38 1534 -32 1527 -32C1518 -32 1514 -41 1514 -57C1514 -82 1522 -116 1534 -144C1546 -172 1558 -182 1574 -182C1584 -182 1600 -180 1617 -176C1607 -140 1604 -126 1603 -124C1600 -112 1598 -99 1594 -86C1594 -84 1592 -78 1590 -69Z"/></svg><span>Gateway dashboard</span></h1>
          <p>Super main sessions · Unified Sub execution targets (HTTP projections / native tasks)</p>
        </div>
      </div>
      <div class="header-actions">
        <a class="btn" href="/channels">Channels and authentication</a>
        <div class="status-pill" id="sys-status">
          <span class="status-dot"></span>
          <span id="sys-status-text">Checking gateway...</span>
        </div>
        <button class="btn btn-primary" onclick="refreshQuotas()">
          <span>Refresh official quota</span>
        </button>
      </div>
    </header>

    <!-- HTTP activity does not represent SeatMux native tasks. -->
    <details class="card" style="margin-bottom: 28px;">
      <summary style="cursor: pointer;">HTTP-compatible channel activity (excluding SeatMux native tasks)</summary>
      <div class="card-header">
        <div class="card-title">
          <span>Models currently in use</span>
        </div>
      </div>
      <div id="current-models" style="overflow-wrap: anywhere;">Reading runtime state...</div>
      <div style="margin-top: 20px;">
        <div class="card-header" style="margin-bottom: 12px; padding: 0;">
          <div class="card-title" style="font-size: 14px;">
            <span>Recent successful calls (not currently running)</span>
          </div>
        </div>
        <div id="recent-models" style="overflow-wrap: anywhere;">Reading runtime state...</div>
      </div>
    </details>

    <!-- Show active configuration separately from native task channels. -->
    <div class="section-title">
      <span>Actual Super / Sub execution channels</span>
    </div>
    <p class="provider-note">Choose a unified execution_targets entry, then execute according to its agent / gateway / model / account selection policy. HTTP aliases project only its HTTP targets; they are not a separate Sub pool.</p>
    <div class="grid-3">
      <!-- Superior tier card: members and order come from /admin/model-config running configuration. -->
      <div class="card">
        <div class="card-header">
          <div class="card-title">
            <span>Super main sessions · agentos-superior</span>
          </div>
          <span class="tier-badge tier-superior">Superior Tier</span>
        </div>
        <div class="tier-box">
          <div class="tier-header">
            <span>Running HTTP model pool</span>
            <span style="color: var(--text-muted); font-size: 12px;">The main session owns integration and can also code, debug, and test</span>
          </div>
          <div id="top-pool-superior" data-model-pool-card="agentos-superior">
            <div class="model-role">Loading...</div>
          </div>
          <div id="top-pool-note-superior" class="model-role" style="margin-top: 8px;"></div>
        </div>
        <div class="principles-tag-bar">
          <div class="p-tag"><span>Source: the process's running configuration, not the candidate</span></div>
          <div class="p-tag"><span>Roles express preferences, not extra tool permissions</span></div>
        </div>
      </div>

      <div class="card" id="http-sub-compat">
        <div class="card-header">
          <div class="card-title"><span>Sub · Unified execution pool</span></div>
          <span class="tier-badge tier-subordinate">Unified Targets</span>
        </div>
        <div class="tier-box">
          <div class="tier-header"><span>agentos-subordinate</span><span>Route in canonical order</span></div>
          <p class="model-role">Each target explicitly records agent, gateway, model, and account; WK / CPA / SeatMux ownership comes only from the server gateway, never a browser-side guess.</p>
          <div id="top-pool-subordinate" data-model-pool-card="agentos-subordinate">
            <div class="model-role">Loading...</div>
          </div>
          <div id="top-pool-note-subordinate" class="model-role" style="margin-top: 8px;"></div>
        </div>
        <div class="principles-tag-bar"><div class="p-tag"><span>The derived HTTP projection is read-only, not a second editable pool</span></div></div>
      </div>
    </div>

    <div class="section-title"><span>Sub runtime details · Read-only external native task status and evidence</span></div>
    <div class="grid-3">
      <div class="card"><div class="card-title">External native task entry-point status</div>
        <div id="external-sub-status" class="model-role" style="white-space: pre-line; overflow-wrap: anywhere; margin-top: 12px;">Hydrogen external Sub: reading configuration...</div>
      </div>
      <div class="card"><div class="card-title">External native task account status</div>
        <div id="external-sub-accounts" class="model-role" style="white-space: pre-line; overflow-wrap: anywhere; margin-top: 12px;">Reading SeatMux accounts...</div>
      </div>
      <div class="card"><div class="card-title">External native task official quota snapshot</div>
        <div id="external-sub-quota" class="model-role" style="white-space: pre-line; margin-top: 12px;">Reading snapshot...</div>
      </div>
      <div class="card"><div class="card-title">Recent external native task records (not current activity)</div>
        <div id="external-sub-runs" class="model-role" style="white-space: pre-line; overflow-wrap: anywhere; margin-top: 12px;">Reading task records...</div>
      </div>
    </div>

    <!-- Quota below belongs to HTTP providers only, not SeatMux native tasks. -->
    <div class="section-title">
      <span>HTTP-compatible channel quota and headroom</span>
    </div>
    <div class="grid-3" id="quota-cards">
      <div class="card"><p style="color: var(--text-muted);">Loading live quota data...</p></div>
    </div>

    <!-- Section 2a: Model Account Pools -->
    <div class="section-title">
      <span>Multi-account model pools</span>
    </div>
    <div id="account-pools" class="provider-controls" style="margin-bottom: 28px;">
      <p style="color: var(--text-muted); font-size: 13px;">Loading account pool data...</p>
    </div>

    <!-- Section 2b: Provider Enable / Disable -->
    <div class="section-title">
      <span>Enable / disable channels (check to disable)</span>
    </div>
    <div class="card" style="margin-bottom: 28px;">
      <p class="provider-note">
        Checking a channel's Disable box stops it from accepting new requests; unchecking enables it. Requests already started finish naturally,
        without terminating the process. <strong>Only clicking a checkbox saves a change.</strong> Page loads and automatic refreshes never change backend state; the gateway persists it.
      </p>
      <div id="provider-controls" class="provider-controls">
        <p style="color: var(--text-muted); font-size: 13px;">Loading channel status...</p>
      </div>
    </div>

    <!-- Section 2c: Manual Model Management (candidate config only) -->
    <div class="section-title">
      <span>Add / remove models (staging candidate only)</span>
    </div>
    <div class="card" style="margin-bottom: 28px;">
      <p class="provider-note">
        Edits here change the <code>providers.candidate.yaml</code> candidate,
        <strong>not the live configuration</strong>. The running gateway retains its startup configuration. The candidate takes effect only after
        <code>orchestra publish</code> validates it, backs it up, and restarts this instance.
        Models belong to providers. New aliases are explicit client entry points and <strong>are not</strong> automatically added to
        the Superior / Subordinate pools.
      </p>
      <div id="model-config-status" class="provider-note" style="margin-bottom: 10px;">Loading candidate model configuration...</div>
      <form id="model-add-form" class="model-form" autocomplete="off">
        <label class="model-field">provider
          <select id="model-provider" aria-label="Select provider"></select>
        </label>
        <label class="model-field">Model name
          <input id="model-name" type="text" maxlength="256" placeholder="For example, deepseek-flash" aria-label="Model name">
        </label>
        <label class="model-field">Client alias
          <input id="model-alias" type="text" maxlength="128" placeholder="For example, smart" aria-label="Client alias">
        </label>
        <button class="btn btn-primary" id="model-add-btn" type="submit">Add to candidate</button>
      </form>
      <div id="model-candidate-list" class="provider-controls">
        <p style="color: var(--text-muted); font-size: 13px;">Loading candidate models...</p>
      </div>
    </div>

    <!-- Section 2d: Ordered Super/Sub role pools (candidate config only) -->
    <div class="section-title">
      <span>Super / Sub model pools (ordered members, staging candidate only)</span>
    </div>
    <div class="card" style="margin-bottom: 28px;">
      <p class="provider-note">
        Edit <code>agentos-superior</code> (Super) and <code>agentos-subordinate</code> (unified Sub execution targets). With canonical targets, HTTP-compatible models are derived backend projections, not a second Sub pool.
        Saving writes only <code>providers.candidate.yaml</code>; <strong>it does not apply live</strong>. Use
        <code>orchestra publish</code> to validate, back up, and restart this instance before it takes effect.
        Order affects <strong>new sessions</strong>. Healthy bound sessions retain affinity rather than migrating immediately after reordering.
        Plans take precedence over paid PAYG. Ordering <strong>never</strong> bypasses quota, circuit breakers, or spending safeguards;
        moving PAYG to the top does not authorize spending. Each action submits the complete ordered sequence and current revision (CAS).
      </p>
      <div id="model-pool-status" class="provider-note" style="margin-bottom: 10px;">Loading candidate model pools...</div>
      <div id="model-pool-list" class="provider-controls">
        <p style="color: var(--text-muted); font-size: 13px;">Loading candidate model pools...</p>
      </div>
    </div>

    <!-- Section 3: Sessions and Affinity -->
    <div class="section-title">
      <span>Active-session stickiness and cache affinity</span>
    </div>
    <div class="card" style="margin-bottom: 28px;">
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Session ID</th>
              <th>Bound channel</th>
              <th>Bound model</th>
              <th>Cache domain</th>
              <th>Age</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody id="session-table-body">
            <tr><td colspan="6" style="text-align: center; color: var(--text-muted);">No active sessions</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Section 4: Circuit Breakers & System Stats -->
    <div class="section-title">
      <span>Channel circuit-breaker health</span>
    </div>
    <div class="card">
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Channel name</th>
              <th>Breaker state</th>
              <th>Consecutive errors</th>
              <th>Probe count</th>
              <th>Cooldown remaining</th>
              <th>Health</th>
            </tr>
          </thead>
          <tbody id="breaker-table-body">
            <tr><td colspan="6" style="text-align: center; color: var(--text-muted);">Loading circuit-breaker data...</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="toast" class="toast">Official quota refreshed</div>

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

    // Note: this lists the real provider ids returned by GET /admin/providers,
    // not the quota_key of a quota card, and must not be used to infer shared processes.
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
        box.innerHTML = '<p style="color: var(--text-muted); font-size: 13px;">No channel state yet (waiting for /admin/providers)</p>';
        return;
      }
      let html = '';
      for (const id of ids) {
        const provider = providerConfirmed.get(id);
        const pending = providerPending.get(id);
        // While pending, use the value the user just selected; polling must not overwrite it
        const disabled = pending ? pending.disabled : provider.disabled;
        const modelsText = provider.models.length ? provider.models.join(', ') : '-';
        html += `
          <div class="provider-row">
            <div class="provider-main">
              <div class="provider-id">${escapeHtml(id)}</div>
              <div class="provider-meta">adapter: ${escapeHtml(provider.adapter || '-')} · models: ${escapeHtml(modelsText)}</div>
            </div>
            <span class="provider-state ${disabled ? 'is-off' : 'is-on'}">${disabled ? 'Disabled' : 'Enabled'}</span>
            <label class="provider-toggle">
              <input type="checkbox" data-provider-id="${escapeHtml(id)}" ${disabled ? 'checked' : ''} ${pending ? 'disabled' : ''} aria-label="${escapeHtml(id)} disable">
              <span>Disable</span>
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
        if (providerPending.has(provider.id)) continue; // Saving: keep the user's choice, do not let polling overwrite it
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
        renderProviderControls(); // Repeated click while saving: restore the disabled state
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
      renderProviderControls(); // Disable this checkbox while saving
      try {
        const res = await fetch('/admin/providers/' + encodeURIComponent(id), {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ disabled: desiredDisabled }),
        });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const saved = normalizeProvider(await res.json());
        if (!saved || saved.id !== id) throw new Error('Malformed response');
        providerPending.delete(id);
        providerWriteEpoch += 1; // Invalidate stale reads started during the save so old state is not written back
        providerConfirmed.set(id, saved); // The state persisted by the backend is authoritative
        renderProviderControls();
        showToast(saved.id + (saved.disabled ? ' disabled' : ' re-enabled'));
      } catch (err) {
        providerPending.delete(id);
        providerWriteEpoch += 1; // Invalidate stale reads on failure too; rollback follows confirmed
        renderProviderControls(); // confirmed unchanged = roll back to the last confirmed state
        showToast(id + ' save failed, rolled back to the last confirmed state: ' + (err && err.message ? err.message : err), true);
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

    // ── Manual candidate model add / remove ──────────────────────────
    // Read only via GET /admin/model-config; writes only send POST/DELETE to the same path.
    // Saved != effective: the page explicitly shows "Candidate saved, running config unchanged";
    // publishing is still done by orchestra publish, which validates, backs up and restarts this instance.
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

    // ── Top pool cards: rendered from the real running configuration ──
    // The data source is fixed to the running section of /admin/model-config (the config actually in effect since process start);
    // the candidate only appears in the "candidate differs from running" notice and never stands in for running members.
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
        const fields = Object.keys(row.changed).join(', ') || 'attributes';
        return row.id + ' [' + fields + ']';
      });
      const poolChanges = Array.isArray(diff.model_pools)
        ? diff.model_pools.filter(row => row && row.name === poolName
          && (row.reordered || (Array.isArray(row.added) && row.added.length)
            || (Array.isArray(row.removed) && row.removed.length)))
        : [];
      const parts = [];
      if (targetText.length) parts.push('execution_targets: ' + targetText.join(', '));
      if (poolChanges.length) {
        const row = poolChanges[0];
        const actions = [];
        if (row.reordered) actions.push('reordered');
        if (Array.isArray(row.added) && row.added.length) actions.push('added');
        if (Array.isArray(row.removed) && row.removed.length) actions.push('removed');
        parts.push('model_pools.' + poolName + ': ' + actions.join('/'));
      }
      return parts.join('; ');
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
      if (!target || target.missing) return 'Selection policy unknown (server-side target details missing; actual account: task result unknown)';
      const ref = target.account.ref === null ? 'unknown' : target.account.ref;
      return target.account.mode + ' / ' + ref + ' (actual selected account: task result unknown)';
    }

    function executionTargetHtml(target) {
      if (target.missing) {
        return '<div class="model-role" style="color: var(--red);">Target '
          + escapeHtml(target.id) + ': the server did not return the full execution_target details.</div>';
      }
      return '<div class="model-name">' + escapeHtml(target.agent) + ' / '
        + escapeHtml(target.gateway) + ' / ' + escapeHtml(target.model) + '</div>'
        + '<div class="model-role">account selection policy: ' + escapeHtml(executionTargetAccountText(target))
        + ' · id: ' + escapeHtml(target.id) + '</div>';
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
              + 'The running model configuration is missing or not loaded yet, so real pool members cannot be shown (candidate data is not substituted).</div>'
            : '<div class="model-role">Loading…</div>';
        } else if (runningPool === null) {
          membersHtml = '<div class="model-role" style="color: var(--red);">'
            + 'The running configuration lacks this model pool, so members cannot be shown (candidate data is not substituted).</div>';
        } else if (!runningPool.length) {
          membersHtml = '<div class="model-role" style="color: var(--red);">This running model pool is empty.</div>';
        } else {
          membersHtml = runningPool.map((target, index) => {
            const medal = TOP_MODEL_MEDALS[index] || '🏅';
            const rowClass = index === 0 ? 'model-row primary' : 'model-row secondary';
            const roleText = index === 0
              ? 'Running priority 1 · primary'
              : 'Running priority ' + (index + 1) + ' · fallback';
            const badge = index === 0
              ? '<span class="status-pill" style="padding: 2px 8px; font-size: 11px;">Primary</span>'
              : '<span style="font-size: 11px; color: var(--yellow); font-weight: 600;">Fallback</span>';
            const memberTitle = canonical
              ? `${medal} ${index + 1}. agent ${escapeHtml(target.agent)} · gateway ${escapeHtml(target.gateway)} · model ${escapeHtml(target.model)}`
              : `${medal} ${index + 1}. ${escapeHtml(target.provider)} / ${escapeHtml(target.model)}`;
            const memberDetail = canonical
              ? `<div class="model-role">account selection policy: ${escapeHtml(executionTargetAccountText(target))} · id ${escapeHtml(target.id)} · ${escapeHtml(roleText)}</div>`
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
              ? 'Candidate diff: ' + diffSummary + '; takes effect after publish; the members shown above are the running ones.'
              : targetAttrsChanged
                ? 'The candidate execution_targets agent / gateway / model / account selection policy changed and takes effect after publish; the members shown above are the running ones.'
                : 'The candidate differs from running and takes effect after publish; the members shown above are the running ones. (members or order differ)';
            noteColor = 'var(--yellow)';
          } else {
            noteText = 'The candidate matches running.';
          }
        } else if (running && runningPool && runningPool.length && modelConfigState.candidateError) {
          noteText = 'The candidate is unavailable, so running and candidate cannot be compared.';
          noteColor = 'var(--yellow)';
        } else if (running && runningPool && runningPool.length) {
          noteText = 'The candidate is not loaded yet, so it cannot be compared.';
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
          text = 'Loading candidate model configuration...';
        } else if (modelConfigState.diff && modelConfigState.diff.changed) {
          text = 'The candidate differs from running: it does not hot-apply and only changes the live configuration after orchestra publish validates it, backs it up and restarts this instance.';
        } else {
          text = 'The candidate matches running (no pending differences).';
        }
        if (candidate && modelConfigState.initializedFromLive) {
          text += ' The candidate file does not exist yet: the first save initializes it from the current running configuration (read-only baseline); the production configuration is not modified.';
        }
        if (pending) text = 'Saving candidate... ' + text;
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
                ${pending ? 'disabled' : ''}>Delete ${escapeHtml(model)}</button>
            `).join('');
            html += `
              <div class="provider-row">
                <div class="provider-main">
                  <div class="provider-id">${escapeHtml(provider.id)}</div>
                  <div class="provider-meta">Candidate models: ${modelsText}</div>
                  <div class="provider-meta">alias references: ${refsText}</div>
                </div>
                <div class="model-delete-list">${buttons}</div>
              </div>
            `;
          }
          listBox.innerHTML = html || '<p style="color: var(--text-muted); font-size: 13px;">The candidate configuration has no providers yet.</p>';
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
        // A save happened during the request, or a newer poll exists => discard this possibly stale read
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
        if (!normalized) throw new Error('Malformed response');
        applyModelConfig(normalized);
      } catch (err) {
        console.error('Failed to load candidate models', err);
        modelConfigState.loaded = true; // Request finished: a missing running section is a confirmed state, not still loading
        if (!modelConfigState.candidate) {
          modelConfigState.candidateError = 'Failed to load candidate models: ' + (err && err.message ? err.message : err);
          renderModelConfig();
        }
      }
    }

    async function modelConfigWrite(method, payload, successMessage, path) {
      const requestPath = path || '/admin/model-config';
      modelConfigState.pending = true;
      modelWriteEpoch += 1; // Invalidate stale reads started during the save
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
          showToast('The candidate was modified elsewhere (revision conflict); refreshing, please retry', true);
          await loadModelConfig();
          return false;
        }
        if (!res.ok) {
          const detail = data && typeof data.detail === 'string' ? data.detail : ('HTTP ' + res.status);
          modelConfigState.pending = false;
          modelWriteEpoch += 1;
          renderModelConfig();
          showToast('Save failed: ' + detail, true);
          return false;
        }
        const normalized = normalizeModelConfig(data);
        if (!normalized) {
          // 2xx but wrong shape => do not fake success; keep the last confirmed candidate state.
          modelConfigState.pending = false;
          modelWriteEpoch += 1;
          renderModelConfig();
          showToast('Malformed save response; candidate state unconfirmed, refresh and verify', true);
          return false;
        }
        modelConfigState.pending = false;
        modelWriteEpoch += 1; // Invalidate stale reads started during the save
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
        showToast('Save failed: ' + (err && err.message ? err.message : err), true);
        return false;
      }
    }

    async function submitModelAdd(event) {
      if (event && typeof event.preventDefault === 'function') event.preventDefault();
      if (modelConfigState.pending) {
        showToast('Saving, please wait', true);
        return;
      }
      const providerInput = document.getElementById('model-provider');
      const modelInput = document.getElementById('model-name');
      const aliasInput = document.getElementById('model-alias');
      const provider = providerInput ? String(providerInput.value || '').trim() : '';
      const model = modelInput ? String(modelInput.value || '').trim() : '';
      const alias = aliasInput ? String(aliasInput.value || '').trim() : '';
      if (!provider || !model || !alias) {
        showToast('Fill in provider, model name and client alias', true);
        return;
      }
      if (!modelConfigState.candidate || !modelConfigState.revision) {
        showToast('Candidate not loaded yet, cannot save', true);
        return;
      }
      await modelConfigWrite(
        'POST',
        { provider, model, alias, revision: modelConfigState.revision },
        'Candidate saved, running config unchanged',
      );
    }

    async function handleModelListClick(event) {
      const target = event && event.target;
      const button = target && typeof target.closest === 'function'
        ? target.closest('button[data-model-delete]')
        : null;
      if (!button) return;
      if (modelConfigState.pending) {
        showToast('Saving, please wait', true);
        return;
      }
      if (!modelConfigState.candidate || !modelConfigState.revision) {
        showToast('Candidate not loaded yet, cannot delete', true);
        return;
      }
      const provider = button.getAttribute('data-model-provider') || '';
      const model = button.getAttribute('data-model-name') || '';
      if (!provider || !model) return;
      await modelConfigWrite(
        'DELETE',
        { provider, model, revision: modelConfigState.revision },
        'Deleted from candidate ' + provider + '/' + model + ', running config unchanged',
      );
    }

    const modelAddForm = document.getElementById('model-add-form');
    if (modelAddForm) modelAddForm.addEventListener('submit', submitModelAdd);
    const modelListBox = document.getElementById('model-candidate-list');
    if (modelListBox) modelListBox.addEventListener('click', handleModelListClick);

    // ── Super / Sub role pools: add, remove and reorder ordered members ──
    // Every operation PUTs the **complete ordered sequence** + the current revision to a fixed path;
    // success updates only from the confirmed state returned by the server, failure leaves local state untouched. Delete/reorder only change
    // alias members and never call DELETE /admin/model-config (that would delete the global model).
    const MODEL_POOLS = [
      {
        name: 'agentos-superior',
        label: 'Super (agentos-superior)',
        description: 'Architecture design, top-level planning, conflict arbitration and high-risk security review.',
      },
      {
        name: 'agentos-subordinate',
        label: 'Sub (agentos-subordinate)',
        description: 'Single-point implementation, refactoring, unit tests and autonomous self-healing loops.',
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
          text = 'Loading candidate model pools...';
        } else {
          text = 'Order applies only to routing of new sessions; healthy bound sessions stay sticky; plan takes priority over pay-as-you-go, and ordering does not bypass quota, circuit breaker or cost protection.';
        }
        if (pending) text = 'Saving candidate... ' + text;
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
                The candidate configuration lacks this model pool; the API does not create pools automatically. Register the alias via the model form above and publish the candidate first.
              </div>`;
        } else if (!targets.length) {
          html += `
              <div class="provider-meta" style="color:var(--red); margin-top:8px;">
                The pool is empty; the API requires at least one member to remain.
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
              ? `<div class="provider-meta">agent ${escapeHtml(target.agent || 'unknown')} · gateway ${escapeHtml(target.gateway || 'unknown')} · model ${escapeHtml(target.model || 'unknown')} · account selection policy ${escapeHtml(executionTargetAccountText(target))}</div>`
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
                    ${buttonDisabled(first)}>Move to top</button>
                  <button type="button" class="btn" data-pool-action="up"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(first)}>Move up</button>
                  <button type="button" class="btn" data-pool-action="down"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(last)}>Move down</button>
                  <button type="button" class="btn" data-pool-action="bottom"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(last)}>Move to bottom</button>
                  <button type="button" class="btn" data-pool-action="remove"
                    data-pool-name="${escapeHtml(pool.name)}" data-pool-index="${index}"
                    ${buttonDisabled(only)}>Remove</button>
                </div>
              </div>`;
          });
        }
        html += `
            <div class="model-form" style="margin-top:10px;">
              <label class="model-field">Add to ${escapeHtml(pool.label)}
                <select data-pool-add-select="${escapeHtml(pool.name)}" ${disabled ? 'disabled' : ''}>
                  <option value="">${canonical ? 'Select a unified execution target' : 'Select an existing candidate model'}</option>${canonical ? canonicalOptions : options}
                </select>
              </label>
              <button type="button" class="btn btn-primary" data-pool-add="${escapeHtml(pool.name)}"
                ${disabled || targets === null ? 'disabled' : ''}>Add to end of pool</button>
            </div>
          </div>`;
      }
      listBox.innerHTML = html;
    }

    async function submitModelPoolWrite(poolName, targets) {
      if (modelConfigState.pending) {
        showToast('Saving, please wait', true);
        return false;
      }
      if (!modelConfigState.candidate || !modelConfigState.revision) {
        showToast('Candidate not loaded yet, cannot save model pool', true);
        return false;
      }
      return modelConfigWrite(
        'PUT',
        { pool: poolName, targets, revision: modelConfigState.revision },
        'Candidate saved, running config unchanged, takes effect after acceptance and publish',
        '/admin/model-config/pools',
      );
    }

    async function applyModelPoolAction(poolName, action, index) {
      if (modelConfigState.pending) {
        showToast('Saving, please wait', true);
        return;
      }
      const targets = modelPoolTargets(poolName);
      if (!targets) {
        showToast('Candidate not loaded or lacks this model pool, cannot save', true);
        return;
      }
      if (!Number.isInteger(index) || index < 0 || index >= targets.length) return;
      const canonical = modelPoolIsCanonical(poolName);
      const next = canonical
        ? targets.map(target => target.id)
        : targets.map(target => ({ provider: target.provider, model: target.model }));
      if (action === 'remove') {
        if (next.length <= 1) {
          showToast('A model pool must keep at least one member', true);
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
        showToast('Saving, please wait', true);
        return;
      }
      const targets = modelPoolTargets(poolName);
      if (!targets) {
        showToast('Candidate not loaded or lacks this model pool, cannot save', true);
        return;
      }
      const canonical = modelPoolIsCanonical(poolName);
      const rawSelection = modelPoolAddSelection.get(poolName) || '';
      const chosen = canonical
        ? (rawSelection.startsWith('target:') ? { id: rawSelection.slice(7) } : null)
        : parseModelPoolOptionValue(rawSelection);
      if (!chosen) {
        showToast(canonical ? 'Select a unified execution target' : 'Select an existing provider/model from the candidate', true);
        return;
      }
      if (canonical
        ? targets.some(target => target.id === chosen.id)
        : targets.some(target => target.provider === chosen.provider && target.model === chosen.model)) {
        showToast('This member is already in the model pool', true);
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
          throw new Error('Malformed response');
        }
        const entries = Object.entries(refreshMap);
        const failed = entries.filter(([, status]) => !isRefreshEntryOk(status));
        if (failed.length > 0 && failed.length < entries.length) {
          const preview = failed.slice(0, 2).map(([k, v]) => `${k}: ${v}`).join('; ');
          showToast(`Official quota partially failed to refresh (${failed.length}/${entries.length}): ${preview}`, true);
        } else if (failed.length > 0) {
          const preview = failed.slice(0, 2).map(([k, v]) => `${k}: ${v}`).join('; ');
          showToast(`Official quota refresh failed: ${preview}`, true);
        } else {
          showToast('Official quota refreshed');
        }
        await loadAllData();
      } catch (e) {
        const msg = e && e.message ? e.message : String(e);
        showToast('Refresh failed: ' + msg, true);
      }
    }

    function formatTime(seconds) {
      if (seconds === null || seconds === undefined || typeof seconds !== 'number' || !Number.isFinite(seconds)) {
        return 'unknown';
      }
      if (seconds <= 0) return 'reset';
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
        const staleTag = w && w.stale ? ' · stale' : '';
        const remFrac = windowRemainingFraction(w);
        let usageText;
        if (remFrac === null) {
          usageText = 'reading unknown';
        } else if (typeof w.official_percent === 'number' && Number.isFinite(w.official_percent)) {
          usageText = `used ${w.official_percent}% · ${Math.round(remFrac * 100)}% left`;
        } else if (typeof w.limit === 'number' && Number.isFinite(w.limit) && w.limit > 0 && typeof w.used === 'number') {
          usageText = `used ${formatQuotaNum(w.used)}/${formatQuotaNum(w.limit)} · ${Math.round(remFrac * 100)}% left`;
        } else {
          usageText = `${Math.round(remFrac * 100)}% left`;
        }
        const resetText = 'resets in ' + formatTime(w ? w.reset_in_s : null);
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
        quotaCards.innerHTML = '<div class="card">No channel information</div>';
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
        let headroomLabel = 'unknown';
        let statusSummary = 'unknown';
        let resetSummary = 'unknown';

        if (unmetered) {
          headroomLabel = 'unknown (not metered)';
          statusSummary = billing === 'PAYG' ? 'Pay-as-you-go (PAYG) · no quota window' : 'Not metered (no quota window)';
          resetSummary = '-';
        } else if (validFracs.length < windows.length) {
          // One window with headroom does not prove overall headroom; per-window details keep the existing readings.
          const partiallyKnown = validFracs.length > 0;
          headroomLabel = partiallyKnown ? 'unknown (some windows have no reading)'
            : anyStale ? 'unknown (stale)' : 'unknown (no valid reading)';
          statusSummary = partiallyKnown ? 'Some window readings unknown' : 'Reading unknown';
          if (anyStale) statusSummary += ' · stale';
          const firstKnownReset = windows.find(w => w && typeof w.reset_in_s === 'number' && Number.isFinite(w.reset_in_s));
          resetSummary = firstKnownReset ? formatTime(firstKnownReset.reset_in_s) : 'unknown';
        } else {
          const minFrac = Math.min(...validFracs);
          const percent = Math.round(minFrac * 100);
          barWidth = percent;
          if (anyStale) {
            fillClass = percent < 15 ? 'fill-red' : 'fill-stale';
            statusSummary = percent < 15 ? 'Scarce (stale)' : 'Stale';
            headroomLabel = `${percent}% (stale)`;
          } else {
            if (percent < 15) {
              fillClass = 'fill-red';
              statusSummary = 'Scarce';
            } else if (percent < 40) {
              fillClass = 'fill-yellow';
              statusSummary = 'Low';
            } else {
              fillClass = 'fill-green';
              statusSummary = 'Normal';
            }
            headroomLabel = `${percent}%`;
          }
          const knownResets = windows
            .map(w => w && w.reset_in_s)
            .filter(v => typeof v === 'number' && Number.isFinite(v));
          resetSummary = knownResets.length > 0 ? formatTime(Math.min(...knownResets)) : 'unknown';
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
            <div class="quota-meta">Domain: ${escapeHtml(cacheDomain)}</div>
            <div class="progress-bar-wrap">
              <div class="progress-bar-fill ${fillClass}" style="width: ${barWidth}%;"></div>
            </div>
            <div class="quota-stats">
              <div>Headroom level: <span class="stat-val">${headroomLabel}</span></div>
              <div>Status: <span class="stat-val">${statusSummary}</span></div>
            </div>
            <div class="quota-stats" style="margin-top: 6px; color: var(--text-muted);">
              <div>Next reset:</div>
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
        box.innerHTML = '<div class="card" style="color: var(--text-muted); font-size: 13px;">No per-model multi-account pool configured</div>';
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
          ? '<span class="acc-state is-ok">Local scheduling in control</span>'
          : '<span class="acc-state is-muted">CPA native scheduling / account binding not taken over</span>';

        const unmanagedHint = managed
          ? ''
          : '<div class="provider-meta" style="margin-bottom: 8px;">Scheduling note: CPA native scheduling / account binding not taken over (the gateway does not track per-account local sticky bindings)</div>';

        const noteHtml = poolNote
          ? `<div class="provider-meta" style="margin-bottom: 8px;">Note: ${escapeHtml(poolNote)}</div>`
          : '';

        let bodyHtml = '';
        if (accounts.length === 0) {
          bodyHtml = managed
            ? '<div class="provider-meta">No account status records</div>'
            : '<div class="provider-meta">CPA native scheduling / account binding not taken over · no local per-account details</div>';
        } else {
          const rowsHtml = accounts.map(acc => {
            const a = acc && typeof acc === 'object' ? acc : {};
            const accId = escapeHtml(a.id || '-');
            const eligibleBadge = a.eligible === true
              ? '<span class="acc-state is-ok">Selectable</span>'
              : '<span class="acc-state is-off">Not selectable</span>';
            const staleBadge = a.stale
              ? ' <span class="acc-state is-warn">Stale</span>'
              : '';
            const accountReasons = {disabled: 'Disabled', invalid: 'Authentication invalid', quota_exhausted: 'Quota exhausted', model_unavailable: 'Model temporarily unavailable', cooldown: 'Cooling down', unknown: 'Quota unknown', ready: 'Healthy and available', unmanaged: 'Not taken over'};
            const reasonText = escapeHtml(accountReasons[a.reason] || a.reason || '-');
            const accNoteHtml = a.note
              ? `<div class="provider-meta">${escapeHtml(a.note)}</div>`
              : '';

            let remHtml;
            if (typeof a.remaining_fraction === 'number' && Number.isFinite(a.remaining_fraction)) {
              const pct = Math.round(Math.max(0, Math.min(1, a.remaining_fraction)) * 100);
              if (a.stale) {
                remHtml = `<span class="acc-state is-warn">${pct}% (stale)</span>`;
              } else if (pct < 15) {
                remHtml = `<span class="acc-state is-off">${pct}% (scarce)</span>`;
              } else if (pct < 40) {
                remHtml = `<span class="acc-state is-warn">${pct}% (low)</span>`;
              } else {
                remHtml = `<span class="acc-state is-ok">${pct}% (ample)</span>`;
              }
            } else {
              remHtml = a.stale
                ? '<span class="acc-state is-warn">unknown (stale)</span>'
                : '<span class="acc-state is-muted">unknown</span>';
            }

            const windowsHtml = Array.isArray(a.windows) && a.windows.length > 0
              ? `<div class="acc-win-list">${renderWindowListHtml(a.windows)}</div>`
              : '<span style="color: var(--text-muted);">No window readings</span>';

            let cooldownText = 'none';
            if (typeof a.cooldown_remaining_s === 'number' && Number.isFinite(a.cooldown_remaining_s) && a.cooldown_remaining_s > 0) {
              cooldownText = 'cooldown ' + formatTime(a.cooldown_remaining_s);
            } else if (a.cooldown_until !== null && a.cooldown_until !== undefined && a.cooldown_until !== '' && a.cooldown_until !== 0 && a.cooldown_remaining_s !== 0) {
              cooldownText = 'cooldown until ' + escapeHtml(String(a.cooldown_until));
            }

            const bindingsText = managed
              ? (typeof a.bindings === 'number' && Number.isFinite(a.bindings) ? String(a.bindings) : '0')
              : 'not taken over';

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
                    <th>Account ID</th>
                    <th>Selectable</th>
                    <th>Reason</th>
                    <th>Headroom</th>
                    <th>Window details</th>
                    <th>Cooldown</th>
                    <th>Bindings</th>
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
        ? new Date(value * 1000).toLocaleString('en-US') : 'unknown';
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
        if (!data || typeof data.configured !== 'boolean') throw new Error('Malformed status');
        const runs = Array.isArray(data.recent_runs) ? data.recent_runs : [];
        box.textContent = (data.configured ? 'External native Sub: ' + data.label : 'External Sub not configured')
          + '\\nChannel: SeatMux → ' + (data.native_cli || 'unknown') + ' / ' + (data.agent || 'unknown')
          + '\\nRequested model: ' + (data.requested_model || 'unknown') + '; actual served model: ' + (data.served_model || 'unknown')
          + '\\nTask result selected_account: ' + (data.selected_account || 'unknown')
          + '\\nEntry: ' + (data.ready ? 'Ready (real quota/authentication is determined by the task result; failures are not replayed across targets automatically)' : (data.error || 'unknown'));
        const accounts = Array.isArray(data.accounts) ? data.accounts : [];
        externalText('external-sub-accounts', !data.configured ? 'External Sub not configured, accounts unknown'
          : data.error && data.error !== 'no_enabled_accounts' ? 'Account status unknown: ' + data.error
          : 'Enabled accounts: ' + (Number.isInteger(data.enabled_accounts) ? data.enabled_accounts : 'unknown')
            + '\\n' + accounts.map(a => a.name + ' · ' + (a.max_parallel === 0 ? 'no per-account concurrency limit' : Number.isInteger(a.max_parallel) && a.max_parallel > 0 ? 'concurrency limit ' + a.max_parallel : 'concurrency limit unknown')).join('\\n')
            + '\\nAccount selection, leases and workspace isolation are handled by SeatMux');
        const q = data.quota;
        externalText('external-sub-quota', !q ? 'Official quota unknown (no valid snapshot obtained)'
          : 'Source: ' + (q.source || 'unknown') + ' · ' + (q.group || 'unknown')
            + '\\nFresh accounts: ' + q.fresh_accounts + '; stale: ' + q.stale_accounts + '; unknown: ' + q.unknown_accounts
            + '\\nBest available account headroom: ' + (typeof q.best_headroom === 'number' && Number.isFinite(q.best_headroom) && q.best_headroom >= 0 && q.best_headroom <= 1 ? Math.round(q.best_headroom * 100) + '%' : 'unknown')
            + '\\nLast observed: ' + externalTime(q.last_observed_at)
            + '\\nRead-only snapshot; the page does not call the vendor on refresh; headroom does not mean live generation is available');
        externalText('external-sub-runs', (runs.length ? runs.map(r => r.status + ' / native exit ' + r.native_exit_code
          + '\\nselected_account: ' + (r.selected_account || 'unknown') + ' (recorded account: ' + (r.account || 'unknown') + ') · ' + r.model
          + '\\nFinished: ' + externalTime(r.finished)).join('\\n\\n') : 'No task records for this model yet, result unknown')
          + '\\n\\n' + (data.history_source || 'History source unknown')
          + '\\nCurrent native task activity: unknown (account leases do not include the model and cannot be used to infer it; failures are not replayed across targets automatically)');
      } catch (error) {
        if (seq !== externalSubLoadSeq) return;
        box.textContent = 'Failed to read external Sub status: ' + error.message + '; this cannot be used to conclude Hydrogen is available';
        for (const id of ['external-sub-accounts', 'external-sub-quota', 'external-sub-runs']) {
          externalText(id, 'External Sub status unknown: read failed; previous data does not represent the current state');
        }
      }
    }

    function markHealthUnknown(message) {
      for (const id of ['current-models', 'recent-models', 'sys-status-text']) {
        const element = document.getElementById(id);
        if (element) element.innerText = message;
      }
      for (const [id, label] of [['session-table-body', 'binding'], ['breaker-table-body', 'circuit breaker']]) {
        const element = document.getElementById(id);
        if (element) element.innerHTML = '<tr><td colspan="6" style="color: var(--text-muted);">'
          + escapeHtml(message) + '; current ' + label + ' state unknown</td></tr>';
      }
      const status = document.getElementById('sys-status');
      if (status) status.style.color = 'var(--text-muted)';
    }

    async function loadAllData() {
      loadExternalSub();
      // Channel switches are read-only; separate from quota/health so an /admin/providers failure does not break existing charts
      const providerEpochAtStart = providerWriteEpoch;
      const providerLoadSeqAtStart = providerLoadSeq += 1;
      const providersPromise = fetch('/admin/providers')
        .then(r => {
          if (!r.ok) throw new Error('HTTP ' + r.status);
          return r.json();
        })
        .then(data => {
          // If the user saved during the request, or a newer poll exists, discard this possibly stale read
          if (providerEpochAtStart !== providerWriteEpoch) return;
          if (providerLoadSeqAtStart !== providerLoadSeq) return;
          applyProviders(data && data.providers);
        })
        .catch(err => {
          console.error('Failed to load channel state', err);
          renderProviderControls();
        });
      // Candidate models are also read-only; a separate chain so a failure does not break the quota/health charts
      const modelConfigPromise = loadModelConfig();
      // Quota and health come from independent endpoints; a failure or wait in one chain must not block the other.
      const quotaSeq = ++quotaLoadSeq;
      const quotaPromise = fetch('/admin/quota').then(r => {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      }).then(quotaRes => {
        if (quotaSeq !== quotaLoadSeq) return;
        renderQuotaProviders(quotaRes && quotaRes.providers);
        renderAccountPools(quotaRes && quotaRes.account_pools);
      }).catch(quotaErr => {
        console.error('Failed to load quota data', quotaErr);
        if (quotaSeq !== quotaLoadSeq) return;
        const msg = escapeHtml(quotaErr && quotaErr.message ? quotaErr.message : quotaErr);
        const quotaCards = document.getElementById('quota-cards');
        if (quotaCards) quotaCards.innerHTML = `<div class="card" style="color: var(--red);">Failed to read quota data: ${msg}</div>`;
        const accountPoolsBox = document.getElementById('account-pools');
        if (accountPoolsBox) accountPoolsBox.innerHTML = `<div class="card" style="color: var(--red);">Failed to read account pool data: ${msg}</div>`;
      });
      try {
        const healthSeq = ++healthLoadSeq;
        const healthRes = await fetch('/admin/health').then(r => {
          if (!r.ok) throw new Error('HTTP ' + r.status);
          return r.json();
        }).catch(err => {
          if (healthSeq === healthLoadSeq) {
            lastHealthSuccessTime = 0;
            markHealthUnknown('Failed to read health status, waiting for refresh');
          }
          throw err;
        });
        if (healthSeq !== healthLoadSeq) return;
        lastHealthSuccessTime = Date.now();

        const currentModels = document.getElementById('current-models');
        if (currentModels) {
          currentModels.innerText = !Array.isArray(healthRes.stats?.active) ? 'Runtime state unknown' : healthRes.stats.active.length === 0 ? 'Currently idle, no calls in progress' : healthRes.stats.active.map(m => `${m.alias} → ${m.provider} / ${m.model}${m.account ? ' [account ' + m.account + ']' : ''}`).join('\\n');
        }

        const recentModels = document.getElementById('recent-models');
        if (recentModels) {
          const recentList = Array.isArray(healthRes.stats?.recent) ? healthRes.stats.recent.filter(m => m.status >= 200 && m.status < 300 && m.error_class === 'ok') : [];
          recentModels.innerText = recentList.length === 0 ? 'No successful calls yet' : recentList.slice(-5).reverse().map(m => `${m.alias} → ${m.provider} / ${m.model}${m.account ? ' [account ' + m.account + ']' : ''}`).join('\\n');
        }

        // 1. System status
        const sysStatus = document.getElementById('sys-status');
        const sysText = document.getElementById('sys-status-text');
        if (sysStatus) {
          sysStatus.style.display = 'inline-flex';
          sysStatus.style.color = '';
        }
        if (sysText) sysText.innerText = 'Gateway online';

        // 2. Render Sessions
        const sBody = document.getElementById('session-table-body');
        if (sBody) {
          const rawSessions = healthRes.sessions || [];
          const sessionList = Array.isArray(rawSessions) ? rawSessions : Object.values(rawSessions);
          if (sessionList.length === 0) {
            sBody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 18px;">No active session bindings (new requests are bound intelligently based on the preferred model)</td></tr>';
          } else {
            let sHtml = '';
            for (const b of sessionList) {
              const sid = String(b.session_id || 'unknown');
              const provider = String(b.provider || b.provider_id || '-');
              const model = String(b.model || '-');
              const domain = String(b.cache_domain || '-');
              const age = b.age_s !== undefined ? Math.round(b.age_s) : '-';
              const state = b.routing_state;
              const stateLabel = state === 'preferred' ? 'Sticky holding'
                : state === 'degraded' ? 'Degraded stickiness, awaiting recovery check'
                : state === 'reselect' ? 'Binding invalid, awaiting re-routing' : 'Binding state unknown';
              const stateClass = state === 'preferred' ? 'is-ok'
                : state === 'degraded' || state === 'reselect' ? 'is-warn' : 'is-muted';
              sHtml += `
                <tr>
                  <td><strong>${escapeHtml(sid.slice(0, 16))}...</strong></td>
                  <td><span style="color: var(--primary-light);">${escapeHtml(provider)}</span></td>
                  <td>${escapeHtml(model)}</td>
                  <td>${escapeHtml(domain)}</td>
                  <td>${escapeHtml(age)}s ago</td>
                  <td><span class="acc-state ${stateClass}">${stateLabel}</span></td>
                </tr>
              `;
            }
            sBody.innerHTML = sHtml;
          }
        }

        // 3. Render Breakers
        const bBody = document.getElementById('breaker-table-body');
        if (bBody) {
          const breakers = healthRes.breakers || {};
          const bKeys = Object.keys(breakers);
          if (bKeys.length === 0) {
            bBody.innerHTML = '<tr><td colspan="6" style="text-align: center; color: var(--text-muted); padding: 18px;">All circuit breakers are closed and healthy</td></tr>';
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
                  <td>${state === 'CLOSED' ? '✅ Healthy and available' : '⚠️ Open or degraded'}</td>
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
      const timeLabel = new Date(lastHealthSuccessTime).toLocaleTimeString('en-US');
      const sysText = document.getElementById("sys-status-text");
      if (Date.now() - lastHealthSuccessTime > 15000) {
        markHealthUnknown('Health status is stale (last read: ' + timeLabel + ')');
      } else if (sysText) {
        sysText.innerText = "Gateway online (last read: " + timeLabel + ")";
      }
    }, 1000);
  </script>
</body>
</html>
"""
