/* 运营看板（仅管理员）：KPI / 趋势 / 成员使用情况 / 代办改密 */
(function () {
  'use strict';

  const $ = (s, r) => (r || document).querySelector(s);
  const WEEK = 7 * 86400;
  const MONTH = 30 * 86400;

  const state = {
    data: window.__ADMIN__ || { totals: {}, users: [], trend: [], days: 14 },
    q: '',
    role: '',
    activeOnly: false,
    sleeping: false,
    pwUid: 0,
    pwName: ''
  };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function num(n) { return Number(n || 0).toLocaleString('zh-CN'); }
  function compact(n) {
    n = Number(n || 0);
    if (n >= 1e9) return (n / 1e9).toFixed(1) + 'B';
    if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
    if (n >= 1e4) return (n / 1e4).toFixed(1) + 'w';
    if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k';
    return String(n);
  }
  function money(n) {
    n = Number(n || 0);
    if (!n) return '—';
    return '¥' + (n >= 100 ? n.toFixed(0) : n.toFixed(2));
  }
  function pad2(n) { return String(n).padStart(2, '0'); }
  function fmtDate(ts) {
    if (!ts) return '从未';
    const d = new Date(ts * 1000);
    return `${d.getMonth() + 1}/${d.getDate()} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }
  function relTime(ts) {
    if (!ts) return '从未';
    const diff = Date.now() / 1000 - ts;
    if (diff < 60) return '刚刚';
    if (diff < 3600) return Math.floor(diff / 60) + ' 分钟前';
    if (diff < 86400) return Math.floor(diff / 3600) + ' 小时前';
    if (diff < 86400 * 30) return Math.floor(diff / 86400) + ' 天前';
    return fmtDate(ts);
  }

  /* ---------- KPI ---------- */
  function renderKpis() {
    const t = state.data.totals || {};
    const c = state.data.cost || {};
    const days = state.data.days || 14;
    const done = (t.runs_finished || 0) + (t.runs_failed || 0);
    const rate = done ? Math.round((t.runs_finished || 0) * 100 / done) : 0;
    const llmLine = Number(c.llm || 0) > 0 ? money(c.llm) : '未计费';
    const gpuLine = Number(c.gpu || 0) > 0 ? money(c.gpu) : '未计费';
    // 环比只给累计量（账号 / 项目 / 累计运行）：区间量本来就按天算，
    // 再和昨天的快照相减是错的
    const cmp = state.data.compare || {};
    const prevDay = cmp.prev_day || '';
    const delta = cmp.delta || {};
    const dtag = key => {
      if (!prevDay || !(key in delta)) return '';
      const v = Number(delta[key] || 0);
      const cls = v > 0 ? 'up' : (v < 0 ? 'down' : 'flat');
      return `<span class="ad-kpi-d ${cls}" title="较 ${esc(prevDay)}">${v > 0 ? '+' : ''}${num(v)}</span>`;
    };
    // O10：成本构成堆叠条（LLM / GPU 两段），比两个并排数字更容易看出谁是大头
    const split = (() => {
      const tot = Number(c.total || 0);
      if (tot <= 0) return '';
      const lp = Math.max(0, Math.min(100, Math.round(Number(c.llm || 0) * 100 / tot)));
      return `<div class="ad-split" title="LLM ${esc(llmLine)} · GPU ${esc(gpuLine)}">`
        + `<i class="llm" style="width:${lp}%"></i><i class="gpu" style="width:${100 - lp}%"></i></div>`;
    })();
    const cards = [
      ['账号', num(t.users), `${num(t.admins)} 个管理员`, '', 'users'],
      ['近 7 天活跃', num(t.active_week), t.users ? `占全部 ${Math.round((t.active_week || 0) * 100 / t.users)}%` : '—'],
      ['项目', num(t.projects), `${num(t.experiments)} 个实验`, '', 'projects'],
      ['本周新增实验', num(t.exps_week), `累计 ${num(t.experiments)}`],
      ['累计运行', num(t.runs), `今日 +${num(t.runs_today)}`, '', 'runs'],
      ['运行中', num(t.runs_running), `成功 ${num(t.runs_finished)} · 失败 ${num(t.runs_failed)}`],
      ['运行成功率', rate + '%', `${num(done)} 次已结束`],
      [`花费（近 ${days} 天）`, money(c.total),
        `LLM ${llmLine} · GPU ${gpuLine}`,
        `${compact(c.llm_tokens)} tok · ${Number(c.gpu_hours || 0).toFixed(1)} 卡时`
          + (c.unpriced_hosts ? ` · ${c.unpriced_hosts} 台未填单价` : ''), '', split]
    ];
    $('#ad-kpis').innerHTML = cards.map(([k, v, s, s2, dk, extra]) => `
      <div class="ad-kpi">
        <div class="ad-kpi-k">${esc(k)}</div>
        <div class="ad-kpi-v">${esc(v)}${dk ? dtag(dk) : ''}</div>
        <div class="ad-kpi-s">${esc(s)}</div>
        ${s2 ? `<div class="ad-kpi-s">${esc(s2)}</div>` : ''}
        ${extra || ''}
      </div>`).join('');
  }

  /* ---------- 卡点警示带（O2） ---------- */
  function renderAlerts() {
    const a = state.data.alerts || {};
    const stale = a.stale || [];
    const queue = a.queue || [];
    const failing = a.failing || [];
    const host = $('#ad-alerts');
    const budget = state.data.budget || {};
    const budgetWarn = !!(budget.warn || budget.over);
    const total = stale.length + queue.length + failing.length + (budgetWarn ? 1 : 0);
    host.hidden = total === 0;
    if (!total) { host.innerHTML = ''; return; }
    const money = v => Number(v || 0).toFixed(2);
    const chips = [
      budgetWarn ? `本月花费 ${money(budget.cost)} / 阈值 ${money(budget.limit)}（${Number(budget.pct || 0)}%）` : '',
      stale.length ? `${stale.length} 个 run 心跳停了` : '',
      queue.length ? `${queue.length} 个排队超 1 小时` : '',
      failing.length ? `${failing.length} 个实验连续失败` : ''
    ].filter(Boolean).map(s => `<span class="ad-alert-chip">${esc(s)}</span>`).join('');
    const rows = [
      ...(budgetWarn ? [`<tr>
        <td><span class="ad-tag warn">${budget.over ? '超预算' : '接近预算'}</span></td>
        <td>${esc(budget.month || '')} 平台月度花费</td>
        <td class="faint">—</td>
        <td class="faint">—</td>
        <td class="tiny faint">LLM ${money(budget.llm_cost)} · GPU ${money(budget.gpu_cost)} ·
          合计 ${money(budget.cost)} / 阈值 ${money(budget.limit)}</td></tr>`] : []),
      ...stale.map(r => `<tr>
        <td><span class="ad-tag warn">僵尸</span></td>
        <td>run #${esc(r.id)} · ${esc(r.exp_title)}</td>
        <td>${esc(r.username)}</td>
        <td class="tiny">${esc(r.host_name)}</td>
        <td class="tiny faint">${esc(relTime(r.heartbeat_at || r.started_at))}没心跳</td></tr>`),
      ...queue.map(r => `<tr>
        <td><span class="ad-tag warn">排队</span></td>
        <td>${esc(r.exp_title)}</td>
        <td>${esc(r.username)}</td>
        <td class="faint">—</td>
        <td class="tiny faint">已等 ${esc(relTime(r.created_at))}</td></tr>`),
      ...failing.map(r => `<tr>
        <td><span class="ad-tag warn">连续失败</span></td>
        <td>${esc(r.exp_title)}</td>
        <td>${esc(r.username)}</td>
        <td class="faint">—</td>
        <td class="tiny faint">近 7 天失败 ${num(r.failed)} 次</td></tr>`)
    ].join('');
    host.innerHTML = `
      <div class="ad-alert-bar">
        <b>需要看一眼</b>${chips}
        <button type="button" class="btn ghost sm" id="ad-alert-toggle"
                aria-expanded="false" aria-controls="ad-alert-body">展开明细</button>
      </div>
      <div class="ad-alert-body" id="ad-alert-body" hidden>
        <div class="ad-tbl-wrap">
          <table class="mt ad-tbl"><thead><tr>
            <th>类型</th><th>对象</th><th>谁</th><th>主机</th><th>情况</th>
          </tr></thead><tbody>${rows}</tbody></table>
        </div>
      </div>`;
  }

  /* ---------- 趋势（双 Y 轴折线） ---------- */
  let trendT = null;

  function renderTrend() {
    const host = $('#ad-trend');
    const days = Number(state.data.days) || 14;
    const map = {};
    (state.data.trend || []).forEach(r => { map[r.d] = r; });
    const list = [];
    const now = new Date();
    for (let i = days - 1; i >= 0; i--) {
      const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() - i);
      const key = `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
      const row = map[key] || {};
      list.push({
        key, label: `${d.getMonth() + 1}/${d.getDate()}`,
        runs: Number(row.runs || 0), users: Number(row.new_users || 0)
      });
    }

    const W = Math.max(320, Math.round(host.clientWidth || 640));
    const H = 172;
    const pad = { l: 34, r: 34, t: 14, b: 24 };
    const iw = Math.max(60, W - pad.l - pad.r);
    const ih = H - pad.t - pad.b;
    const n = list.length;
    // 两个量纲差一个数量级（runs 个位数/十位，new_users 0-2），共用一轴会把账号线压成一条底边，
    // 所以左轴给 runs、右轴给新增账号，网格与刻度只跟左轴走
    const maxRuns = Math.max(1, ...list.map(x => x.runs));
    const maxUsers = Math.max(1, ...list.map(x => x.users));
    const xOf = i => pad.l + (n === 1 ? iw / 2 : i * iw / (n - 1));
    const yR = v => pad.t + ih - (v / maxRuns) * ih;
    const yU = v => pad.t + ih - (v / maxUsers) * ih;
    const step = days > 24 ? 4 : (days > 12 ? 2 : 1);
    const path = (vals, yFn) => vals.map((v, i) =>
      `${i ? 'L' : 'M'}${xOf(i).toFixed(1)},${yFn(v).toFixed(1)}`).join(' ');
    const dots = (vals, yFn, cls) => vals.map((v, i) =>
      `<circle class="${cls}" cx="${xOf(i).toFixed(1)}" cy="${yFn(v).toFixed(1)}" r="2.3"></circle>`).join('');

    const ticks = [...new Set([0, Math.round(maxRuns / 2), maxRuns])];
    const grid = ticks.map(v => `
      <line class="ad-grid" x1="${pad.l}" x2="${(pad.l + iw).toFixed(1)}"
            y1="${yR(v).toFixed(1)}" y2="${yR(v).toFixed(1)}"></line>
      <text class="ad-axis" x="${pad.l - 7}" y="${(yR(v) + 3.5).toFixed(1)}"
            text-anchor="end">${v}</text>`).join('');
    const axisR = `
      <text class="ad-axis" x="${(pad.l + iw + 7).toFixed(1)}" y="${(yU(maxUsers) + 3.5).toFixed(1)}">${maxUsers}</text>
      <text class="ad-axis" x="${(pad.l + iw + 7).toFixed(1)}" y="${(yU(0) + 3.5).toFixed(1)}">0</text>`;
    const xlab = list.map((x, i) => (i % step === 0 || i === n - 1)
      ? `<text class="ad-axis" x="${xOf(i).toFixed(1)}" y="${H - 7}" text-anchor="middle">${x.label}</text>`
      : '').join('');
    const hits = list.map((x, i) => {
      const w = n === 1 ? iw : iw / (n - 1);
      return `<rect class="ad-hit" data-i="${i}" x="${Math.max(pad.l, xOf(i) - w / 2).toFixed(1)}"
                    y="${pad.t}" width="${w.toFixed(1)}" height="${ih}"></rect>`;
    }).join('');

    host.innerHTML = `
      <svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}"
           role="img" aria-label="近 ${days} 天每日运行数与新增账号折线图">
        ${grid}${axisR}${xlab}
        <line class="ad-guide" x1="0" x2="0" y1="${pad.t}" y2="${(pad.t + ih).toFixed(1)}" style="opacity:0"></line>
        <path class="ad-line-user" d="${path(list.map(x => x.users), yU)}"></path>
        <path class="ad-line-run" d="${path(list.map(x => x.runs), yR)}"></path>
        ${dots(list.map(x => x.users), yU, 'ad-pt-user')}
        ${dots(list.map(x => x.runs), yR, 'ad-pt-run')}
        ${hits}
      </svg>
      <div class="ad-tip" role="status"></div>`;

    const guide = host.querySelector('.ad-guide');
    const tip = host.querySelector('.ad-tip');
    host.querySelectorAll('.ad-hit').forEach(el => {
      el.addEventListener('mouseenter', () => {
        const i = Number(el.dataset.i);
        const d = list[i], x = xOf(i);
        guide.setAttribute('x1', x);
        guide.setAttribute('x2', x);
        guide.style.opacity = 1;
        tip.innerHTML = `<b>${d.key}</b>　${d.runs} 次运行　${d.users} 个新账号`;
        tip.classList.add('on');
        const half = (tip.offsetWidth || 150) / 2 + 4;
        tip.style.left = `${Math.min(Math.max(x, half), W - half)}px`;
        tip.style.top = `${Math.max(24, Math.min(yR(d.runs), yU(d.users)) - 10)}px`;
      });
    });
    host.onmouseleave = () => {
      tip.classList.remove('on');
      guide.style.opacity = 0;
    };
    $('#ad-days').textContent = days;
  }

  /* ---------- 服务器 ---------- */
  function hostState(s) {
    if (s.running > 0) return ['运行中', 'on'];
    if (s.never_used) return ['从未连接', 'never'];
    const age = Date.now() / 1000 - (s.last_seen || 0);
    if (age < 86400) return ['今日活跃', 'ok'];
    if (age < WEEK) return ['本周活跃', 'ok'];
    if (age < 30 * 86400) return ['闲置', 'idle'];
    return ['长期闲置', 'idle'];
  }

  function utilCell(s) {
    if (!s.gpu) return '<span class="faint">—</span>';
    const days = Number(state.data.days) || 14;
    const pct = Math.round(Number(s.util || 0) * 100);
    return `<div class="ad-util" title="近 ${days} 天卡时 ÷ (${days}×24)，单卡口径"><i style="width:${
      Math.min(100, Math.max(0, pct))}%"></i></div>
      <span class="tiny faint mono">${pct}%</span>`;
  }

  function renderServers() {
    const list = state.data.servers || [];
    const body = $('#ad-host-body');
    const inUse = list.filter(s => s.running > 0).length;
    $('#ad-host-count').textContent = list.length
      ? `${list.length} 台 · ${inUse} 台运行中`
      : '—';
    $('#ad-host-empty').hidden = list.length > 0;
    if (!list.length) { body.innerHTML = ''; return; }
    body.innerHTML = list.map(s => {
      const [label, kind] = hostState(s);
      const price = Number(s.gpu_price_per_hour || 0);
      const lastRun = s.last_run
        ? `<span title="${esc(fmtDate(s.last_run))}">${esc(relTime(s.last_run))}</span>`
          + (s.last_status ? ` <span class="ad-st ${esc(s.last_status)}">${esc(s.last_status)}</span>` : '')
        : '<span class="faint">—</span>';
      return `<tr>
        <td><b>${esc(s.name)}</b></td>
        <td>${esc(s.owner)}</td>
        <td class="mono tiny">${esc(s.host)}:${esc(s.port)}<div class="faint">${esc(s.username)}</div></td>
        <td>${s.gpu
          ? `${price > 0
              ? `<span class="ad-tag" title="单卡 ¥${price.toFixed(2)}/小时">GPU</span>`
              : '<span class="ad-tag warn" title="未填单价：卡时照记，但不计入成本">GPU ⚠</span>'}
             ${Number(s.gpu_hours || 0) > 0
               ? `<div class="tiny faint">${Number(s.gpu_hours).toFixed(1)}h${
                   Number(s.gpu_cost || 0) > 0 ? ` · ${money(s.gpu_cost)}` : ''}</div>`
               : ''}`
          : '<span class="tiny faint">CPU</span>'}</td>
        <td>${utilCell(s)}</td>
        <td class="num">${num(s.experiments)}</td>
        <td class="num">${num(s.runs)}</td>
        <td class="num">${s.running ? `<b style="color:var(--accent)">${num(s.running)}</b>` : '—'}</td>
        <td title="${esc(fmtDate(s.last_seen))}">${esc(relTime(s.last_seen))}</td>
        <td><span class="ad-state ${kind}"><i></i>${label}</span></td>
        <td>${lastRun}</td>
      </tr>`;
    }).join('');
  }

  /* ---------- 模型 ---------- */
  function renderModels() {
    const list = state.data.models || [];
    const host = $('#ad-models');
    $('#ad-model-empty').hidden = list.length > 0;
    if (!list.length) { host.innerHTML = ''; return; }
    const maxCalls = Math.max(1, ...list.map(m => m.calls || 0));
    const totalCalls = list.reduce((a, m) => a + (m.calls || 0), 0);
    $('#ad-model-count').textContent =
      `${list.length} 个模型 · 累计 ${num(totalCalls)} 次调用`;
    host.innerHTML = list.map(m => {
      const bar = Math.round((m.calls || 0) * 100 / maxCalls);
      const share = totalCalls ? Math.round((m.calls || 0) * 100 / totalCalls) : 0;
      return `<div class="ad-model">
        <div class="ad-model-top">
          <b class="mono">${esc(m.model)}</b>
          <span class="mono tiny faint">${num(m.calls)} 次 · ${compact(m.tokens)} tok · ${money(m.cost)} · ${num(m.users)} 人</span>
        </div>
        <div class="ad-model-bar"><i style="width:${Math.max(2, bar)}%"></i></div>
        <div class="tiny faint">占总调用 ${share}% · 最近 ${esc(relTime(m.last_at))}</div>
      </div>`;
    }).join('');
  }

  /* ---------- 留存与活跃（O3） ---------- */
  function renderRetention() {
    const r = state.data.retention || {};
    const heat = r.heat || { days: [], rows: [] };
    $('#ad-ret-eyebrow').textContent =
      `沉睡 30 天 ${num((r.sleeping || []).length)} 人 · 热力图近 30 天`;
    $('#ad-ret-mini').innerHTML = [
      ['今日活跃', num(r.dau)],
      ['近 7 天', num(r.wau)],
      ['近 30 天', num(r.mau)],
      ['激活率', Math.round(Number(r.activation_rate || 0) * 100) + '%'],
      ['7 天内激活', `${num(r.activated)} 人`]
    ].map(([k, v]) => `<div class="ad-mini-i"><b>${esc(v)}</b><span>${esc(k)}</span></div>`).join('');
    if (!heat.rows.length) { $('#ad-heat').innerHTML = ''; $('#ad-heat').hidden = true; return; }
    $('#ad-heat').hidden = false;
    const head = heat.days.map((d, i) => `<i title="${esc(d)}">${
      (i === 0 || (i + 1) % 7 === 0) ? esc(d.slice(5)) : ''}</i>`).join('');
    const body = heat.rows.map(row => `<div class="ad-heat-row">
      <span class="ad-heat-name" title="${esc(row.username)}">${esc(row.username)}</span>
      ${row.cells.map((c, i) => `<i class="c${c}" title="${esc(heat.days[i])}：${c ? '有动作' : '无'}"></i>`).join('')}
    </div>`).join('');
    $('#ad-heat').innerHTML = `<div class="ad-heat-row ad-heat-head"><span></span>${head}</div>${body}`;
  }

  /* ---------- 协作产出（O5） ---------- */
  function renderProduce() {
    const p = state.data.produce || {};
    const rv = p.reviews || {};
    const rp = p.repro || {};
    const sh = p.shares || {};
    $('#ad-prod-eyebrow').textContent =
      `累计结论 ${num(p.conclusions)} · 本区间新增 ${num(p.conclusions_week)}`;
    $('#ad-prod-mini').innerHTML = [
      ['累计结论', num(p.conclusions)],
      ['完成复核', num(rv.done || 0)],
      ['附议', num(p.endorsements)],
      ['复现跑通', `${num(rp.ok)}/${num(rp.n)}`],
      ['分享 / 访问', `${num(sh.active)} / ${num(sh.views)}`],
      ['项目留言', num(p.messages)]
    ].map(([k, v]) => `<div class="ad-mini-i"><b>${esc(v)}</b><span>${esc(k)}</span></div>`).join('');
    drawProduceTrend();
  }

  function drawProduceTrend() {
    const host = $('#ad-prod-trend');
    if (!host) return;
    const days = Number(state.data.days) || 14;
    const map = {};
    ((state.data.produce || {}).trend || []).forEach(r => { map[r.d] = r; });
    const list = [];
    const now = new Date();
    for (let i = days - 1; i >= 0; i--) {
      const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() - i);
      const key = `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
      const r = map[key] || {};
      list.push({ key, label: `${d.getMonth() + 1}/${d.getDate()}`,
        c: Number(r.conclusions || 0), v: Number(r.reviews || 0), r: Number(r.repro || 0) });
    }
    const W = Math.max(300, Math.round(host.clientWidth || 640));
    const H = 132;
    const pad = { l: 26, r: 12, t: 10, b: 22 };
    const iw = Math.max(60, W - pad.l - pad.r);
    const ih = H - pad.t - pad.b;
    const n = list.length;
    const max = Math.max(1, ...list.map(x => Math.max(x.c, x.v, x.r)));
    const xOf = i => pad.l + (n === 1 ? iw / 2 : i * iw / (n - 1));
    const yOf = v => pad.t + ih - (v / max) * ih;
    const step = days > 24 ? 4 : (days > 12 ? 2 : 1);
    const line = vals => vals.map((v, i) =>
      `${i ? 'L' : 'M'}${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`).join(' ');
    const ticks = [...new Set([0, Math.round(max / 2), max])];
    const grid = ticks.map(v => `
      <line class="ad-grid" x1="${pad.l}" x2="${(pad.l + iw).toFixed(1)}"
            y1="${yOf(v).toFixed(1)}" y2="${yOf(v).toFixed(1)}"></line>
      <text class="ad-axis" x="${pad.l - 6}" y="${(yOf(v) + 3.5).toFixed(1)}"
            text-anchor="end">${v}</text>`).join('');
    const xlab = list.map((x, i) => (i % step === 0 || i === n - 1)
      ? `<text class="ad-axis" x="${xOf(i).toFixed(1)}" y="${H - 6}" text-anchor="middle">${x.label}</text>`
      : '').join('');
    host.innerHTML = `
      <svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img"
           aria-label="近 ${days} 天新增结论、完成复核、复现尝试">
        ${grid}${xlab}
        <path class="ad-line-repro" d="${line(list.map(x => x.r))}"></path>
        <path class="ad-line-user" d="${line(list.map(x => x.v))}"></path>
        <path class="ad-line-run" d="${line(list.map(x => x.c))}"></path>
        ${list.map((x, i) => `<circle class="ad-pt-run" cx="${xOf(i).toFixed(1)}"
             cy="${yOf(x.c).toFixed(1)}" r="2"></circle>`).join('')}
      </svg>`;
  }

  /* ---------- 失败归因（O4） ---------- */
  function renderFailures() {
    const f = state.data.failures || {};
    const top = f.top || [];
    $('#ad-fail-eyebrow').textContent =
      `本区间 ${num(f.total)} 次失败 · 成功 run 中位时长 ${Number(f.median_hours || 0).toFixed(1)}h`;
    $('#ad-fail-mini').innerHTML = [
      ['失败总次数', num(f.total)],
      ['成功 run 中位时长', `${Number(f.median_hours || 0).toFixed(1)} h`]
    ].concat((f.by_exp || []).slice(0, 3).map(e => [e.exp_title, `${num(e.failed)} 次失败`]))
      .map(([k, v]) => `<div class="ad-mini-i"><b>${esc(v)}</b><span title="${esc(k)}">${esc(k)}</span></div>`).join('');
    const body = $('#ad-fail-body');
    if (!top.length) {
      body.innerHTML = '<tr><td colspan="5" class="tiny faint">本区间没有失败记录。</td></tr>';
      return;
    }
    body.innerHTML = top.map(r => `<tr>
      <td class="mono tiny">${esc(r.sig)}</td>
      <td class="num">${num(r.n)}</td>
      <td class="num">${num(r.users)}</td>
      <td class="num">${r.rate ? Math.round(r.rate * 100) + '%' : '—'}
        <div class="tiny faint">${num(r.fixed)} 次后续跑通</div></td>
      <td class="tiny faint">${esc(relTime(r.last_at))}</td></tr>`).join('');
  }

  /* ---------- 安全概览（O6） ---------- */
  function renderSecurity() {
    const s = state.data.security || {};
    const acts = s.actions || [];
    $('#ad-sec-eyebrow').textContent = `本区间 ${num(s.events)} 条审计`;
    const maxN = Math.max(1, ...acts.map(a => a.n));
    $('#ad-sec-actions').innerHTML = acts.length
      ? acts.map(a => `<div class="ad-bar-row"><span title="${esc(a.action)}">${esc(a.action)}</span>
          <i><b style="width:${Math.max(2, Math.round(a.n * 100 / maxN))}%"></b></i>
          <em class="mono">${num(a.n)}</em></div>`).join('')
      : '<div class="tiny faint">本区间没有审计记录。</div>';
    $('#ad-sec-resets').innerHTML = (s.resets || []).length
      ? s.resets.map(r => `<div class="ad-li"><span>${esc(r.actor)} → ${esc(r.target)}</span>
          <em class="tiny faint">${esc(relTime(r.ts))}</em></div>`).join('')
      : '<div class="tiny faint">没有改密记录。</div>';
    $('#ad-sec-links').innerHTML = (s.open_links || []).length
      ? s.open_links.map(l => `<div class="ad-li"><span title="${esc(l.exp_title)}">${esc(l.exp_title)}</span>
          <em class="tiny faint">${esc(l.username)} · 看过 ${num(l.views)} 次</em></div>`).join('')
      : '<div class="tiny faint">没有「无密码且无过期」的分享链接。</div>';
    $('#ad-sec-dormant').innerHTML = (s.dormant || []).length
      ? s.dormant.map(u => `<div class="ad-li"><span>${esc(u.username)}</span>
          <em class="tiny faint">上次登录 ${esc(relTime(u.last_login))}</em></div>`).join('')
      : '<div class="tiny faint">没有超过 90 天没登录的账号。</div>';
  }

  /* ---------- AI 用量细分（O7） ---------- */
  function renderAi() {
    const a = state.data.ai || {};
    const st = a.by_stage || [];
    const ag = a.agent || {};
    const kk = a.kaka || {};
    const maxTok = Math.max(1, ...st.map(x => x.tokens));
    const stageBars = st.map(x => `<div class="ad-bar-row">
      <span class="mono" title="${esc(x.stage)}">${esc(x.stage)}</span>
      <i><b style="width:${Math.max(2, Math.round(x.tokens * 100 / maxTok))}%"></b></i>
      <em class="mono">${compact(x.tokens)}</em></div>`).join('');
    const matrix = (a.matrix || []).slice(0, 10).map(m => `<tr>
      <td class="mono tiny">${esc(m.model)}</td><td class="tiny">${esc(m.stage)}</td>
      <td class="num">${num(m.calls)}</td><td class="num">${compact(m.tokens)}</td></tr>`).join('');
    $('#ad-ai').innerHTML = `
      <div class="ad-sub">按用途（stage）花掉的 token</div>
      <div class="ad-bars">${stageBars || '<div class="tiny faint">还没有 AI 调用记录。</div>'}</div>
      <div class="ad-sub">模型 × 用途</div>
      <div class="ad-tbl-wrap"><table class="mt ad-tbl"><thead><tr>
        <th>模型</th><th>用途</th><th class="num">调用</th><th class="num">token</th>
      </tr></thead><tbody>${matrix || '<tr><td colspan="4" class="tiny faint">—</td></tr>'}</tbody></table></div>
      <div class="ad-mini ad-mini-sm">
        <div class="ad-mini-i"><b>${num(ag.n)}</b><span>Agent 任务 · ${num(ag.done)} 完成</span></div>
        <div class="ad-mini-i"><b>${Number(ag.steps || 0).toFixed(1)}</b><span>平均步数</span></div>
        <div class="ad-mini-i"><b>${Number(ag.minutes || 0).toFixed(1)} 分</b><span>平均耗时</span></div>
        <div class="ad-mini-i"><b>${num(kk.convs)}</b><span>Kaka 会话 · ${num(kk.msgs)} 条消息</span></div>
      </div>`;
  }

  /* ---------- 成员表 ---------- */
  function filtered() {
    const q = state.q.trim().toLowerCase();
    const now = Date.now() / 1000;
    return (state.data.users || []).filter(u => {
      if (state.role && u.role !== state.role) return false;
      if (state.activeOnly && (now - (u.last_active || 0)) > WEEK) return false;
      if (state.sleeping && (now - (u.last_active || 0)) <= MONTH) return false;
      if (!q) return true;
      return String(u.username || '').toLowerCase().includes(q)
        || String(u.email || '').toLowerCase().includes(q);
    });
  }

  function renderUsers() {
    const all = state.data.users || [];
    const rows = filtered();
    const body = $('#ad-tbody');
    $('#ad-count').textContent = `${rows.length} / ${all.length} 人`;
    $('#ad-empty').hidden = rows.length > 0;
    if (!rows.length) { body.innerHTML = ''; return; }
    body.innerHTML = rows.map(u => {
      const done = (u.runs_finished || 0) + (u.runs_failed || 0);
      const fresh = (Date.now() / 1000 - (u.last_active || 0)) < WEEK;
      return `<tr data-uid="${u.id}">
        <td>
          <div class="ad-user">
            <b>${esc(u.username)}</b>
            ${u.role === 'admin' ? '<span class="ad-tag">管理员</span>' : ''}
            ${fresh ? '<i class="ad-live" title="近 7 天有活动"></i>' : ''}
          </div>
          <div class="tiny faint">${esc(u.email || '未填邮箱')}</div>
        </td>
        <td>${u.role === 'admin' ? '管理员' : '成员'}</td>
        <td class="num">${num(u.projects)}${u.shared_projects ? `<div class="tiny faint">+${num(u.shared_projects)} 协作</div>` : ''}</td>
        <td class="num">${num(u.experiments)}</td>
        <td class="num">${num(u.runs)}${u.runs_running ? `<div class="tiny" style="color:var(--accent)">${num(u.runs_running)} 运行中</div>` : ''}
          <div class="tiny faint">${u.activate_hours == null ? '未激活' : `激活 ${Number(u.activate_hours).toFixed(1)}h`}</div></td>
        <td class="num">${num(u.runs_finished)} / ${num(u.runs_failed)}${done ? '' : '<div class="tiny faint">未运行</div>'}</td>
        <td class="num">${u.hosts ? num(u.hosts) : '<span class="faint">—</span>'}</td>
        <td>${u.main_model
          ? `<span class="mono tiny">${esc(u.main_model)}</span>
             <div class="tiny faint">${(u.models || []).length > 1
               ? `共 ${u.models.length} 个模型`
               : `${num(u.llm_calls)} 次调用`}</div>`
          : '<span class="faint">—</span>'}</td>
        <td class="num">${compact(u.tokens)}<div class="tiny faint" title="${esc(
          `近 ${state.data.days} 天：LLM ${money(u.llm_cost)} · GPU ${money(u.gpu_cost)}（${Number(u.gpu_hours || 0).toFixed(1)} 卡时）`)}">${esc(
          (Number(u.llm_cost || 0) + Number(u.gpu_cost || 0)) > 0
            ? money(Number(u.llm_cost || 0) + Number(u.gpu_cost || 0))
            : '未计费')}</div></td>
        <td title="${esc(fmtDate(u.last_active))}">${esc(relTime(u.last_active))}
          <div class="tiny faint">${u.streak ? `连续 ${num(u.streak)} 天` : '今天没动作'}</div></td>
        <td><button type="button" class="btn ghost sm ad-pw" data-uid="${u.id}"
              data-name="${esc(u.username)}">改密码</button></td>
      </tr>`;
    }).join('');
  }

  function renderAll() {
    renderKpis();
    renderAlerts();
    renderTrend();
    renderRetention();
    renderServers();
    renderModels();
    renderAi();
    renderFailures();
    renderProduce();
    renderSecurity();
    renderUsers();
    const ts = state.data.generated_at;
    $('#ad-stamp').textContent = ts ? `生成于 ${fmtDate(ts)}` : '—';
    document.querySelectorAll('[data-days]').forEach(b => {
      b.classList.toggle('on', Number(b.dataset.days) === Number(state.data.days));
    });
  }

  /* ---------- 改密 ---------- */
  function openPw(uid, name) {
    state.pwUid = uid;
    state.pwName = name;
    $('#ad-mask-who').textContent = `正在重置「${name}」的登录密码`;
    const inp = $('#ad-pw');
    inp.value = '';
    inp.type = 'password';
    $('#ad-pw-show').checked = false;
    const st = $('#ad-pw-state');
    st.textContent = '—';
    st.classList.remove('ok-text', 'warn-text');
    $('#ad-mask').hidden = false;
    setTimeout(() => inp.focus(), 30);
  }

  function closePw() {
    $('#ad-mask').hidden = true;
    state.pwUid = 0;
    state.pwName = '';
  }

  function randomPw() {
    const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789';
    const buf = new Uint32Array(12);
    if (window.crypto && window.crypto.getRandomValues) {
      window.crypto.getRandomValues(buf);
    } else {
      for (let i = 0; i < buf.length; i++) buf[i] = Math.floor(Math.random() * 4294967296);
    }
    return Array.from(buf, n => chars[n % chars.length]).join('');
  }

  async function submitPw() {
    const pw = ($('#ad-pw').value || '').trim();
    const st = $('#ad-pw-state');
    if (pw.length < 6 || pw.length > 128) {
      st.textContent = '密码需 6-128 位';
      st.classList.add('warn-text');
      return;
    }
    if (!state.pwUid) return;
    const btn = $('#ad-pw-go');
    btn.disabled = true;
    try {
      await api(`/api/users/${state.pwUid}/password`, { method: 'POST', body: { password: pw } });
      st.classList.remove('warn-text');
      st.classList.add('ok-text');
      st.textContent = `已重置为：${pw}（请复制后告知对方）`;
      toast(`已重置「${state.pwName}」的密码`);
    } catch (e) {
      st.classList.remove('ok-text');
      st.classList.add('warn-text');
      st.textContent = (e && e.message) || '改密失败';
    } finally {
      btn.disabled = false;
    }
  }

  /* ---------- 刷新 / 导出 ---------- */
  async function refresh(days) {
    const btn = $('#ad-refresh');
    btn.disabled = true;
    try {
      state.data = await api(`/api/admin/overview?days=${days}`, { noCache: true });
      renderAll();
    } catch (e) {
      toast((e && e.message) || '刷新失败', true);
    } finally {
      btn.disabled = false;
    }
  }

  function downloadCsv(name, head, rows) {
    const csv = [head, ...rows]
      .map(r => r.map(c => `"${String(c == null ? '' : c).replace(/"/g, '""')}"`).join(','))
      .join('\r\n');
    const blob = new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `${name}-${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }

  function exportUsers() {
    const head = ['用户名', '角色', '邮箱', '项目', '协作项目', '实验', '运行', '运行中',
      '成功', '失败', '结论', '主机数', '主要模型', '用过模型数', 'Token', '成本',
      '最后活跃', '连续活跃天数', '激活用时(h)', '注册时间'];
    const rows = (state.data.users || []).map(u => [
      u.username, u.role === 'admin' ? '管理员' : '成员', u.email || '',
      u.projects, u.shared_projects, u.experiments, u.runs, u.runs_running,
      u.runs_finished, u.runs_failed, u.conclusions, u.hosts,
      u.main_model || '', (u.models || []).length, u.tokens,
      Number(u.cost || 0).toFixed(4), fmtDate(u.last_active),
      u.streak || 0, u.activate_hours == null ? '未激活' : Number(u.activate_hours).toFixed(1),
      fmtDate(u.created_at)
    ]);
    downloadCsv('运营看板-成员', head, rows);
  }

  function exportHosts() {
    const head = ['主机', '归属', '地址', '端口', '登录用户', '算力', '单卡单价', '实验', '运行',
      '运行中', '最近连接', '状态', '最近一次 run', '最近 run 状态'];
    const rows = (state.data.servers || []).map(s => [
      s.name, s.owner, s.host, s.port, s.username, s.gpu ? 'GPU' : 'CPU',
      Number(s.gpu_price_per_hour || 0).toFixed(2), s.experiments, s.runs, s.running,
      fmtDate(s.last_seen), hostState(s)[0], fmtDate(s.last_run), s.last_status || ''
    ]);
    downloadCsv('运营看板-服务器', head, rows);
  }

  function exportModels() {
    const head = ['模型', '调用次数', 'Token', '成本', '使用人数', '最近调用'];
    const rows = (state.data.models || []).map(m => [
      m.model, m.calls, m.tokens, Number(m.cost || 0).toFixed(4), m.users, fmtDate(m.last_at)
    ]);
    downloadCsv('运营看板-模型', head, rows);
  }

  /* ---------- 绑定 ---------- */
  function bind() {
    $('#ad-q').addEventListener('input', e => { state.q = e.target.value; renderUsers(); });
    $('#ad-role').addEventListener('change', e => { state.role = e.target.value; renderUsers(); });
    $('#ad-active-only').addEventListener('change', e => {
      state.activeOnly = e.target.checked;
      renderUsers();
    });
    $('#ad-sleeping').addEventListener('change', e => {
      state.sleeping = e.target.checked;
      renderUsers();
    });
    // 明细表是每次重绘生成的，用委托绑在容器上，刷新后不会丢
    $('#ad-alerts').addEventListener('click', e => {
      const btn = e.target.closest('#ad-alert-toggle');
      if (!btn) return;
      const body = $('#ad-alert-body');
      const open = body.hidden;
      body.hidden = !open;
      btn.setAttribute('aria-expanded', String(open));
      btn.textContent = open ? '收起明细' : '展开明细';
    });
    $('#ad-tbody').addEventListener('click', e => {
      const btn = e.target.closest('.ad-pw');
      if (!btn) return;
      openPw(Number(btn.dataset.uid), btn.dataset.name || '');
    });
    $('#ad-mask-x').addEventListener('click', closePw);
    $('#ad-mask-cancel').addEventListener('click', closePw);
    $('#ad-mask').addEventListener('click', e => { if (e.target.id === 'ad-mask') closePw(); });
    $('#ad-pw-gen').addEventListener('click', () => {
      const inp = $('#ad-pw');
      inp.value = randomPw();
      inp.type = $('#ad-pw-show').checked ? 'text' : 'password';
      inp.select();
    });
    $('#ad-pw-show').addEventListener('change', e => {
      $('#ad-pw').type = e.target.checked ? 'text' : 'password';
    });
    $('#ad-pw').addEventListener('keydown', e => { if (e.key === 'Enter') submitPw(); });
    $('#ad-pw-go').addEventListener('click', submitPw);
    $('#ad-refresh').addEventListener('click', () => refresh(Number(state.data.days) || 14));
    $('#ad-export').addEventListener('click', exportUsers);
    $('#ad-host-export').addEventListener('click', exportHosts);
    $('#ad-model-export').addEventListener('click', exportModels);
    document.querySelectorAll('[data-days]').forEach(b => {
      b.addEventListener('click', () => refresh(Number(b.dataset.days)));
    });
    // 折线按容器实际宽度绘制，窗口宽度变化后重画（节流，避免拖动时连续重排）
    window.addEventListener('resize', () => {
      clearTimeout(trendT);
      trendT = setTimeout(() => { renderTrend(); drawProduceTrend(); }, 150);
    });
    document.addEventListener('keydown', e => {
      if (e.key === 'Escape' && !$('#ad-mask').hidden) closePw();
    });
  }

  renderAll();
  bind();
})();
