/* 实验详情页交互：方案生成 → 代码编辑 → 运行监控 → 结论 */
const EXP_ID = window.__EXP__.id;
const HOSTS = window.__HOSTS__ || [];
let EXP = window.__EXP__;

/* R5：记录最近访问的实验，⌘K 空态与搜索页「最近访问」共用 */
(function recordRecentVisit() {
  try {
    const KEY = 'rekit-recent-visits';
    const rows = JSON.parse(localStorage.getItem(KEY) || '[]') || [];
    const item = { id: EXP.id, title: EXP.title, href: '/exp/' + EXP.id };
    const next = [item].concat(rows.filter(x => x && x.id !== EXP.id)).slice(0, 5);
    localStorage.setItem(KEY, JSON.stringify(next));
  } catch (e) { /* 隐私模式不记录 */ }
})();

/* R8：审计 / AI 输出不再随首屏 JSON 下发，打开对应面板时再取，加载失败可重试 */
async function loadAudits(force) {
  if ((EXP.__audits_loaded && !force) || EXP.__auditsLoading) return;
  EXP.__auditsLoading = true;
  try {
    EXP.audits = (await api(`/api/experiments/${EXP_ID}/audits`, { noCache: true })) || [];
    EXP.__audits_loaded = true;
    safeRender(renderAudits);
    safeRender(updatePreviews);
  } catch (e) {
    const body = $('audit-body');
    if (body) body.innerHTML = '<div class="empty">审计记录加载失败。收起再展开面板可重试。</div>';
  } finally {
    EXP.__auditsLoading = false;
  }
}

async function loadAITrust(force) {
  if ((EXP.__ai_loaded && !force) || EXP.__aiLoading) return;
  EXP.__aiLoading = true;
  try {
    EXP.ai_outputs = (await api(`/api/experiments/${EXP_ID}/ai-outputs`, { noCache: true })) || [];
    EXP.__ai_loaded = true;
    safeRender(renderAITrust);
    safeRender(updatePreviews);
  } catch (e) {
    const box = $('ai-trust-body');
    if (box) box.innerHTML = '<div class="empty">AI 输出加载失败。收起再展开面板可重试。</div>';
  } finally {
    EXP.__aiLoading = false;
  }
}
let LLM_OK = window.__LLM_OK__;
const PERM = window.__PERM__ || {
  can_write: true, can_run: true, can_delete: true, can_share: true, can_manage: true
};

/* F14：实验累计 GPU 花费（主机单价 × 时长 × 卡数），没设单价就明确说没计 */
(async function loadExpCost() {
  const el = document.getElementById('meta-cost');
  if (!el) return;
  try {
    const c = await api(`/api/experiments/${EXP_ID}/cost`);
    if (!c.runs || !c.runs.length) return;
    const total = Number(c.total || 0);
    el.innerHTML = total > 0
      ? `<span class="tiny">成本 ≈ ${total.toFixed(2)} 元 · ${c.gpu_hours} GPU·时</span>`
      : `<span class="tiny faint">成本未计（主机未设单价）</span>`;
    el.title = `共 ${c.runs.length} 次运行；${c.unpriced_runs} 次因主机未设单价未计费`;
  } catch (e) { /* 成本只是附加信息，取不到就不打扰用户 */ }
})();

function applyPerms() {
  const hide = ids => ids.forEach(id => { const el = document.getElementById(id); if (el) el.style.display = 'none'; });
  if (!PERM.can_write) hide([
    'btn-mode', 'btn-tags', 'btn-archive', 'btn-replan', 'btn-recode',
    'btn-plan', 'btn-code', 'btn-save-code', 'btn-swap-innov',
    'btn-edit-criteria', 'btn-summarize', 'btn-self-review', 'btn-save-conclusion',
    'btn-add-hypothesis'
  ]);
  if (!PERM.can_run) hide(['btn-run', 'btn-stop', 'btn-smoke']);
  if (!PERM.can_delete) hide(['btn-delete-exp']);
  if (!PERM.can_share) hide(['btn-share-settings', 'btn-observe']);
}

const S = {
  series: {},          // name -> [{v,s,t}]
  files: EXP.files || [],
  curFile: null,
  dirty: false,
  status: EXP.status,
  run: EXP.latest_run,
  clockSkew: (window.__EXP__.server_now * 1000) - Date.now(),
  es: null,
  drawTimer: null,
  logCount: 0,
  logLines: [],        // 全量日志行 {text, kind}，供搜索/筛选/折叠
  logFilter: 'all',
  logSearch: '',
  logFold: false,
  logLimit: 400,       // 可视窗口渲染，避免长日志撑爆 DOM
  reconnectFailures: 0,
  seenEventIds: new Set(),
  lastEventId: '',      // T33：自管重连时用它续传，避免断线期间的事件丢失
  overlay: false,       // A4：是否把历史 run 叠加到同一张图上
  overlayData: null,    // U1/U2：/series 原始响应，切换图例时不再重复请求
  overlayHidden: new Set(), // U2：被手动隐藏的 run_id
  overlayBase: null,    // U2：基线 run_id
  overlayX: 'step',     // U2：横轴 step | wall
  overlayDiff: false,   // U2：只看差异明显的曲线
  lastPrecheck: null,   // U3：最近一次提交前预检结果，用于提交后回看
  lastCodeError: '',    // 上一次生成代码失败的原因：代码写不出来时，方案里多半缺指标/基线/实现细节
};

/* F4：代码编辑自动保存 / 离开保护（与设置页 R7 同一套约定） */
let autoSaveTimer = null;
let saveCodePromise = null;
let codeNavBypass = false;
const AUTO_SAVE_MS = 1600;
function codeSaveState(text) {
  const el = $('code-save-state');
  if (el) el.textContent = text || '';
}
function cancelAutoSave() {
  if (autoSaveTimer) { clearTimeout(autoSaveTimer); autoSaveTimer = null; }
}
function scheduleAutoSave() {
  cancelAutoSave();
  codeSaveState('未保存');
  if (!PERM.can_write) return;
  autoSaveTimer = setTimeout(() => {
    autoSaveTimer = null;
    saveCode(true).catch(() => { /* 失败保持 dirty，saveCode 内已 toast */ });
  }, AUTO_SAVE_MS);
}
function hasUnsavedCode() { return !!(S && S.dirty); }
window.addEventListener('beforeunload', e => {
  if (!hasUnsavedCode() || codeNavBypass) return;
  e.preventDefault();
  e.returnValue = '';
  return '';
});
// 站内跳转拦截：有未保存修改时先确认，选「留下保存」留在当前页
document.addEventListener('click', e => {
  if (!hasUnsavedCode() || codeNavBypass) return;
  const a = e.target.closest('a[href]');
  if (!a || a.target || a.hasAttribute('download')) return;
  let url;
  try { url = new URL(a.href, location.href); } catch (err) { return; }
  if (url.origin !== location.origin) return;
  if (url.pathname === location.pathname && url.search === location.search && url.hash) return;
  e.preventDefault();
  const go = () => { codeNavBypass = true; location.href = a.href; };
  if (typeof confirmDanger !== 'function') { go(); return; }
  confirmDanger({
    title: '有未保存的代码修改', level: 'warn',
    message: '当前代码文件还有没保存的修改，现在离开会丢失。',
    consequences: ['代码改动不会被保存', '可先选「留下」回到编辑器再保存'],
    confirmText: '仍然离开', cancelText: '留下保存'
  }).then(ok => { if (ok) go(); });
}, true);

const $ = id => document.getElementById(id);

document.addEventListener('click', e => {
  const btn = e.target.closest && e.target.closest('[data-preview-action]');
  if (!btn) return;
  e.stopPropagation();
  const kind = btn.dataset.previewAction;
  if (kind === 'plan') doPlan();
  else if (kind === 'code') doCode();
});

/* ---------------- 缩略卡片 ---------------- */
function cleanText(text, limit = 150) {
  return String(text || '').replace(/\s+/g, ' ').trim().slice(0, limit);
}

const AI_TIERS = {
  verified: { label: '实测支持', cls: 'ok' },
  supported: { label: '日志/代码支持', cls: 'ok' },
  inferred: { label: 'AI 推断', cls: 'run' },
  external: { label: '外部知识', cls: 'idle' },
  unverified: { label: '待验证', cls: 'warn' },
};

function renderAITrust() {
  const box = $('ai-trust-body');
  const list = EXP.ai_outputs || [];
  if (!box) return;
  if (!EXP.__ai_loaded && !Array.isArray(EXP.ai_outputs)) {
    box.innerHTML = '<div class="empty">AI 输出按需加载，展开本面板后显示。</div>';
    return;
  }
  if (!list.length) {
    box.innerHTML = '<div class="empty">还没有 AI 输出记录。生成方案、代码、总结或诊断后会自动登记。</div>';
    return;
  }
  const badges = list.map(o => {
    const tier = AI_TIERS[o.tier] || AI_TIERS.unverified;
    const claims = ((o.content || {}).claims || []).slice(0, 3);
    const ev = o.evidence || {};
    const chips = [
      ev.metrics && ev.metrics.length ? `指标 ${ev.metrics.length}` : '',
      ev.sources && ev.sources.length ? `证据 ${ev.sources.length}` : '',
      ev.unverified_numbers && ev.unverified_numbers.length ? `未核数字 ${ev.unverified_numbers.length}` : '',
      ev.commit ? 'commit' : '',
      ev.line_no ? `日志行 ${ev.line_no}` : '',
    ].filter(Boolean).map(x => `<span class="preview-tag">${esc(x)}</span>`).join('');
    return `<div class="card card-pad" style="margin-bottom:10px">
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <span class="badge ${tier.cls}">${tier.label}</span>
        <span class="tiny mono">${esc(o.kind)}</span>
        <span class="tiny faint">${fmtTime(o.created_at)}</span>
      </div>
      <div style="margin:8px 0 6px;font-size:12.5px">${esc(o.summary || '（无摘要）')}</div>
      <div style="margin-bottom:8px">${chips || '<span class="tiny faint">无直接证据</span>'}</div>
      <details><summary class="tiny faint" style="cursor:pointer">查看逐句分级</summary>
        <ul style="margin:8px 0 0;padding-left:18px;color:var(--muted);font-size:11.5px;line-height:1.7">
          ${claims.map(c => `<li><b>${(AI_TIERS[c.tier] || AI_TIERS.unverified).label}</b>：${esc(c.text)}</li>`).join('') || '<li>无逐句记录</li>'}
        </ul>
      </details>
    </div>`;
  }).join('');
  box.innerHTML = badges;
}

const KAKA_TIER_LABEL = {
  verified: '实测支持', supported: '日志/代码支持', inferred: 'AI 推断',
  external: '外部知识', unverified: '待验证'
};

async function renderKaka() {
  try {
    const ws = await api(`/api/experiments/${EXP_ID}/kaka`);
    $('kaka-stage').textContent = `卡卡：当前阶段 · ${ws.stage_label}`;
    $('kaka-run').textContent = ws.latest_run
      ? `run #${ws.latest_run.id} · ${statusLabel(ws.latest_run.status)}` : '尚无运行';
    const tier = (ws.monitor || {}).tier || 'unverified';
    const tierEl = $('kaka-tier');
    tierEl.textContent = KAKA_TIER_LABEL[tier] || '待验证';
    tierEl.className = 'badge ' + (tier === 'verified' ? 'ok' : tier === 'inferred' ? 'run'
      : tier === 'unverified' ? 'warn' : 'idle');
    $('kaka-monitor').textContent = (ws.monitor || {}).message || '';
    $('kaka-blockers').innerHTML = (ws.blockers || []).map(b =>
      `<span class="badge warn">${esc(b)}</span>`).join('');
    $('kaka-actions').innerHTML = (ws.next_actions || []).map(a =>
      `<button type="button" data-kaka-action="${esc(a.key)}">${esc(a.label)}</button>`).join('') +
      '<button type="button" class="primary" data-kaka-action="ask">问卡卡…</button>';
  } catch (e) {
    $('kaka-monitor').textContent = '卡卡暂时读不到实验记录：' + e.message;
  }
}

function setupKakaActions() {
  const box = $('kaka-actions');
  if (!box) return;
  box.addEventListener('click', async e => {
    const btn = e.target.closest('[data-kaka-action]');
    if (!btn) return;
    const key = btn.dataset.kakaAction;
    if (key === 'ask') {
      document.dispatchEvent(new CustomEvent('kaka:open'));
      return;
    }
    if (key === 'criteria') {
      (document.getElementById('criteria-card') || document.querySelector('[data-work-card="criteria"]'))
        ?.scrollIntoView({ behavior: scrollAnim(), block: 'start' });
      return;
    }
    if (key === 'refresh') { await renderKaka(); return; }
    if (key === 'plan' || key === 'code') {
      const old = btn.textContent;
      btn.disabled = true;
      btn.textContent = key === 'plan' ? '写方案中…' : '写脚本中…';
      toast(key === 'plan' ? '已开始写实验方案，完成后会自动刷新' : '已开始写实验脚本，完成后会自动刷新');
      try {
        if (key === 'plan') await doPlan(); else await doCode();
      } catch (err) { toast(err.message, true); }
      setTimeout(renderKaka, 1500);
      return;
    }
    if (key === 'summary') { toast('正在总结结果…'); await doSummarize(); await renderKaka(); return; }
  });
}

function setPreview(id, tag, text, action) {
  const el = $(id);
  if (!el) return;
  const cta = action
    ? `<button type="button" class="preview-cta" data-preview-action="${esc(action.kind)}">${esc(action.label)}</button>`
    : '';
  const html = `<span class="preview-tag">${esc(tag)}</span><span data-i18n-raw>${esc(text || '暂无内容')}</span>${cta}`;
  el.classList.toggle('is-empty', !text || /还没有|暂无/.test(text));
  if (el.innerHTML !== html) el.innerHTML = html;
}

function updatePreviews() {
  const idea = cleanText(($('innov-text') || {}).textContent, 130);
  setPreview('preview-idea', '研究问题', idea || (EXP.innovation || '').slice(0, 130));
  const planText = cleanText(($('plan-body') || {}).textContent, 160);
  setPreview('preview-plan', '实验方案', planText || '还没有生成实验方案',
    planText ? null : { kind: 'plan', label: '生成方案' });
  const codeLoc = (EXP.placement || {}).remote_dir || (EXP.placement || {}).planned_dir || '';
  setPreview('preview-code', '实验代码', S.files.length
    ? `${S.files.length} 个文件 · 入口 ${S.curFile || (S.files[0] && S.files[0].path) || 'main.py'}`
      + (codeLoc ? ` · 服务器目录 ${codeLoc}` : '')
    : '还没有生成实验代码', S.files.length ? null : { kind: 'code', label: '生成代码' });
  setPreview('preview-summary', '实验结论', cleanText(($('summary-body') || {}).textContent, 160) || '还没有生成实验结论');
  const hypCounts = (EXP.hypotheses || {}).counts || {};
  setPreview('preview-hypotheses', '假设台账', hypCounts.total
    ? `${hypCounts.total} 条 · 支持 ${hypCounts.supported || 0} · 待判定 ${hypCounts.pending || 0}`
    : '还没有假设');
  setPreview('preview-criteria', '预注册判据', cleanText(($('criteria-body') || {}).textContent, 160) || '还没有设置判据');
  setPreview('preview-audit', '过程审计', EXP.__audits_loaded
    ? (cleanText(($('audit-count') || {}).textContent, 40) || '0 条记录') : '打开面板查看');
  setPreview('preview-trust', 'AI 可信', EXP.__ai_loaded
    ? ((EXP.ai_outputs || []).length
      ? `${(EXP.ai_outputs || []).length} 条输出 · ${(EXP.ai_outputs || []).filter(x => x.tier === 'verified').length} 条实测支持 · ${(EXP.ai_outputs || []).filter(x => x.tier === 'unverified').length} 条待验证`
      : '还没有 AI 输出记录')
    : '打开面板查看');
  setPreview('preview-usage', '成本复现', cleanText(($('usage-body') || {}).textContent, 160) || '还没有用量数据');
}

/* U10：卡片展开状态记在本地，刷新 / 换 tab 回来不重置 */
const CARD_STATE_KEY = 'rekit.workCards';

function readCardState() {
  try { return JSON.parse(localStorage.getItem(CARD_STATE_KEY) || '{}') || {}; }
  catch (e) { return {}; }
}

function writeCardState(name, open) {
  try {
    const st = readCardState();
    st[name] = !!open;
    localStorage.setItem(CARD_STATE_KEY, JSON.stringify(st));
  } catch (e) { /* 隐私模式写不了就算了 */ }
}

/* I8：精简 / 完整视图（默认完整，个人偏好存 localStorage） */
const FOCUS_KEY = 'rekit.expFocus';
let focusMode = false;
let focusApplying = false;

function currentFocusStage() {
  const st = String((EXP && EXP.status) || (S && S.status) || '').toLowerCase();
  if (['done', 'finished', 'completed'].includes(st)) return 'summary';
  if (st === 'planned' || st === 'coded' || st === 'running' || st === 'failed') return 'code';
  return 'plan';
}

function currentFocusPhase() {
  const st = String((EXP && EXP.status) || (S && S.status) || '').toLowerCase();
  if (['done', 'finished', 'completed'].includes(st)) return 'summary';
  if (st === 'coded' || st === 'running' || st === 'failed') return 'run';
  if (st === 'planned') return 'code-gen';
  return 'plan';
}

function setFocusMin(card, on) {
  card.classList.toggle('focus-min', !!on);
  const head = Array.prototype.find.call(card.children || [], x => x.classList && x.classList.contains('sec-head'));
  if (!head) return;
  let b = head.querySelector(':scope > .focus-min-toggle');
  if (on) {
    if (!b) {
      b = document.createElement('button');
      b.type = 'button';
      b.className = 'work-toggle focus-min-toggle';
      b.textContent = '查看 →';
      const title = head.querySelector('.sec-title');
      b.setAttribute('aria-label', '查看' + ((title && title.textContent.trim()) || ''));
      const name = card.dataset.workCard;
      b.onclick = e => { e.stopPropagation(); toggleWork(name); };
      head.appendChild(b);
    }
    b.hidden = false;
  } else if (b) {
    b.hidden = true;
  }
}

function applyFocusMode() {
  if (focusApplying) return;
  focusApplying = true;
  try {
    const cur = currentFocusStage();
    document.body.classList.toggle('exp-focus', focusMode);
    document.body.dataset.focusPhase = focusMode ? currentFocusPhase() : '';
    const btn = $('btn-focus-mode');
    if (btn) {
      btn.setAttribute('aria-pressed', String(focusMode));
      btn.textContent = focusMode ? '完整模式' : '精简模式';
      btn.title = focusMode
        ? '切回完整模式：显示全部卡片与操作'
        : '精简模式只保留当前阶段与下一步；其他卡片收成一行，可随时切回完整模式';
    }
    document.querySelectorAll('#work-grid .work-card').forEach(card => {
      const name = card.dataset.workCard;
      const isCur = focusMode && name === cur;
      card.classList.toggle('focus-current', isCur);
      setFocusMin(card, focusMode && !isCur);
    });
    if (focusMode) {
      const c = document.querySelector(`#work-grid [data-work-card="${cur}"]`);
      if (c && !c.classList.contains('open')) setWorkOpen(cur, true);
    }
  } finally {
    focusApplying = false;
  }
}

function setWorkOpen(name, open) {
  const card = document.querySelector(`[data-work-card="${name}"]`);
  const body = document.querySelector(`[data-work-body="${name}"]`);
  const btn = document.querySelector(`[data-work-toggle="${name}"]`);
  if (!card || !body || !btn) return;
  card.classList.toggle('open', open);
  body.style.display = open ? '' : 'none';
  btn.textContent = open ? '收起 ↑' : '查看 →';
  btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  writeCardState(name, open);
  if (open) {
    if (name === 'audit') loadAudits();
    if (name === 'trust') loadAITrust();
    updatePreviews();
  }
  if (!focusApplying) applyFocusMode();
}

function toggleWork(name) {
  const card = document.querySelector(`[data-work-card="${name}"]`);
  setWorkOpen(name, !(card && card.classList.contains('open')));
}

function setupWorkCards() {
  document.querySelectorAll('[data-work-toggle]').forEach(btn => {
    btn.onclick = () => toggleWork(btn.dataset.workToggle);
  });
  document.querySelectorAll('.work-preview').forEach(box => {
    box.setAttribute('tabindex', '0');
    box.setAttribute('role', 'button');
    const key = box.id.replace('preview-', '');
    box.onclick = () => toggleWork(key);
    box.onkeydown = e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleWork(key); }
    };
  });
  document.querySelectorAll('[data-work-link]').forEach(a => a.onclick = e => {
    e.preventDefault();
    const name = a.dataset.workLink;
    setWorkOpen(name, true);
    const card = document.querySelector(`[data-work-card="${name}"]`);
    if (card) card.scrollIntoView({ behavior: scrollAnim(), block: 'start' });
  });
  const mainStages = ['idea', 'plan', 'code', 'summary'];
  const expand = $('btn-expand-all');
  const collapse = $('btn-collapse-all');
  if (expand) {
    expand.textContent = '展开主流程';
    expand.title = '仅展开创新点 / 方案 / 代码 / 结论四张卡片';
    expand.onclick = () => mainStages.forEach(name => setWorkOpen(name, true));
  }
  if (collapse) collapse.onclick = () => document.querySelectorAll('[data-work-card]').forEach(c => setWorkOpen(c.dataset.workCard, false));
  function updateStageNav() {
    let active = mainStages[0];
    mainStages.forEach(name => {
      const card = document.querySelector(`[data-work-card="${name}"]`);
      if (card && card.getBoundingClientRect().top <= 160) active = name;
    });
    document.querySelectorAll('.stage-link').forEach(a => a.classList.toggle('on', a.dataset.workLink === active));
    const timeline = document.getElementById('mon-timeline');
    if (!timeline) return;
    const order = ['idea', 'plan', 'code', 'run', 'summary'];
    let idx = Math.max(0, order.indexOf(active));
    const status = (EXP && EXP.status) || '';
    if (status && status !== 'draft') idx = Math.max(idx, 3);
    if (['done', 'finished'].includes(status)) idx = 4;
    timeline.querySelectorAll('[data-stage]').forEach((node, i) => {
      node.classList.toggle('done', i < idx);
      node.classList.toggle('on', i === idx);
    });
  }
  window.addEventListener('scroll', updateStageNav, { passive: true });
  // U10：先应用上次的展开状态，再算 stage-nav
  const savedCards = readCardState();
  Object.keys(savedCards).forEach(name => {
    if (document.querySelector(`[data-work-card="${name}"]`)) {
      setWorkOpen(name, !!savedCards[name]);
    }
  });
  updateStageNav();
  // I8：恢复精简 / 完整视图偏好（默认完整）
  try { focusMode = localStorage.getItem(FOCUS_KEY) === '1'; } catch (e) { focusMode = false; }
  const focusBtn = $('btn-focus-mode');
  if (focusBtn) focusBtn.onclick = () => {
    focusMode = !focusMode;
    try { localStorage.setItem(FOCUS_KEY, focusMode ? '1' : '0'); } catch (e) { /* 忽略 */ }
    applyFocusMode();
    if (focusMode) {
      const c = document.querySelector(`#work-grid [data-work-card="${currentFocusStage()}"]`);
      if (c) c.scrollIntoView({ behavior: scrollAnim(), block: 'start' });
    }
  };
  applyFocusMode();
  document.addEventListener('rekit:restore-cards', e => {
    (e.detail && e.detail.open || []).forEach(name => {
      if (document.querySelector(`[data-work-card="${name}"]`)) setWorkOpen(name, true);
    });
  });
}

/* ---------------- 次要信息面板：按钮 → 弹窗 ---------------- */
// 证据 / 判据 / 审计 / 成本属于「偶尔查一下」，不占主页面，点按钮才弹出来
const PANEL_TITLES = {
  hypotheses: '假设台账',
  trust: 'AI 可信与证据',
  criteria: '预注册判据',
  audit: '过程审计',
  usage: '成本与复现',
  // G4：迭代计划也走同一个弹窗；漏登记会让「10 迭代计划」按钮点了没反应
  iteration: '迭代计划'
};
let panelTrigger = null;

function openPanel(name, trigger) {
  const modal = $('panel-modal');
  if (!modal || !PANEL_TITLES[name]) return;
  const target = document.querySelector(`#panel-modal [data-work-card="${name}"]`);
  if (!target) return;
  panelTrigger = trigger || null;   // 关掉后焦点回到真正点击的那个按钮
  document.querySelectorAll('#panel-modal [data-work-card]').forEach(c => { c.hidden = c !== target; });
  target.hidden = false;
  $('panel-title').textContent = PANEL_TITLES[name];
  setWorkOpen(name, true);          // 弹窗里直接展开全文，不用再点一次「查看」
  modal.style.display = 'flex';
  modal.dataset.panel = name;
  const more = document.querySelector('.stage-more');
  if (more) more.open = false;      // 关掉 stage-nav 的下拉
  const first = modal.querySelector('#panel-body button:not([disabled])');
  if (first) first.focus();
}

function closePanel() {
  const modal = $('panel-modal');
  if (!modal || modal.style.display === 'none') return;
  modal.style.display = 'none';
  modal.dataset.panel = '';
  // 判据编辑器是就地展开的，关弹窗时收起，下次打开回到只读视图
  const editor = $('criteria-editor');
  if (editor) editor.style.display = 'none';
  if (panelTrigger) { panelTrigger.focus(); panelTrigger = null; }
}

function setupPanels() {
  document.querySelectorAll('[data-panel]').forEach(btn => {
    btn.onclick = () => openPanel(btn.dataset.panel, btn);
  });
  const modal = $('panel-modal');
  if (!modal) return;
  const close = $('panel-close');
  if (close) close.onclick = closePanel;
  modal.onclick = e => { if (e.target === modal) closePanel(); };
  document.addEventListener('keydown', e => {
    if (modal.style.display === 'none') return;
    if (e.key === 'Escape') { closePanel(); return; }
    trapDrawerFocus(modal, e);
  });
}

/* ---------------- 次级功能收进下拉：运行选项 / 卡片小菜单 ---------------- */
// 排队、优先级、最早开始时间不再常驻表头；排队打开时在摘要里回显，避免「悄悄排队」
function setupRunOptions() {
  const box = $('run-options');
  const toggle = $('run-queue-toggle');
  const summary = $('run-options-summary');
  if (!box || !toggle || !summary) return;
  const sync = () => {
    summary.textContent = toggle.checked ? '运行选项 · 排队' : '运行选项';
    box.classList.toggle('on', !!toggle.checked);
  };
  toggle.addEventListener('change', sync);
  sync();
}

// 点空白处 / Esc 收起所有下拉菜单，避免表头和卡片里的菜单同时开着
document.addEventListener('click', e => {
  document.querySelectorAll('details.action-more[open], details.card-menu[open], details.stage-more[open]')
    .forEach(d => { if (!d.contains(e.target)) d.open = false; });
});
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  document.querySelectorAll('details.action-more[open], details.card-menu[open], details.stage-more[open]')
    .forEach(d => { d.open = false; });
});

/* ---------------- 渲染：方案 ---------------- */
function renderPlan() {
  const box = $('plan-body');
  const p = EXP.plan;
  if (!p) {
    box.innerHTML = `<div class="empty">还没有实验方案。点右上角「生成方案」，系统会把你的创新点拆成可验证的假设、指标和实现步骤。</div>`;
    $('num-plan').className = 'sec-num';
    $('btn-code').disabled = true;
    // 没有方案时「生成」与「重新生成」是同一件事，只留一个入口（只读用户两个都不出现）
    if (PERM.can_write) {
      $('btn-plan').style.display = '';
      $('btn-replan').style.display = 'none';
    }
    return;
  }
  $('num-plan').className = 'sec-num done';
  $('num-plan').textContent = '✓';
  $('btn-code').disabled = false;
  if (PERM.can_write) {
    $('btn-plan').style.display = 'none';
    $('btn-replan').style.display = '';
  }

  const metrics = (p.metrics || []).map(m =>
    `<span class="chip acc" title="${esc(m.desc)}">${esc(m.name)}${m.higher_better ? ' ↑' : ' ↓'}</span>`).join('');
  const datasets = (p.datasets || []).map(d =>
    `<span class="chip" title="${esc(d.note)}">${esc(d.name)}</span>`).join('');
  const list = (arr) => {
    const items = Array.isArray(arr) ? arr : (arr ? [arr] : []);
    return items.length
      ? `<ul class="tight">${items.map(x =>
          `<li>${esc(typeof x === 'object' && x !== null ? (x.name || x.title || JSON.stringify(x)) : x)}</li>`
        ).join('')}</ul>` : '<span class="faint">—</span>';
  };

  const impl = p.implementation || {};
  const vars = p.variables || {};

  // 代码生成失败时，方案卡顶部直接给「按报错补全方案」的入口。
  // 截断类报错（模型把预算花在思考上）要的是精简方案，不是补细节，文案得分开。
  const truncated = isTruncationError(S.lastCodeError);
  const alertBox = S.lastCodeError ? `
    <div class="plan-alert" role="alert">
      <div class="plan-alert-head">
        <b>上次生成代码失败</b>
        <span class="tiny">${truncated
          ? '模型把输出预算花在思考上了，方案需要更精简'
          : '多半是方案里的指标 / 基线 / 实现细节不够具体'}</span>
      </div>
      <div class="plan-alert-msg">${esc(S.lastCodeError)}</div>
      <div class="plan-alert-ops">
        <button class="btn sm" id="btn-fix-plan">${truncated ? '精简方案后重试' : '按这个报错补全方案'}</button>
        <button class="btn ghost sm" id="btn-fix-plan-dismiss">先不管</button>
      </div>
    </div>` : '';

  box.innerHTML = alertBox + `
    <div class="plan-block">
      <div class="plan-label">核心命题</div>
      <div class="claim">${esc(p.core_claim || p.title)}</div>
      ${p.novelty ? `<div class="tiny muted" style="margin-top:8px">新意：${esc(p.novelty)}</div>` : ''}
    </div>
    <div class="plan-block">
      <div class="plan-label">可检验假设</div>
      ${list(p.hypothesis)}
    </div>
    <div class="plan-block">
      <div class="plan-label">数据集 / 指标</div>
      <div class="chips" style="margin-bottom:10px">${datasets || '<span class="faint">未指定</span>'}</div>
      <div class="chips">${metrics}</div>
    </div>
    <div class="plan-block">
      <div class="plan-label">对照与消融</div>
      <dl class="kv">
        <dt>基线</dt><dd>${(Array.isArray(p.baselines) ? p.baselines : (p.baselines ? [p.baselines] : [])).map(esc).join('、') || '—'}</dd>
        <dt>消融</dt><dd>${(Array.isArray(p.ablations) ? p.ablations : (p.ablations ? [p.ablations] : [])).map(esc).join('、') || '—'}</dd>
        <dt>自变量</dt><dd>${esc(vars.independent || '—')}</dd>
        <dt>因变量</dt><dd>${esc(vars.dependent || '—')}</dd>
        <dt>控制变量</dt><dd>${esc(vars.controlled || '—')}</dd>
      </dl>
    </div>
    <div class="plan-block">
      <div class="plan-label">实现步骤 · ${esc(impl.framework || '')}</div>
      ${list(impl.steps)}
      ${impl.estimated_runtime ? `<div class="tiny faint" style="margin-top:8px">预计耗时：${esc(impl.estimated_runtime)}</div>` : ''}
    </div>
    <div class="plan-block">
      <div class="plan-label">成功判据 / 失败判据</div>
      <dl class="kv">
        <dt>成功</dt><dd>${esc(p.success_criteria || '—')}</dd>
        <dt>失败</dt><dd>${esc(p.failure_criteria || '—')}</dd>
      </dl>
      ${(p.risks && p.risks.length) ? `<div style="margin-top:10px"><div class="plan-label">风险</div>${list(p.risks)}</div>` : ''}
    </div>
    <div class="plan-block">
      <div class="plan-label">不满意？直接说</div>
      <div style="display:flex;gap:8px">
        <input type="text" id="plan-feedback" aria-label="对方案的意见" placeholder="例：数据集体量再小一点 / 加一个随机初始化的消融 / 指标换成 AUROC">
        <button class="btn sm" id="btn-replan-2" style="flex-shrink:0">按意见重做</button>
      </div>
    </div>`;

  const rp2 = box.querySelector('#btn-replan-2');
  if (rp2) {
    rp2.onclick = () => {
      const v = box.querySelector('#plan-feedback').value.trim();
      if (!v) return toast('先写一句你的意见', true);
      doPlan(v);
    };
  }

  const fixPlan = box.querySelector('#btn-fix-plan');
  if (fixPlan) fixPlan.onclick = () => doPlan(fixPlanFeedback(), S.lastCodeError);
  const dismissFix = box.querySelector('#btn-fix-plan-dismiss');
  if (dismissFix) dismissFix.onclick = () => { S.lastCodeError = ''; renderPlan(); };
}

/* 输出撞上限 / 思考吃光预算：这时候该砍规模，补细节只会让方案更长 */
function isTruncationError(msg) {
  return /输出预算|截断|长度上限|思考|reasoning/i.test(String(msg || ''));
}

/* 「按报错补全方案」附带给模型的要求：报错是截断就砍规模，否则补细节 */
function fixPlanFeedback() {
  if (isTruncationError(S.lastCodeError)) {
    return '上一次生成代码时模型输出被截断了（不是方案不够详细，而是方案太大写不完）。'
      + '请在保持研究命题与主结论不变的前提下精简方案：'
      + '① 消融与基线合并成一条配置循环能跑完的 2-3 个变体，其余降级为「可选/说明」；'
      + '② 去掉图表、报告、多文件拆分这类非必要产出，只保留单脚本能算的核心指标；'
      + '③ 指标控制在 5 个以内，每个都写清楚一行代码怎么算出来。';
  }
  return '上一次生成代码失败了。请按那次报错补全方案，重点补三件事：'
    + '① 至少 2 个能程序化计算、并逐行上报的指标（给英文名和计算方式）；'
    + '② baseline 与消融具体怎么做（不是只写名字）；'
    + '③ 能直接写成代码的实现步骤（用什么框架、数据怎么加载、训练/评估多少轮、每步产出什么数字）。';
}

/* ---------------- 渲染：代码 ---------------- */
function renderCode() {
  cancelAutoSave();
  const box = $('code-body');
  if (!EXP.code || !S.files.length) {
    box.innerHTML = `<div class="empty">还没有代码。生成方案后点「生成代码」，系统会写出可无人值守运行、并按协议上报指标的实验脚本。</div>`;
    $('num-code').className = 'sec-num';
    $('btn-save-code').style.display = 'none';
    // 没有代码时「生成」与「重新生成」是同一件事，只留一个入口（只读用户两个都不出现）
    if (PERM.can_write) {
      $('btn-code').style.display = '';
      $('btn-recode').style.display = 'none';
    }
    return;
  }
  $('num-code').className = 'sec-num done';
  $('num-code').textContent = '✓';
  if (PERM.can_write) {
    $('btn-code').style.display = 'none';
    $('btn-recode').style.display = '';
  }

  const names = S.files.map(f => f.path);
  if (!S.curFile || !names.includes(S.curFile)) {
    S.curFile = names.includes('main.py') ? 'main.py' : names[0];
  }

  const tabs = S.files.map(f =>
    `<div class="code-tab ${f.path === S.curFile ? 'on' : ''}" data-p="${esc(f.path)}">${esc(f.path)}</div>`
  ).join('');

  box.innerHTML = `
    <div class="code-tabs">${tabs}</div>
    <textarea class="code-area" id="code-editor" aria-label="生成的实验代码" spellcheck="false"></textarea>
    <div style="padding:10px 18px;border-top:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:12px">
      <span class="tiny faint" id="code-note">${esc((EXP.code.notes || '').slice(0, 160))}</span>
      <span style="display:flex;gap:10px;align-items:center;flex-shrink:0">
        <span class="tiny" id="code-save-state" role="status" aria-live="polite"></span>
        <span class="tiny faint mono" id="code-size"></span>
      </span>
    </div>
    <div style="padding:11px 18px;border-top:1px solid var(--border);display:flex;gap:8px;align-items:center;background:var(--surface-2)">
      <input type="text" id="code-feedback" aria-label="对代码的修改意见" placeholder="让代码改点什么？例：别用 torch，太慢 / 加一个日志打印 / 换成真实数据集"
             style="flex:1;background:var(--surface)">
      <button class="btn sm" id="btn-recode-2" style="flex-shrink:0">按意见重写</button>
    </div>`;

  const ta = $('code-editor');
  if (!PERM.can_write) {
    ta.readOnly = true;
    const recodeBtn = $('btn-recode-2');
    if (recodeBtn && recodeBtn.parentElement) recodeBtn.parentElement.style.display = 'none';
  }
  ta.addEventListener('input', () => {
    S.dirty = true;
    if (PERM.can_write) $('btn-save-code').style.display = '';
    updateSize();
    scheduleAutoSave();
  });
  ta.addEventListener('keydown', e => {
    if (e.key === 'Tab') {
      e.preventDefault();
      const s = ta.selectionStart, en = ta.selectionEnd;
      ta.value = ta.value.slice(0, s) + '    ' + ta.value.slice(en);
      ta.selectionStart = ta.selectionEnd = s + 4;
      S.dirty = true;
      scheduleAutoSave();
    }
  });

  box.querySelectorAll('.code-tab').forEach(t => {
    t.onclick = async () => {
      if (S.dirty) {
        try { await saveCode(true); }
        catch (e) { return; }   // 保存失败留在当前文件，避免丢改动
      }
      S.curFile = t.dataset.p;
      renderCode();
    };
  });

  const fbBtn = box.querySelector('#btn-recode-2');
  if (fbBtn) fbBtn.onclick = () => doCode(box.querySelector('#code-feedback').value);

  loadFile(S.curFile);
}

async function loadFile(p) {
  try {
    const r = await api(`/api/experiments/${EXP_ID}/file?path=${encodeURIComponent(p)}`);
    const ta = $('code-editor');
    if (!ta) return;
    ta.value = r.content || '';
    S.dirty = false;
    $('btn-save-code').style.display = 'none';
    codeSaveState('已保存');
    updateSize();
  } catch (e) { toast(e.message, true); }
}

function updateSize() {
  const ta = $('code-editor'), el = $('code-size');
  if (ta && el) {
    const lines = ta.value.split('\n').length;
    el.textContent = `${lines} 行 · ${(new Blob([ta.value]).size / 1024).toFixed(1)} KB`;
  }
}

async function saveCode(silent) {
  cancelAutoSave();
  const ta = $('code-editor');
  if (!ta || !S.dirty) return true;
  // 串行化：已有保存在途时先等它结束，再用最新内容补一次，避免并发写乱序
  if (saveCodePromise) {
    try { await saveCodePromise; } catch (e) { /* 前一次失败也继续尝试本次 */ }
    if (!S.dirty) return true;
  }
  const path = S.curFile;
  const content = ta.value;
  const btn = $('btn-save-code');
  if (btn) btn.disabled = true;
  codeSaveState('保存中…');
  saveCodePromise = api(`/api/experiments/${EXP_ID}/file`, {
    method: 'POST', body: { path, content }
  });
  try {
    await saveCodePromise;
    const cur = $('code-editor');
    if (S.curFile === path && cur && cur.value === content) {
      S.dirty = false;
      if (btn) btn.style.display = 'none';
      const d = new Date();
      const hh = String(d.getHours()).padStart(2, '0');
      const mm = String(d.getMinutes()).padStart(2, '0');
      codeSaveState('已保存 ' + hh + ':' + mm);
      if (!silent) toast('已保存');
    } else {
      codeSaveState('未保存');
    }
    return true;
  } catch (e) {
    // 失败不吞：保持 dirty，状态回到未保存并告知原因
    const cur = $('code-editor');
    if (cur && S.curFile === path && cur.value === content) S.dirty = true;
    codeSaveState('未保存');
    toast('保存失败：' + (e && e.message ? e.message : e), true);
    throw e;
  } finally {
    saveCodePromise = null;
    if (btn) btn.disabled = false;
  }
}

/* ---------------- 渲染：结论 ---------------- */
function renderSummary() {
  const box = $('summary-body');
  const s = EXP.summary;
  if (!s) {
    box.innerHTML = `<div class="empty">实验跑完会自动在这里生成结论：假设是否成立、关键数据、异常、局限性、下一步和一段可直接进论文的结果段落。</div>`;
    $('num-sum').className = 'sec-num';
    $('btn-summarize').style.display = 'none';
    $('btn-export').style.display = 'none';
    $('btn-export-cloud').style.display = 'none';
    $('cloud-doc-provider').style.display = 'none';
    $('btn-save-conclusion').style.display = 'none';
    return;
  }
  if (s.error) {
    box.innerHTML = `<div class="empty" style="color:var(--err)">总结失败：${esc(s.error)}</div>`;
    $('btn-save-conclusion').style.display = 'none';
    $('btn-export-cloud').style.display = 'none';
    $('cloud-doc-provider').style.display = 'none';
    return;
  }
  $('num-sum').className = 'sec-num done';
  $('num-sum').textContent = '✓';
  if (PERM.can_write) {
    $('btn-summarize').style.display = '';
    const selfReview = $('btn-self-review');
    if (selfReview) selfReview.style.display = '';
  }
  $('btn-export').style.display = '';
  $('btn-export-cloud').style.display = '';
  $('cloud-doc-provider').style.display = '';
  $('btn-save-conclusion').style.display = (PERM.can_write && EXP.project && EXP.project.id) ? '' : 'none';
  renderReview();
  $('btn-export-docx').style.display = '';
  $('btn-export-pdf').style.display = '';
  $('btn-export-pdf').href = `/report/${EXP_ID}`;

  const v = s.verdict || '';
  let cls = 'part', icon = '≈';
  if (/^支持假设/.test(v)) { cls = 'ok'; icon = '✓'; }
  else if (/^不支持/.test(v)) { cls = 'bad'; icon = '✕'; }
  else if (/证据不足/.test(v)) { cls = 'part'; icon = '?'; }

  // 结论 JSON 可能来自 AI 生成，字段未必是数组，统一兜底避免整页渲染中断
  const asArr = v => Array.isArray(v) ? v : (v == null || v === '' ? [] : [v]);

  const hr = asArr(s.hypothesis_results).map(h => {
    const tag = h.verdict === 'supported' ? '<span class="badge ok">支持</span>'
      : h.verdict === 'refuted' ? '<span class="badge err">不支持</span>'
        : '<span class="badge idle">不确定</span>';
    return `<div style="padding:11px 0;border-bottom:1px solid var(--border)">
      <div style="display:flex;gap:10px;align-items:flex-start">
        <div style="flex:1;font-size:13.5px">${esc(h.hypothesis)}</div>${tag}
      </div>
      <div class="tiny muted" style="margin-top:5px">${esc(h.evidence || '')}</div>
    </div>`;
  }).join('');

  const stats = asArr(s.metrics_stats);
  // A2：多 run 汇总若不可比，均值置灰并说明原因（不给读者「合并过了」的错觉）
  const multiComp = ((window.__EXP__ || {}).stats || {}).comparability || {};
  const multiBlocked = multiComp.level === 'blocker';
  const rows = stats.map(m => {
    const dir = (m.change_pct ?? 0) > 0;
    const cls2 = (dir === !!m.higher_better) ? 'up' : 'down';
    const multi = ((window.__EXP__ || {}).stats || {}).metrics?.[m.name] || {};
    const str = multi.n ? `${multi.mean} ± ${multi.std} (n=${multi.n})` : '<span class="faint">—</span>';
    return `<tr>
      <td>${esc(m.name)}</td>
      <td>${m.points}</td>
      <td>${m.first}</td>
      <td class="${cls2}">${m.last}</td>
      <td><b>${m.best}</b></td>
      <td class="tiny"${multiBlocked ? ' style="opacity:.55" title="run 之间不可比"' : ''}>${str}</td>
    </tr>`;
  }).join('');

  const list = (arr) => {
    const items = asArr(arr);
    return items.length
      ? `<ul class="tight">${items.map(x => `<li>${esc(x)}</li>`).join('')}</ul>`
      : '<span class="faint tiny">无</span>';
  };

  box.innerHTML = `
    <div class="verdict ${cls}">
      <div class="verdict-mark">${icon}</div>
      <div>
        <h3>${esc(v || '结论')}</h3>
        <p>${esc(s.one_liner || '')}</p>
      </div>
    </div>
    ${hr ? `<div class="plan-block"><div class="plan-label">假设检验</div>${hr}</div>` : ''}
    <div class="plan-block">
      <div class="plan-label">关键发现</div>${list(s.key_findings)}
    </div>
    ${s.comparison ? `<div class="plan-block"><div class="plan-label">对比结论</div><div style="font-size:13.5px">${esc(s.comparison)}</div></div>` : ''}
    ${rows ? `<div class="plan-block" style="padding:0">
      <div class="plan-label" style="padding:16px 20px 6px">指标汇总</div>
      <table class="mt">
        <thead><tr><th>指标</th><th>点数</th><th>起始</th><th>结束</th><th>最优</th><th>多 run 均值±std</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      ${multiBlocked ? `<div style="padding:0 20px 14px">${compNotice(multiComp)}</div>` : ''}</div>` : ''}
    <div class="plan-block">
      <div class="plan-label">异常</div>${list(s.anomalies)}
      <div class="plan-label" style="margin-top:14px">局限性</div>${list(s.limitations)}
      <div class="plan-label" style="margin-top:14px">下一步</div>${list(s.next_steps)}
    </div>
    ${s.paper_paragraph ? `<div class="plan-block">
      <div class="plan-label">可直接用于论文的结果段落</div>
      <div class="paper-para">${esc(s.paper_paragraph)}</div>
    </div>` : ''}
    ${renderVerification(s)}`;
}

/* ---------------- 渲染：结果核验 ---------------- */
function renderVerification(s) {
  const v = s.verification;
  if (!v) return '';
  const unverified = v.unverified_numbers || [];
  const sources = v.evidence_sources || [];
  const cc = v.criteria || {};
  const checks = cc.checks || [];
  const obs = v.observed_claims || [];

  const srcRows = sources.slice(0, 12).map(src => {
    const lines = (src.lines || []).slice(0, 2)
      .map(l => `<div class="tiny faint mono">L${l.line} ${esc(l.text)}</div>`).join('');
    return `<div style="padding:7px 0;border-bottom:1px dotted var(--rule)">
      <div class="tiny"><b>${esc(src.metric || '—')}</b> = ${esc(src.value ?? '—')}
        <span class="faint">@step ${esc(src.step ?? '—')}</span></div>${lines}</div>`;
  }).join('');

  const checkRows = checks.map(c => {
    const cls = c.status === '通过' ? 'ok' : c.status === '未通过' ? 'err' : 'idle';
    const desc = c.criterion || `${c.metric || ''} ${c.op || ''} ${c.threshold ?? ''}`;
    return `<tr><td>${esc(c.kind || '')}</td><td>${esc(desc)}</td>
      <td class="mono">${esc(c.observed ?? '—')}</td>
      <td><span class="badge ${cls}">${esc(c.status)}</span></td></tr>`;
  }).join('');

  const warn = unverified.length
    ? `<div class="verify-warn"><b>${unverified.length} 个数字未在指标中找到来源，需人工确认：</b>
        ${unverified.slice(0, 12).map(x => `<span class="chip">${esc(x.token)}</span>`).join(' ')}</div>`
    : `<div class="verify-ok">✓ 结论中的数字均已回查指标，未发现无来源数值</div>`;

  return `<div class="verify-panel">
    <div class="plan-label">结果核验 · 实测 vs 推断</div>
    ${s.needs_review ? '<span class="flag warn">待人工确认</span>' : '<span class="flag ok">已核验</span>'}
    ${warn}
    <div class="verify-cols">
      <div>
        <div class="tiny" style="font-weight:600;margin:10px 0 4px">实测数据（来自 metrics 表）</div>
        <div class="tiny faint">${obs.length ? obs.map(o =>
          `${esc(o.metric)} = ${esc(o.value ?? '—')} @step ${esc(o.step ?? '—')}`).join('　·　') : '无指标数据'}</div>
        <div class="tiny" style="font-weight:600;margin:10px 0 4px">证据来源</div>
        ${srcRows || '<div class="tiny faint">无日志证据</div>'}
      </div>
      <div>
        <div class="tiny" style="font-weight:600;margin:10px 0 4px">判据判定</div>
        <div class="tiny faint" style="margin-bottom:6px">${esc(cc.summary || '未锁定判据')}</div>
        ${checkRows ? `<table class="mt"><thead><tr><th>类型</th><th>判据</th><th>实测</th><th>判定</th></tr></thead>
          <tbody>${checkRows}</tbody></table>` : '<div class="tiny faint">未设置结构化判据</div>'}
      </div>
    </div>
    <div class="tiny faint" style="margin-top:10px">${esc(v.interpretive_notice || '')}</div>
  </div>`;
}

/* ---------------- 协作模式 / checkpoint ---------------- */
const CHECKPOINT_LABEL = { plan: '方案', code: '代码', run: '运行' };

function renderMode() {
  const btn = $('btn-mode');
  if (!btn) return;
  const mode = EXP.mode || 'autonomous';
  btn.textContent = mode === 'copilot' ? '副驾驶模式' : '自主模式';
  btn.className = 'btn sm' + (mode === 'copilot' ? ' accent' : '');
  btn.title = mode === 'copilot'
    ? '副驾驶模式：方案 / 代码 / 运行各阶段会等待你的确认与批注'
    : '自主模式：一键跑到底，阶段间不暂停';

  const banner = $('checkpoint-banner');
  const cp = EXP.checkpoint || '';
  if (mode !== 'copilot' || !cp || cp === 'done') {
    banner.style.display = 'none';
    return;
  }
  const stage = CHECKPOINT_LABEL[cp] || cp;
  banner.className = 'checkpoint-banner';
  banner.style.display = '';
  banner.innerHTML = `<div class="cp-mark">⏸</div>
    <div class="cp-main">
      <b>待确认 · ${esc(stage)}阶段</b>
      <div class="tiny faint">副驾驶模式已在此暂停。可以写一句批注回灌给下一阶段，或直接确认继续。</div>
      <input type="text" id="cp-feedback" class="cp-input" placeholder="例：重点看消融 / 指标换成 AUROC / 数据集体量再小一点">
    </div>
    <div class="cp-actions">
      <button class="btn sm" id="cp-cancel">切回自主</button>
      <button class="btn sm accent" id="cp-confirm">确认并继续 →</button>
    </div>`;
  $('cp-confirm').onclick = () => confirmCheckpoint(cp);
  $('cp-cancel').onclick = async () => {
    try { await api(`/api/experiments/${EXP_ID}/mode`, { method: 'POST', body: { mode: 'autonomous' } }); await reload(); }
    catch (e) { toast(e.message, true); }
  };
  $('cp-feedback').onkeydown = e => { if (e.key === 'Enter') $('cp-confirm').click(); };
}

async function confirmCheckpoint(cp) {
  const feedback = ($('cp-feedback') && $('cp-feedback').value.trim()) || '';
  if (cp === 'plan') return doPlan(feedback);
  if (cp === 'code') return doCode(feedback);
  if (cp === 'run') return doRun();
}

/* ---------------- 预注册判据 ---------------- */
/* ---------------- N1：假设台账 ---------------- */
const HYP_CLS = { pending: 'idle', supported: 'ok', rejected: 'err', inconclusive: 'warn' };
const HYP_SUGGEST = { supported: '建议：支持', rejected: '建议：不支持', inconclusive: '证据不足' };

function renderHypotheses() {
  const body = $('hypotheses-body');
  if (!body) return;
  const panel = EXP.hypotheses || {};
  const items = panel.items || [];
  const counts = panel.counts || {};
  const sum = $('hyp-summary');
  if (sum) {
    sum.textContent = items.length
      ? `${items.length} 条 · 支持 ${counts.supported || 0} · 待判定 ${counts.pending || 0}`
      : '';
  }
  if (!items.length) {
    body.innerHTML = '<div class="plan-block tiny faint">还没有假设。新建实验时模板里的假设会自动进来；也可以点「新增假设」手写一条。</div>';
    return;
  }
  const label = status => (panel.status_text && panel.status_text[status]) || status;
  const locked = !!EXP.criteria_locked;
  body.innerHTML = '<div class="plan-block" style="padding:0">' + items.map(it => {
    const cond = it.compare_to === 'baseline' ? '对比对照 run'
      : `阈值 ${it.threshold == null ? '—' : it.threshold}`;
    const dir = it.direction === 'lower' ? '越低越好' : '越高越好';
    const ev = it.value == null
      ? esc(it.reason || '—')
      : `${esc(it.metric)} 末值 <b class="mono">${Number(it.value).toFixed(4)}</b> · ${esc(it.reason || '')}`;
    const sug = it.suggestion && it.suggestion !== it.status
      ? `<span class="badge ${HYP_CLS[it.suggestion] || 'idle'}">${esc(HYP_SUGGEST[it.suggestion] || '')}</span>
         <button class="btn ghost sm" data-hyp-decide="${it.id}" data-to="${it.suggestion}">采纳</button>`
      : (it.suggestion ? `<span class="tiny faint">${esc(HYP_SUGGEST[it.suggestion])}</span>` : '');
    return `<div class="hyp-row">
      <div class="hyp-line">
        <b style="flex:1;min-width:180px">${esc(it.text)}</b>
        <span class="badge ${HYP_CLS[it.status] || 'idle'}">${esc(label(it.status))}</span>
        ${sug}
      </div>
      <div class="tiny faint" style="margin-top:4px">${esc(it.metric || '未设指标')} · ${dir} · ${esc(cond)} · 证据 ${it.n || 0} 次</div>
      <div class="tiny faint" style="margin-top:2px">${ev}</div>
      <div class="tiny" style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap">
        ${it.status !== 'pending' ? `<button class="btn ghost sm" data-hyp-decide="${it.id}" data-to="${it.status === 'supported' ? 'rejected' : 'supported'}">改判为${it.status === 'supported' ? '不支持' : '支持'}</button>` : ''}
        ${it.status !== 'pending' ? `<button class="btn ghost sm" data-hyp-decide="${it.id}" data-to="pending">重置为待判定</button>` : ''}
        ${locked ? '' : `<button class="btn ghost sm" data-hyp-del="${it.id}">删除</button>`}
      </div>
    </div>`;
  }).join('') + '</div>';
}

async function reloadHypotheses() {
  try {
    EXP.hypotheses = await api(`/api/experiments/${EXP_ID}/hypotheses`, { fresh: true });
  } catch (e) {
    toast('假设列表刷新失败：' + e.message, true);
  }
  renderHypotheses();
  updatePreviews();
}

function setupHypotheses() {
  const form = $('hypothesis-form');
  const add = $('btn-add-hypothesis');
  if (add && form) {
    add.onclick = () => {
      form.style.display = form.style.display === 'none' ? '' : 'none';
      if (form.style.display !== 'none') { const t = $('hyp-text'); if (t) t.focus(); }
    };
  }
  const cancel = $('btn-cancel-hypothesis');
  if (cancel) cancel.onclick = () => { if (form) form.style.display = 'none'; };
  const save = $('btn-save-hypothesis');
  if (save) {
    save.onclick = async () => {
      const tip = $('hyp-form-tip');
      const text = ($('hyp-text').value || '').trim();
      const metric = ($('hyp-metric').value || '').trim();
      const compare_to = $('hyp-compare').value;
      const threshold = ($('hyp-threshold').value || '').trim();
      if (text.length < 4) { if (tip) tip.textContent = '假设至少写 4 个字'; return; }
      if (compare_to === 'threshold' && !metric) { if (tip) tip.textContent = '对比阈值时必须填指标名'; return; }
      if (compare_to === 'threshold' && threshold === '') { if (tip) tip.textContent = '对比阈值时必须填阈值'; return; }
      try {
        await api(`/api/experiments/${EXP_ID}/hypotheses`, {
          method: 'POST',
          body: { text, metric, compare_to, threshold, direction: $('hyp-direction').value }
        });
        if (tip) tip.textContent = '';
        $('hyp-text').value = '';
        $('hyp-metric').value = '';
        $('hyp-threshold').value = '';
        if (form) form.style.display = 'none';
        toast('假设已加入台账');
        reloadHypotheses();
      } catch (e) { if (tip) tip.textContent = e.message; }
    };
  }
  const body = $('hypotheses-body');
  if (body) {
    body.onclick = async e => {
      const dec = e.target.closest('[data-hyp-decide]');
      const del = e.target.closest('[data-hyp-del]');
      try {
        if (dec) {
          await api(`/api/hypotheses/${dec.dataset.hypDecide}/decide`, {
            method: 'POST', body: { status: dec.dataset.to }
          });
          toast('判定已更新');
          reloadHypotheses();
        } else if (del) {
          if (!confirm('删除这条假设？')) return;
          await api(`/api/hypotheses/${del.dataset.hypDel}`, { method: 'DELETE' });
          toast('假设已删除');
          reloadHypotheses();
        }
      } catch (err) { toast(err.message, true); }
    };
  }
}

function renderCriteria() {
  const body = $('criteria-body');
  if (!body) return;
  const locked = !!EXP.criteria_locked;
  const badge = $('criteria-lock-badge');
  badge.innerHTML = locked ? '<span class="badge ok">已锁定</span>' : '<span class="badge idle">未锁定</span>';
  const c = EXP.criteria || {};
  const hasStructured = (c.success && c.success.length) || (c.failure && c.failure.length);
  const plan = EXP.plan || {};

  const ruleList = (items, kind) => {
    if (!items || !items.length) return '';
    return items.map(it => {
      if (typeof it !== 'object' || it === null) return `<li>${esc(it)}</li>`;
      return `<li><b>${esc(it.metric || '指标')}</b> ${esc(it.op || '>=')} ${esc(it.threshold ?? '—')}
        <span class="faint">${it.use === 'best' ? '取最优' : '取末值'}</span></li>`;
    }).join('');
  };

  const v = (EXP.summary && EXP.summary.verification) || {};
  const ccheck = v.criteria || {};
  const checkRows = (ccheck.checks || []).map(ch => {
    const cls = ch.status === '通过' ? 'ok' : ch.status === '未通过' ? 'err' : 'idle';
    const desc = ch.criterion || `${ch.metric || ''} ${ch.op || ''} ${ch.threshold ?? ''}`;
    return `<tr><td>${esc(ch.kind)}</td><td>${esc(desc)}</td>
      <td class="mono">${esc(ch.observed ?? '—')}</td><td><span class="badge ${cls}">${esc(ch.status)}</span></td></tr>`;
  }).join('');

  body.innerHTML = `
    ${hasStructured ? `
      <div class="plan-block">
        <div class="plan-label">成功判据</div>
        ${ruleList(c.success) ? `<ul class="tight">${ruleList(c.success)}</ul>` : '<span class="faint tiny">未设置</span>'}
        <div class="plan-label" style="margin-top:14px">失败判据</div>
        ${ruleList(c.failure) ? `<ul class="tight">${ruleList(c.failure)}</ul>` : '<span class="faint tiny">未设置</span>'}
      </div>` : `
      <div class="plan-block tiny faint">尚未设置结构化判据，当前沿用方案中的文字判据：
        <div style="margin-top:6px;color:var(--ink)"><span data-i18n="exp.successLabel">成功：</span>${esc(plan.success_criteria || '—')}<br><span data-i18n="exp.failureLabel">失败：</span>${esc(plan.failure_criteria || '—')}</div>
      </div>`}
    ${locked && (EXP.criteria_locked_at)
      ? `<div class="tiny faint" style="padding:8px 22px">锁定时间 ${esc(fmtTime(EXP.criteria_locked_at))}；锁定后修改需说明原因</div>` : ''}
    ${(EXP.criteria_history || []).length ? `<div class="plan-block">
      <div class="plan-label">变更记录</div>
      <ul class="tight">${EXP.criteria_history.map(h =>
        `<li>${esc(fmtTime(h.changed_at))} · ${esc(h.reason || '未说明原因')}</li>`).join('')}</ul>
    </div>` : ''}
    ${checkRows ? `<div class="plan-block" style="padding:0"><div class="plan-label" style="padding:14px 20px 6px">结果判定</div>
      <table class="mt"><thead><tr><th>类型</th><th>判据</th><th>实测</th><th>判定</th></tr></thead><tbody>${checkRows}</tbody></table></div>` : ''}
    <div id="criteria-editor" style="display:none"></div>`;
}

function openCriteriaEditor() {
  const box = $('criteria-editor');
  if (!box) return;
  box.style.display = '';
  const c = EXP.criteria || {};
  const toRow = (it) => ({
    metric: (typeof it === 'object' && it) ? (it.metric || '') : '',
    op: (typeof it === 'object' && it) ? (it.op || '>=') : '>=',
    threshold: (typeof it === 'object' && it) ? (it.threshold ?? '') : '',
    use: (typeof it === 'object' && it) ? (it.use || 'last') : 'last',
  });
  const rowsHtml = (items, kind) => (items || []).map((it, i) => {
    const r = toRow(it);
    return `<div class="crit-row" data-kind="${kind}" data-i="${i}">
      <input class="crit-metric" placeholder="指标名" value="${esc(r.metric)}">
      <select class="crit-op">
        ${['>=', '>', '<=', '<', '=='].map(o => `<option value="${o}" ${r.op === o ? 'selected' : ''}>${o}</option>`).join('')}
      </select>
      <input class="crit-threshold" placeholder="阈值" value="${esc(r.threshold)}">
      <select class="crit-use">
        <option value="last" ${r.use === 'last' ? 'selected' : ''}>末值</option>
        <option value="best" ${r.use === 'best' ? 'selected' : ''}>最优</option>
      </select>
      <button class="btn ghost sm crit-del" title="删除">×</button>
    </div>`;
  }).join('');

  box.innerHTML = `<div class="plan-block" style="background:var(--surface-2)">
    <div class="plan-label">成功判据（指标 运算符 阈值）</div>
    <div id="crit-success">${rowsHtml(c.success, 'success')}</div>
    <button class="btn ghost sm" id="crit-add-success">+ 添加成功判据</button>
    <div class="plan-label" style="margin-top:16px">失败判据</div>
    <div id="crit-failure">${rowsHtml(c.failure, 'failure')}</div>
    <button class="btn ghost sm" id="crit-add-failure">+ 添加失败判据</button>
    <div class="plan-label" style="margin-top:16px">变更原因 ${EXP.criteria_locked ? '<span style="color:var(--err)">（已锁定，必填）</span>' : '<span class="faint">（可选）</span>'}</div>
    <input type="text" id="crit-reason" placeholder="例：预注册笔误，更正阈值方向">
    <div style="display:flex;gap:8px;margin-top:14px">
      <button class="btn sm" id="crit-save">保存判据</button>
      <button class="btn sm accent" id="crit-lock">${EXP.criteria_locked ? '更新判据' : '保存并锁定'}</button>
      <button class="btn ghost sm" id="crit-cancel">取消</button>
    </div>
  </div>`;

  const addRow = (kind) => {
    const host = $(kind === 'success' ? 'crit-success' : 'crit-failure');
    const i = host.children.length;
    host.insertAdjacentHTML('beforeend', `<div class="crit-row" data-kind="${kind}" data-i="${i}">
      <input class="crit-metric" placeholder="指标名" value="">
      <select class="crit-op">${['>=', '>', '<=', '<', '=='].map(o => `<option value="${o}">${o}</option>`).join('')}</select>
      <input class="crit-threshold" placeholder="阈值" value="">
      <select class="crit-use"><option value="last">末值</option><option value="best">最优</option></select>
      <button class="btn ghost sm crit-del" title="删除">×</button></div>`);
  };
  $('crit-add-success').onclick = () => addRow('success');
  $('crit-add-failure').onclick = () => addRow('failure');
  box.querySelectorAll('.crit-del').forEach(b => b.onclick = () => b.closest('.crit-row').remove());
  $('crit-cancel').onclick = () => { box.style.display = 'none'; };
  $('crit-save').onclick = () => saveCriteria(false);
  $('crit-lock').onclick = () => saveCriteria(true);
}

async function saveCriteria(lock) {
  const collect = (kind) => Array.from(document.querySelectorAll(`#criteria-editor .crit-row[data-kind="${kind}"]`))
    .map(row => {
      const metric = row.querySelector('.crit-metric').value.trim();
      const op = row.querySelector('.crit-op').value;
      const threshold = row.querySelector('.crit-threshold').value.trim();
      const use = row.querySelector('.crit-use').value;
      const item = { metric, op, use };
      const num = Number(threshold);
      item.threshold = (threshold !== '' && !isNaN(num)) ? num : threshold;
      return item;
    }).filter(x => x.metric);
  const reason = $('crit-reason').value.trim();
  if (lock && !await confirmDanger({
    title: '锁定预注册判据', level: 'warn', confirmText: '保存并锁定',
    message: '锁定后仍可修改，但必须填写变更原因并写入审计轨迹。',
    consequences: ['判据版本与变更原因会随报告导出']
  })) return;
  try {
    await api(`/api/experiments/${EXP_ID}/criteria`, {
      method: 'POST',
      body: { criteria: { success: collect('success'), failure: collect('failure') }, reason, lock: !!lock }
    });
    toast(lock ? '判据已保存并锁定' : '判据已保存');
    await reload();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- 审计轨迹 ---------------- */
function renderAudits() {
  const body = $('audit-body');
  if (!body) return;
  if (!EXP.__audits_loaded && !Array.isArray(EXP.audits)) {
    $('audit-count').textContent = '按需加载';
    body.innerHTML = '<div class="empty">审计轨迹按需加载，展开本面板后显示。</div>';
    return;
  }
  const audits = EXP.audits || [];
  $('audit-count').textContent = `${audits.length} 条记录`;
  if (!audits.length) {
    body.innerHTML = '<div class="empty">暂无审计记录。方案的生成与修改、代码改动、判据锁定、运行与总结都会记录在这里。</div>';
    return;
  }
  const stageName = { experiment: '实验', plan: '方案', code: '代码', criteria: '判据',
                      run: '运行', summary: '总结', file: '文件', note: '批注' };
  body.innerHTML = `<div class="timeline">${audits.map(a => {
    const detail = a.detail || {};
    const chips = Object.entries(detail).slice(0, 3).map(([k, val]) => {
      const text = typeof val === 'object' ? JSON.stringify(val) : String(val);
      return `<span class="chip" title="${esc(text)}">${esc(k)}: ${esc(text.slice(0, 28))}</span>`;
    }).join('');
    return `<div class="tl-item">
      <div class="tl-dot"></div>
      <div class="tl-main">
        <div class="tl-top"><b>${esc(a.action)}</b>
          <span class="tiny faint">${esc(fmtTime(a.ts))} · ${esc(stageName[a.stage] || a.stage)}</span>
          ${a.decision ? `<span class="badge idle">${esc(a.decision)}</span>` : ''}</div>
        ${chips ? `<div class="chips" style="margin-top:5px">${chips}</div>` : ''}
      </div>
    </div>`;
  }).join('')}</div>`;
}

/* ---------------- 用量与复现配置 ---------------- */
function renderUsage() {
  const body = $('usage-body');
  if (!body) return;
  const u = EXP.usage || {};
  const run = EXP.latest_run || {};
  let env = {};
  try { env = JSON.parse(run.env_json || '{}'); } catch { }
  const budget = Number(localStorage.getItem('rekit_budget_tokens') || 0);
  const pct = budget > 0 ? Math.min(100, (u.total_tokens || 0) / budget * 100) : 0;
  const over = budget > 0 && (u.total_tokens || 0) > budget;

  body.innerHTML = `<div class="plan-block">
    <div class="plan-label">LLM 用量</div>
    <div class="stat-row plain" style="grid-template-columns:repeat(4,1fr)">
      <div class="stat"><i>调用次数</i><b>${u.calls || 0}</b></div>
      <div class="stat"><i>总 Token</i><b>${(u.total_tokens || 0).toLocaleString()}</b></div>
      <div class="stat"><i>输入 / 输出</i><b>${u.prompt_tokens || 0}/${u.completion_tokens || 0}</b></div>
      <div class="stat"><i>成本</i><b>${u.cost || 0}</b></div>
    </div>
    <div style="display:flex;gap:8px;align-items:center;margin-top:10px" class="tiny faint">
      <span>预算（token）</span>
      <input type="number" id="budget-input" aria-label="实验 token 预算" min="0" step="1000" value="${budget || ''}" placeholder="不限"
             style="width:110px">
      <button class="btn ghost sm" id="budget-save">保存</button>
      ${budget > 0 ? `<span class="${over ? 'badge err' : 'badge ok'}">${pct.toFixed(0)}%</span>` : ''}
    </div>
    ${over ? '<div class="tiny" style="color:var(--err);margin-top:6px">⚠ 已超出预算，注意控制开销</div>' : ''}
  </div>
  <div class="plan-block">
    <div class="plan-label">复现实验配置</div>
    <dl class="kv">
      <dt>随机种子</dt><dd class="mono">${esc(env.seed ?? '—')}</dd>
      <dt>Python</dt><dd class="mono">${esc(env.python || '—')}</dd>
      <dt>服务器</dt><dd class="mono">${esc(env.host || '—')}</dd>
      <dt>代码快照</dt><dd class="mono">${esc((run.git_sha || '').slice(0, 8) || '—')}</dd>
      <dt>采集时间</dt><dd class="mono">${env.captured_at ? esc(fmtTime(env.captured_at)) : '—'}</dd>
    </dl>
    ${env.pip_freeze ? `<details style="margin-top:12px"><summary class="tiny" style="cursor:pointer">精确依赖（pip freeze，${env.pip_freeze.split('\n').length} 项）</summary>
      <pre class="env-pre">${esc(env.pip_freeze)}</pre></details>` : ''}
    ${env.nvidia_smi ? `<details style="margin-top:8px"><summary class="tiny" style="cursor:pointer">硬件 / GPU（nvidia-smi）</summary>
      <pre class="env-pre">${esc(env.nvidia_smi)}</pre></details>` : ''}
  </div>`;
  $('budget-save').onclick = () => {
    const v = Number($('budget-input').value) || 0;
    localStorage.setItem('rekit_budget_tokens', String(v));
    renderUsage();
    toast(v > 0 ? '预算已保存' : '已取消预算');
  };
}

/* ---------------- F1：数据版本绑定 ---------------- */
function renderDatasetBind() {
  const box = $('dataset-bind');
  if (!box) return;
  const list = EXP.datasets || [];
  const bound = EXP.run_datasets || [];
  const boundMap = {};
  bound.forEach(d => { boundMap[String(d.id)] = d; });
  if (!list.length) {
    box.innerHTML = `<div class="plan-block">
      <div class="plan-label">数据版本</div>
      <div class="tiny faint">本项目还没有登记数据集。到项目页「数据集」登记后，运行时会自动锁定版本与内容指纹。</div>
    </div>`;
    return;
  }
  const rows = list.map(d => {
    const b = boundMap[String(d.id)];
    const curHash = String(d.content_hash || '');
    const changed = b && b.hash && curHash && b.hash !== curHash;
    const versionChanged = b && (b.version || 'v1') !== (d.version || 'v1');
    const flag = (changed || versionChanged)
      ? `<span class="badge warn" title="运行锁定 ${esc((b.version || 'v1') + ' / ' + String(b.hash || '').slice(0, 10))}，当前为 ${esc((d.version || 'v1') + ' / ' + curHash.slice(0, 10))}">数据已更新</span>`
      : b ? '<span class="badge ok">已绑定</span>' : '';
    return `<label class="ds-row">
      <input type="checkbox" value="${d.id}" ${b ? 'checked' : ''}>
      <span class="ds-name">${esc(d.name)}</span>
      <span class="tiny mono">${esc(d.version || 'v1')}</span>
      <span class="tiny faint mono" title="内容指纹">${esc(curHash.slice(0, 10) || '无指纹')}</span>
      ${flag}
    </label>`;
  }).join('');
  box.innerHTML = `<div class="plan-block">
    <div class="plan-label">数据版本 <span class="tiny faint">勾选后在运行时锁定，写进报告；与上次不同会提示</span></div>
    <div class="ds-list">${rows}</div>
    <div class="tiny faint" style="margin-top:8px">未勾选则不绑定数据版本（结果只与代码快照关联）。</div>
  </div>`;
  const md = $('meta-ds');
  if (md) {
    const n = bound.length;
    md.innerHTML = n ? `数据版本 ${n} 个 · <a href="#dataset-bind" id="meta-ds-go" style="color:var(--accent)">查看</a>` : '';
    const go = $('meta-ds-go');
    // 锚点只会滚动不会展开；点「查看」直接展开 02 实验方案卡片并定位到数据版本
    if (go) go.onclick = (e) => {
      e.preventDefault();
      setWorkOpen('plan', true);
      const box = $('dataset-bind');
      if (box) box.scrollIntoView({ block: 'center', behavior: scrollAnim() });
    };
  }
}

function selectedDatasetIds() {
  // H5：「用此检查点续跑」会带上原 run 的数据版本；其余情况仍以勾选为准
  if (S.forceDatasets && S.forceDatasets.length) {
    const ids = S.forceDatasets.slice();
    S.forceDatasets = null;
    return ids;
  }
  return Array.from(document.querySelectorAll('#dataset-bind input[type=checkbox]:checked'))
    .map(el => Number(el.value)).filter(Boolean);
}

/* ---------------- U8：论文素材包 ---------------- */

function pkBadge(it) {
  if (it.manual) return '<span class="badge idle">待确认</span>';
  return it.ok ? '<span class="badge ok">已就绪</span>' : '<span class="badge err">缺</span>';
}

async function loadPaperKitChecklist() {
  const box = $('pk-checklist');
  if (!box) return;
  try {
    const d = await api(`/api/experiments/${EXP_ID}/paper-kit/checklist`);
    const items = d.items || [];
    const rows = items.map(it => `<div class="pk-item">${pkBadge(it)}
      <b>${esc(it.label)}</b><span class="tiny faint">${esc(it.detail || '')}</span></div>`).join('');
    const ex = (d.excluded || []).length
      ? `<div class="tiny faint" style="margin-top:4px">已排除 ${d.excluded.length} 个 run：${d.excluded.slice(0, 3).map(e => `#${e.run_id}`).join('、')}${d.excluded.length > 3 ? '…' : ''}</div>`
      : '';
    box.innerHTML = rows + ex;
  } catch (e) {
    box.innerHTML = `<div class="tiny faint">清单读取失败：${esc(e.message)}</div>`;
  }
}

async function downloadPaperKit(btn) {
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '生成中…';
  try {
    const meta = document.querySelector('meta[name="csrf-token"]');
    const headers = {};
    if (meta && meta.content) headers['X-CSRF-Token'] = meta.content;
    const r = await fetch(`/api/experiments/${EXP_ID}/paper-kit`, {
      method: 'POST', credentials: 'same-origin', headers,
    });
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      throw new Error(d.error || `生成失败（${r.status}）`);
    }
    const blob = await r.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `paper-kit-${EXP_ID}.zip`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    toast('素材包已下载：tex + 主表 + 图源 + 复现脚本 + 清单；上传 Overleaf 可直接编译');
    loadPaperKitChecklist();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

function bindPaperKit() {
  const btn = $('pk-download');
  if (btn) btn.onclick = () => downloadPaperKit(btn);
  if ($('pk-checklist')) loadPaperKitChecklist();
}

/* ---------------- F2：复现包 ---------------- */
function renderRepro() {
  const box = $('repro-box');
  if (!box) return;
  const run = EXP.latest_run;
  if (!run) { box.innerHTML = ''; return; }
  const ds = EXP.run_datasets || [];
  box.innerHTML = `<div class="plan-block">
    <div class="plan-label">复现包 <span class="tiny faint">代码快照 + 环境 + 依赖 + 数据版本 + 启动命令</span></div>
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
      <a class="btn sm btn-primary-action" href="/api/runs/${run.id}/repro">下载复现包（zip）</a>
      <label class="btn sm" for="repro-file">校验复现包</label>
      <input type="file" id="repro-file" accept=".zip,application/zip" hidden>
      <span class="tiny faint">run #${run.id} · ${run.git_sha ? 'sha=' + esc(String(run.git_sha).slice(0, 8)) : '无代码快照'}</span>
    </div>
    ${ds.length ? `<div class="tiny muted" style="margin-top:8px">绑定数据版本：${ds.map(d => `${esc(d.name)} ${esc(d.version || 'v1')}（${esc(String(d.hash || '').slice(0, 8) || '无指纹')}）`).join(' · ')}</div>` : ''}
    <div id="repro-report"></div>
    <div id="concl-ref" class="tiny faint" style="margin-top:6px"></div>
  </div>`;
  bindReproInspect();
  loadRunConclusions(run.id);
}

/* ---------------- F15：复现包反向导入校验 ---------------- */
const REPRO_LEVEL = { green: '可复现', yellow: '有条件复现', red: '不宜直接比较' };

function bindReproInspect() {
  const input = $('repro-file');
  if (!input) return;
  input.onchange = async () => {
    const f = input.files && input.files[0];
    if (!f) return;
    const box = $('repro-report');
    box.innerHTML = '<div class="tiny faint" style="margin-top:8px">解析中…</div>';
    const fd = new FormData();
    fd.append('file', f);
    if (EXP.project_id) fd.append('project_id', String(EXP.project_id));
    try {
      const r = await api('/api/repro/inspect', { method: 'POST', body: fd });
      box.innerHTML = reproReportHtml(r);
      const btn = $('repro-setup');
      if (btn) btn.onclick = () => {
        const blob = new Blob([r.setup_sh || ''], { type: 'text/x-shellscript' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'setup.sh';
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 4000);
      };
    } catch (e) {
      box.innerHTML = `<div class="repro-report red"><b>校验失败</b><div class="tiny">${esc(e.message)}</div></div>`;
    } finally {
      input.value = '';
    }
  };
}

function reproReportHtml(r) {
  const lv = REPRO_LEVEL[r.level] ? r.level : 'yellow';
  const s = r.summary || {};
  const rows = (r.checks || []).map(c => `<li class="rr-${esc(c.level)}">
      <b>${esc(c.title)}</b><span>${esc(c.detail)}</span></li>`).join('');
  const ds = (s.datasets || []).map(d =>
    `<span class="kn-tag">${esc(d.name)} ${esc(d.version || '')}</span>`).join(' ');
  return `<div class="repro-report ${lv}">
    <div class="rr-head"><span class="rr-badge">${REPRO_LEVEL[lv]}</span>
      <span>${esc(r.judge || '')}</span></div>
    <ul class="rr-checks">${rows}</ul>
    ${ds ? `<div class="tiny muted" style="margin-top:6px">包内数据版本：${ds}</div>` : ''}
    <div class="rr-foot">
      <button type="button" class="btn sm" id="repro-setup">下载 setup.sh</button>
      <span class="tiny faint">${s.run_id ? 'run #' + esc(String(s.run_id)) + ' · ' : ''}${esc(s.command || '')}</span>
    </div>
  </div>`;
}

async function loadRunConclusions(rid) {
  const box = $('concl-ref');
  if (!box) return;
  try {
    const r = await api(`/api/runs/${rid}/conclusions`);
    box.textContent = r.count ? `该运行已被 ${r.count} 张结论卡引用` : '暂无结论卡引用该运行';
  } catch { box.textContent = ''; }
}

/* ---------------- F4：指标护栏 + J6：运行上限 ---------------- */
function guardRuleText(r) {
  if (r.type === 'no_improve') {
    return `连续 ${r.steps || 10} 步${r.direction === 'min' ? '最小' : '最大'}化无提升（容差 ${r.tol || 0}）`;
  }
  if (r.type === 'threshold') return `值 ${r.cmp || '>='} ${r.value}`;
  return `连续 ${r.steps || 5} 步出现 NaN/Inf`;
}

function guardLimitText(l) {
  const parts = [];
  if (Number(l.max_runtime_sec || 0) > 0) parts.push(`最长运行 ${l.max_runtime_sec} 秒`);
  if (Number(l.max_cost || 0) > 0) parts.push(`花费上限 ¥${Number(l.max_cost)}（估算）`);
  if (l.max_deadline) parts.push('到达最晚跑完时间自动停');
  return parts.join('；') || '未设置运行上限（默认关闭）';
}

async function loadGuardLimitSummary() {
  const el = $('guard-limit-summary');
  if (!el) return;
  const lr = EXP.latest_run || {};
  let txt = '保存前摘要：';
  if (!lr.id) {
    el.textContent = txt + '还没有运行记录；设置上限后对后续 / 正在运行的 run 生效。';
    return;
  }
  const start = Number(lr.started_at || 0);
  const end = Number(lr.finished_at || 0) || (Date.now() / 1000);
  txt += `当前 run #${lr.id} 已跑 ${start ? fmtDuration(Math.max(0, end - start)) : '—'}`;
  try {
    const c = await api(`/api/experiments/${EXP_ID}/cost`);
    const row = (c.runs || []).find(x => Number(x.run_id) === Number(lr.id));
    if (row) txt += `，估算花费 ${row.billable ? '¥' + Number(row.cost || 0).toFixed(2) : '未计价（主机单价为 0）'}`;
  } catch (e) { /* 花费取不到不影响护栏保存 */ }
  txt += `；运行上限：${guardLimitText((EXP.guard || {}).limits || {})}`;
  el.textContent = txt;
}

function renderGuard() {
  const box = $('guard-box');
  if (!box) return;
  const g = EXP.guard || { rules: [], auto_heal: false, limits: {} };
  EXP.guard = EXP.guard || { rules: [], auto_heal: false, limits: {} };
  EXP.guard.limits = EXP.guard.limits || { max_runtime_sec: 0, max_cost: 0, max_deadline: false };
  const limits = EXP.guard.limits;
  const rules = EXP.guard.rules || [];
  const editable = !!PERM.can_write;
  box.innerHTML = `<div class="plan-block">
    <div class="plan-label">指标护栏 <span class="tiny faint">运行中定期检查；触发即停止并可自动处置（10 分钟冷却）</span></div>
    <div class="guard-list">${rules.length ? rules.map((r, i) => `<div class="guard-row">
        <b>${esc(r.metric)}</b>
        <span class="tiny muted">${esc(guardRuleText(r))}</span>
        ${editable ? `<button class="btn ghost sm" data-guard-del="${i}">删除</button>` : ''}
      </div>`).join('') : '<div class="tiny faint">还没有护栏规则。</div>'}</div>
    ${editable ? `<div class="guard-form">
      <select id="guard-type" aria-label="护栏类型">
        <option value="no_improve">长时间无提升</option>
        <option value="threshold">指标阈值</option>
        <option value="nan">NaN / Inf</option>
      </select>
      <input id="guard-metric" placeholder="指标名" aria-label="指标名">
      <input id="guard-value" type="number" step="any" placeholder="阈值" aria-label="阈值">
      <select id="guard-cmp" aria-label="比较符">&gt;=</select>
      <select id="guard-dir" aria-label="优化方向">
        <option value="max">越大越好</option>
        <option value="min">越小越好</option>
      </select>
      <input id="guard-steps" type="number" min="1" max="200" value="10" style="width:70px" title="连续步数" aria-label="连续步数">
      <button class="btn sm" id="guard-add">添加规则</button>
    </div>
    <label class="tiny" style="display:flex;gap:6px;align-items:center;margin-top:8px">
      <input type="checkbox" id="guard-auto" ${g.auto_heal ? 'checked' : ''}> 触发后自动处置（换卡 / 重试；代码类报错 AI 修复后重跑）
    </label>
    <div class="guard-limits" style="margin-top:12px;padding-top:10px;border-top:1px dashed var(--line)">
      <div class="plan-label">运行上限 <span class="tiny faint">默认关闭；只对本应用创建的 run；触发后走现有停止路径（与指标护栏区分）</span></div>
      <div class="guard-form" style="flex-wrap:wrap">
        <label class="tiny">最长运行（秒）<input id="guard-limit-runtime" type="number" min="0" step="1" value="${Number(limits.max_runtime_sec || 0)}" style="width:100px" aria-label="最长运行秒数"></label>
        <label class="tiny">花费上限（元，估算）<input id="guard-limit-cost" type="number" min="0" step="0.01" value="${Number(limits.max_cost || 0)}" style="width:110px" aria-label="花费上限元"></label>
        <label class="tiny" style="display:flex;gap:6px;align-items:center"><input type="checkbox" id="guard-limit-deadline" ${limits.max_deadline ? 'checked' : ''}> 到达「最晚跑完时间」自动停（opt-in；不勾选仍只提醒）</label>
      </div>
      <div class="tiny faint" id="guard-limit-summary" style="margin-top:6px"></div>
      <div class="tiny faint" style="margin-top:4px">主机单卡单价为 0 时「花费上限」不生效并提示；停止失败会记事件并按最多 3 次重试，不误报「已停止」。</div>
      <button class="btn sm btn-primary-action" id="guard-save" style="margin-top:8px">保存护栏与运行上限</button>
    </div>` : `<div class="tiny faint" style="margin-top:6px">自动处置：${g.auto_heal ? '已开启' : '关闭'}</div>
    <div class="plan-block" style="margin-top:10px"><div class="plan-label">运行上限</div>
      <div class="tiny muted">${esc(guardLimitText(limits))}</div></div>`}
  </div>`;
  loadGuardLimitSummary();
  if (!editable) return;
  const cmpSel = $('guard-cmp');
  cmpSel.innerHTML = ['>=', '<=', '>', '<', '==', '!='].map(x => `<option>${x}</option>`).join('');
  box.querySelectorAll('[data-guard-del]').forEach(btn => {
    btn.onclick = () => {
      (EXP.guard.rules || []).splice(Number(btn.dataset.guardDel), 1);
      renderGuard();
    };
  });
  $('guard-add').onclick = () => {
    const type = $('guard-type').value;
    const metric = $('guard-metric').value.trim();
    if (!metric) return toast('请填写指标名', true);
    const rule = { type, metric };
    if (type === 'threshold') {
      const val = Number($('guard-value').value);
      if (!Number.isFinite(val)) return toast('请填写阈值', true);
      rule.value = val; rule.cmp = cmpSel.value; rule.steps = 1;
    } else {
      rule.steps = Math.max(2, Math.min(200, Number($('guard-steps').value) || 10));
      if (type === 'no_improve') {
        rule.direction = $('guard-dir').value;
        rule.tol = Math.abs(Number($('guard-value').value) || 0);
      }
    }
    EXP.guard.rules = (EXP.guard.rules || []).concat([rule]).slice(0, 10);
    renderGuard();
    toast('已加入规则，记得点保存');
  };
  $('guard-save').onclick = async () => {
    try {
      const runtime = Number(($('guard-limit-runtime') || {}).value || 0);
      const cost = Number(($('guard-limit-cost') || {}).value || 0);
      if (!Number.isFinite(runtime) || runtime < 0 || !Number.isFinite(cost) || cost < 0) {
        return toast('运行上限需为非负数字', true);
      }
      const limits = { max_runtime_sec: Math.floor(runtime), max_cost: cost,
                       max_deadline: !!($('guard-limit-deadline') || {}).checked };
      const r = await api(`/api/experiments/${EXP_ID}/guard`, {
        method: 'POST',
        body: { rules: EXP.guard.rules || [], auto_heal: !!$('guard-auto').checked, limits }
      });
      EXP.guard = r.guard;
      renderGuard();
      if (r.warning) toast(r.warning, true);
      else toast('护栏与运行上限已保存');
    } catch (e) { toast(e.message, true); }
  };
}

/* ---------------- J5：算力账 ---------------- */
async function renderEnergy() {
  const box = $('energy-box');
  if (!box) return;
  try {
    const d = await api(`/api/experiments/${EXP_ID}/energy`, { noCache: true });
    if (!d || !(d.runs || []).length) { box.innerHTML = ''; return; }
    const num = v => (v == null || v === '') ? '—' : String(v);
    const kwhTxt = Number(d.kwh || 0) > 0
      ? `${Number(d.kwh).toFixed(4).replace(/0+$/, '').replace(/\.$/, '')} kWh（${esc(d.primary_basis || '—')}，按采样积分）`
      : '—（无功耗采样）';
    const rows = (d.runs || []).map(r => `<tr>
      <td>#${esc(String(r.run_id))}</td>
      <td class="tiny">${esc(r.status || '—')}</td>
      <td>${num(r.gpu_hours)}</td>
      <td>${r.available ? esc(String(r.kwh)) + ' kWh' : (r.source === 'imported' ? '无采样' : '—')}</td>
      <td class="tiny">${r.estimated ? '估算' : (r.measured ? '实测' : '—')}</td>
      <td>${r.billable ? '¥' + Number(r.cost || 0).toFixed(2) : '未计价'}</td>
    </tr>`).join('');
    const carbon = d.carbon_kg != null
      ? `<div class="tiny">碳排：约 ${Number(d.carbon_kg).toFixed(4)} kgCO₂e（按 ${esc(String(d.factor))} kgCO₂e/kWh；因子来源与取值由用户负责）</div>`
      : '<div class="tiny faint">碳排：未配置电力排放因子，只显示 kWh（在设置「算力与能耗」中填写后换算）。</div>';
    box.innerHTML = `<div class="plan-label">算力账 <span class="tiny faint">只算 GPU 功耗采样，不含 CPU / 存储 / 网络 / 冷却；外部导入 run 标「无采样」</span></div>
      <div class="tiny" style="margin:4px 0">GPU ${num(d.gpu_hours)} GPU·小时 · 能耗 ${kwhTxt} · 成本 ${d.cost ? '¥' + Number(d.cost).toFixed(2) : '未计价'}</div>
      ${carbon}
      <div class="batch-table-wrap" style="margin-top:6px"><table class="batch-table"><thead><tr>
        <th>run</th><th>状态</th><th>GPU·时</th><th>能耗</th><th>口径</th><th>成本</th>
      </tr></thead><tbody>${rows}</tbody></table></div>`;
  } catch (e) { box.innerHTML = ''; }
}

/* ---------------- F5：组间统计对比 ---------------- */
function metricNames() {
  const set = new Set(Object.keys((EXP.stats || {}).metrics || {}));
  (EXP.runs || []).forEach(r => {
    try {
      (JSON.parse(r.metrics_json || '[]') || []).forEach(m => m && m.name && set.add(m.name));
    } catch { }
  });
  return Array.from(set);
}

/* A2：可比性提示块（blocker 时说明为什么不给 p 值，warn 时列出保留项） */
function compNotice(comp, blockedReason) {
  if (!comp || !comp.level || comp.level === 'ok') return '';
  const bad = comp.level === 'blocker';
  const factors = (comp.factors || []).filter(f => !f.ok && f.severity !== 'info');
  // 因素明细里 key 是 run 号时给锚点，点一下跳到对应 run（A2）
  const detail = factors.map(f => {
    const pairs = Object.entries(f.detail || {});
    const body = pairs.length
      ? pairs.map(([k, v]) => {
        const val = typeof v === 'string' ? v : JSON.stringify(v);
        return /^\d+$/.test(k) && Number(k) > 0
          ? `<a href="#run-${esc(k)}" class="mono" title="跳到 run #${esc(k)}">#${esc(k)}</a>=${esc(val)}`
          : `<span class="mono">${esc(k)}</span>=${esc(val)}`;
      }).join(' · ')
      : esc(f.why || '');
    return `<div class="comp-factor"><b>${esc(f.label)}</b>：${body}
      <span class="faint">→ ${esc(f.suggestion || '')}</span></div>`;
  }).join('');
  return `<div class="dv-warn" role="status">
    <b>${bad ? '⚠ 这些 run 不可直接合并/比较' : '⚠ 可比性有保留'}</b>
    ${blockedReason ? `<div class="tiny">${esc(blockedReason)}</div>` : ''}
    ${factors.length ? `<details class="comp-factors">
      <summary class="tiny">展开 ${factors.length} 项因素明细（点 run 号跳到对应运行）</summary>
      ${detail}
    </details>` : ''}
    ${bad ? '<div class="tiny faint">均值照常保留，但不给 p 值：不可比的数字做检验只会得到假确定性。</div>' : ''}
  </div>`;
}

function renderStatsResult(res) {
  const box = $('sc-result');
  if (!box) return;
  if (!res || !Array.isArray(res.comparisons)) { box.innerHTML = ''; loadPower(); return; }
  const rows = res.comparisons.map(c => {
    if (!c.ok) {
      return `<tr><td>${esc(c.group || '')}</td><td colspan="7" class="tiny faint">${esc(c.reason || '数据不足')}（n=${c.n_a || 0}/${c.n_b || 0}）</td></tr>`;
    }
    const adj = c.p_adjusted != null ? c.p_adjusted : c.p_u;
    const sig = c.significant_adjusted != null ? c.significant_adjusted : c.significant;
    return `<tr>
      <td>${esc(c.group || '')}</td>
      <td class="mono">${c.n_a}/${c.n_b}</td>
      <td class="mono">${c.mean_a} ± ${c.std_a}</td>
      <td class="mono">${c.mean_b} ± ${c.std_b}</td>
      <td class="mono">${c.p_u != null ? Number(c.p_u).toFixed(4) : '—'}</td>
      <td class="mono">${adj != null ? Number(adj).toFixed(4) : '—'}</td>
      <td class="mono">${c.cohen_d != null ? Number(c.cohen_d).toFixed(2) : '—'}</td>
      <td>${sig ? '<span class="badge ok">显著</span>' : '<span class="badge idle">不显著</span>'}</td>
    </tr>`;
  }).join('');
  const dv = res.data_versions || {};
  const dvWarn = (dv.conflicts || []).length
    ? `<div class="dv-warn" role="status">
         <b>⚠ 数据版本不一致，指标不能直接比</b>
         ${dv.conflicts.map(c => `<div class="tiny">${esc(c.name)}：${Object.entries(c.groups).map(([g, v]) => `${esc(g)}=${esc(v.join(', '))}`).join(' vs ')}</div>`).join('')}
         <div class="tiny faint">换数据导致的差异不是方法带来的提升。建议固定同一版本重跑，或用「知识库 → 数据集版本对比」确认改动范围。</div>
       </div>`
    : '';
  const blockedCmp = (res.comparability || {}).level === 'blocker';
  box.innerHTML = `<div class="sc-result${blockedCmp ? ' cmp-dimmed' : ''}">
    ${dvWarn}
    ${compNotice(res.comparability, res.blocked_reason)}
    <div class="tiny faint" style="margin-bottom:6px">基线「${esc(res.base || 'A')}」 · 指标 ${esc(res.metric || '')} · 校正 ${esc(res.method || 'none')}（${res.n_comparisons || 0} 次比较）</div>
    <table class="mt"><thead><tr><th>对比组</th><th>n(A/B)</th><th>基线均值</th><th>对比均值</th><th>p(U)</th><th>p(校正)</th><th>d</th><th>结论</th></tr></thead>
    <tbody>${rows}</tbody></table>
    <div class="tiny faint" style="margin-top:6px">p 值为近似计算，小样本请谨慎解读；结果已写入最新运行报告。</div>
  </div>`;
  loadPower();
}

/* F17：功效提示——当前 run 数能检出多大差异、想检出某差异还要几个 run */
async function loadPower() {
  const box = $('sc-power');
  if (!box) return;
  const metricEl = $('sc-metric');
  const metric = metricEl && metricEl.value ? metricEl.value : '';
  try {
    const d = await api(`/api/experiments/${EXP_ID}/power?metric=${encodeURIComponent(metric)}`);
    if (d.hint || d.min_detectable == null) {
      box.innerHTML = `<div class="sc-power tiny faint">${esc(d.hint || 'run 数还不够，暂不能估功效')}</div>`;
      return;
    }
    const md = Number(d.min_detectable).toFixed(3);
    const tail = d.min_runs
      ? `；若想稳定检出 <b class="mono">${Number(d.effect).toFixed(3)}</b> 的差异，每组约需 <b>${d.min_runs}</b> 个 run（A/B 合计 ${d.total_runs} 个）`
      : '';
    box.innerHTML = `<div class="sc-power">
      <div class="tiny faint" style="margin-bottom:4px">统计功效 · α=${d.alpha} · 目标功效 ${d.target_power}</div>
      <div class="tiny">当前每组 <b>${d.n}</b> 个 run，80% 功效能检出的最小均值差约 <b class="mono">${md}</b>${tail}。</div>
      <div class="tiny faint" style="margin-top:4px">样本量不够时别急着下结论：先把 run 数补到建议值，再看 p 值。</div>
    </div>`;
  } catch (e) {
    box.innerHTML = '';
  }
}

function renderStatsCompare() {
  const box = $('stats-compare');
  if (!box) return;
  const runs = (EXP.runs || []).filter(r => r.status === 'finished');
  const names = metricNames();
  if (runs.length < 4 || !names.length) {
    box.innerHTML = `<div class="plan-block">
      <div class="plan-label">组间统计对比</div>
      <div class="tiny faint">至少需要 4 条已完成运行（每组 ≥2 次）且有指标数据，才能做组间比较。</div>
    </div>`;
    return;
  }
  const opts = runs.map(r => `<option value="${r.id}">#${r.id} · ${esc(fmtTime(r.started_at))}</option>`).join('');
  box.innerHTML = `<div class="plan-block">
    <div class="plan-label">组间统计对比 <span class="tiny faint">第一组为基线，其余与之比较，多重校正后写入报告</span></div>
    <div class="sc-form">
      <label class="tiny">指标 <select id="sc-metric">${names.map(n => `<option>${esc(n)}</option>`).join('')}</select></label>
      <label class="tiny">校正 <select id="sc-method">
        <option value="holm">Holm</option><option value="bonferroni">Bonferroni</option><option value="none">不校正</option>
      </select></label>
      <button class="btn ghost sm" id="sc-split">按新旧对半分</button>
      <button class="btn sm btn-primary-action" id="sc-run">计算并写入报告</button>
    </div>
    <div class="sc-groups">
      <label class="tiny">基线组 A<select multiple id="sc-a" size="6">${opts}</select></label>
      <label class="tiny">对比组 B<select multiple id="sc-b" size="6">${opts}</select></label>
    </div>
    <div id="sc-result"></div>
    <div id="sc-power"></div>
  </div>`;
  const parse = v => { try { return JSON.parse(v || 'null'); } catch { return null; } };
  renderStatsResult(parse((EXP.latest_run || {}).stats_json));
  $('sc-split').onclick = () => {
    const sorted = runs.slice().sort((a, b) => (a.started_at || 0) - (b.started_at || 0));
    const half = Math.floor(sorted.length / 2);
    const mark = (sel, arr) => {
      const ids = new Set(arr.map(r => String(r.id)));
      Array.from(sel.options).forEach(o => { o.selected = ids.has(o.value); });
    };
    mark($('sc-a'), sorted.slice(0, half));
    mark($('sc-b'), sorted.slice(half));
  };
  $('sc-run').onclick = async () => {
    const idsOf = sel => Array.from(sel.selectedOptions).map(o => Number(o.value));
    const a = idsOf($('sc-a')), b = idsOf($('sc-b'));
    if (a.length < 2 || b.length < 2) return toast('每组至少选 2 条已完成运行', true);
    const overlap = a.filter(x => b.includes(x));
    if (overlap.length) return toast('同一条运行不能同时分到两组', true);
    try {
      const res = await api(`/api/experiments/${EXP_ID}/stats`, {
        method: 'POST',
        body: { metric: $('sc-metric').value, groups: { A: a, B: b }, method: $('sc-method').value }
      });
      if (EXP.latest_run) EXP.latest_run.stats_json = JSON.stringify(res);
      renderStatsResult(res);
      toast('统计对比已写入报告');
    } catch (e) { toast(e.message, true); }
  };
}

/* ---------------- F7：结论卡 ---------------- */
async function saveSummaryAsConclusion() {
  const pid = EXP.project && EXP.project.id;
  if (!pid) return toast('该实验还未归属项目，先加入项目再沉淀结论', true);
  const s = EXP.summary || {};
  const title = await askInput({
    title: '存为结论卡', label: '结论标题',
    value: cleanText(s.one_liner || s.verdict || EXP.title, 60), confirmText: '保存'
  });
  if (!title) return;
  const run = EXP.latest_run || {};
  const evidence = (EXP.runs || []).filter(r => r.status === 'finished').slice(0, 5)
    .map(r => ({ run_id: r.id, git_sha: r.git_sha || '' }));
  try {
    await api(`/api/projects/${pid}/conclusions`, {
      method: 'POST',
      body: {
        title,
        body: s.one_liner || s.verdict || '',
        conditions: (s.limitations || []).join('；'),
        counterexamples: (s.anomalies || []).join('；'),
        tags: EXP.tags || '',
        evidence,
        source_experiment_id: EXP_ID,
        source_run_id: run.id || 0
      }
    });
    toast('已存入项目结论知识库');
    renderRepro();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- 监控面板 ---------------- */
function setStatus(st) {
  S.status = st;
  const b = statusBadge(st);
  $('mon-status').innerHTML = b;
  $('meta-status').innerHTML = b;
  $('st-stage').textContent = ({
    uploading: '上传', setup: '配置环境', running: '运行中',
    finished: '结束', failed: '失败', lost: '失联', stopped: '已停止',
  })[st] || st || '—';
  const busy = ['uploading', 'setup', 'running', 'pending'].includes(st);
  $('btn-stop').style.display = (busy && PERM.can_run) ? '' : 'none';
  $('btn-run').disabled = busy;
  if (!busy) { $('btn-run').textContent = '运行实验'; }
}

function renderRun(run) {
  S.run = run;
  if (!run) return;
  safeEtaPoll();
  $('st-pid').textContent = run.pid || '—';
  $('st-exit').textContent = run.exit_code || (run.status === 'finished' ? '0' : '—');
  const el = $('meta-run');
  if (run.started_at) {
    const sha = run.git_sha ? ` · sha=${run.git_sha.slice(0, 8)}` : '';
    el.textContent = `run #${run.id} · 开始于 ${fmtTime(run.started_at)}${sha}`;
  }
  renderDiagnosis(run);
}

function renderDiagnosis(run) {
  const box = $('diagnosis-box');
  if (!box) return;
  const dg = (window.__EXP__ && window.__EXP__.diagnosis) || {};
  if (run.status !== 'failed' && run.status !== 'lost' || !dg.cause) {
    box.style.display = 'none'; box.innerHTML = ''; return;
  }
  box.style.display = '';
  const fixes = (dg.fixes || []).map(f => `<li>${esc(f)}</li>`).join('');
  box.innerHTML = `<div class="sec-head"><div class="sec-title">失败诊断 · ${esc(dg.signature || '')}</div>
      <span class="badge ${dg.severity === 'high' ? 'err' : 'warn'}">${esc(dg.severity || '')}</span></div>
    <div class="card-pad">
      <div style="font-size:13.5px"><b>可能原因：</b>${esc(dg.cause)}</div>
      <div class="tiny faint mono" style="margin:6px 0">第 ${dg.evidence?.line_no || '?'} 行：${esc(dg.evidence?.line || '')}</div>
      <div class="profile-label">建议动作</div><ul class="tiny" style="margin:4px 0 0 18px;padding:0">${fixes}</ul>
      ${PERM.can_write ? `<div class="profile-label" style="margin-top:12px">让 AI 按这次报错改代码</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:6px">
        <button class="btn sm" id="btn-ai-repair"${LLM_OK ? '' : ' disabled title="先到设置里配置大模型"'}>AI 修复并重跑</button>
        <button class="btn ghost sm" id="btn-ai-repair-only"${LLM_OK ? '' : ' disabled title="先到设置里配置大模型"'}>只修复代码</button>
        ${(EXP.guard || {}).auto_heal ? '' : '<button class="btn ghost sm" id="btn-enable-auto-repair">以后失败自动修复并重跑</button>'}
      </div>
      <div class="tiny faint" style="margin-top:6px">${LLM_OK ? '修复会写入审计，原代码可用血缘回溯；自动处置同一实验 10 分钟内最多一次。' : 'AI 修复需要先配置大模型：去「设置 → 模型」填 API Key 后刷新本页。'}</div>` : ''}
    </div>`;
  const repairBtn = $('btn-ai-repair');
  if (repairBtn) repairBtn.onclick = () => doRepair(true);
  const repairOnlyBtn = $('btn-ai-repair-only');
  if (repairOnlyBtn) repairOnlyBtn.onclick = () => doRepair(false);
  const autoRepairBtn = $('btn-enable-auto-repair');
  if (autoRepairBtn) autoRepairBtn.onclick = async () => {
    try {
      const r = await api(`/api/experiments/${EXP_ID}/guard`, {
        method: 'POST',
        body: { rules: (EXP.guard || {}).rules || [], auto_heal: true }
      });
      EXP.guard = r.guard;
      renderDiagnosis(S.run);
      toast('已开启：以后失败会按诊断自动处置，代码类报错由 AI 修复后重跑');
    } catch (e) { toast(e.message, true); }
  };
}

async function doRepair(rerun) {
  const run = S.run || {};
  if (!run.id) return toast('找不到失败的运行记录', true);
  const ok = await confirmDanger({
    title: rerun ? 'AI 修复并重跑' : 'AI 修复代码',
    level: 'warn', confirmText: rerun ? '修复并重跑' : '只修复',
    message: 'AI 会读取这次失败的日志与诊断，修改实验代码' + (rerun ? '，然后自动重新运行。' : '，不会自动重跑。'),
    consequences: [
      '修改会写入审计，可用代码血缘回溯到旧快照',
      '重跑会使用当前服务器与数据版本'
    ]
  });
  if (!ok) return;
  try {
    cancelAutoSave();
    await api(`/api/experiments/${EXP_ID}/repair`, {
      method: 'POST', body: { run_id: run.id, rerun: !!rerun }
    });
    toast('AI 正在按报错修复代码…');
  } catch (e) { toast(e.message, true); }
}

function renderReview() {
  const box = $('review-body');
  if (!box) return;
  const rv = (window.__EXP__ && window.__EXP__.review) || {};
  if (!rv.overall && !rv.major_issues) { box.innerHTML = ''; return; }
  const score = rv.scores || {};
  const scoreLine = Object.keys(score).length
    ? Object.entries(score).map(([k, v]) => `${esc(k)} ${v}/5`).join(' · ') : '';
  const lis = (arr) => (arr && arr.length)
    ? `<ul class="tight">${arr.map(x => `<li>${esc(x)}</li>`).join('')}</ul>` : '<span class="faint tiny">无</span>';
  box.innerHTML = `<div class="plan-block" style="margin-top:4px">
    <div class="plan-label">AI 自审 · 模拟同行评审 <span class="tiny faint">${esc(rv.overall || '')} ${esc(scoreLine)}</span></div>
    <div class="tiny faint" style="margin-bottom:8px">${esc(rv.notice || 'AI 生成，需人工判断')}</div>
    <div class="profile-label">总体意见</div><div style="font-size:13.5px">${esc(rv.verdict || '')}</div>
    <div class="profile-label" style="margin-top:10px">主要问题</div>${lis(rv.major_issues)}
    <div class="profile-label" style="margin-top:10px">次要问题</div>${lis(rv.minor_issues)}
    <div class="profile-label" style="margin-top:10px">建议补的实验</div>${lis(rv.missing_experiments)}
  </div>`;
}

let lineageLimit = 20;
let lineageOnlyFailed = false;

function renderLineage() {
  // Git 快照表单独占一个容器：血缘图 / 批量 / 产物面板都在同一个 #lineage-panel 下，
  // 不能再整块 innerHTML 覆盖，否则重绘会把它们抹掉。
  const box = $('lineage-git');
  if (!box) return;
  const all = EXP.runs || [];
  if (!all.length) {
    box.innerHTML = `<div class="lineage-empty">还没有代码快照。每次「运行实验」前都会自动提交当前工作区并锁定 commit。</div>`;
    return;
  }
  // R8：默认只渲染 20 条；#run-<id> 深链若指向更靠后的 run，先把它包含进来再定位
  const failedStates = ['failed', 'lost', 'stopped'];
  const shown = lineageOnlyFailed ? all.filter(r => failedStates.includes(r.status)) : all;
  const mHash = /^#run-(\d+)$/.exec(location.hash || '');
  let limit = lineageLimit;
  if (mHash) {
    const idx = shown.findIndex(r => String(r.id) === mHash[1]);
    if (idx >= limit) limit = idx + 1;
  }
  const runs = shown.slice(0, limit);
  box.innerHTML = `
    <div class="lineage-head">
      <b>Git 快照谱系</b>
      <span class="tiny faint">每次运行前的代码都会锁定为独立 commit</span>
      <label class="tiny faint" style="margin-left:auto;display:flex;align-items:center;gap:4px">
        <input type="checkbox" id="lineage-failed-only" style="width:auto" ${lineageOnlyFailed ? 'checked' : ''}> 只看失败
      </label>
      <span class="tiny faint">${runs.length} / ${shown.length}</span>
    </div>
    <table class="lineage-table">
      <thead><tr><th>Run</th><th>时间</th><th>状态</th><th>Commit</th><th>操作</th></tr></thead>
      <tbody>
        ${runs.map(r => `
          <tr id="run-${r.id}">
            <td class="mono">#${r.id}</td>
            <td class="tiny faint">${r.started_at ? esc(fmtTime(r.started_at)) : '—'}</td>
            <td>${statusBadge(r.status)}${r.source === 'imported' ? ' <span class="badge idle" title="外部导入，只读">外部导入</span>' : ''}${r.tag === '回归' ? ' <span class="badge run">回归</span>' : ''}</td>
            <td class="mono tiny">${r.source === 'imported' ? '<span class="faint">外部导入</span>' : (r.git_sha ? esc(r.git_sha.slice(0, 8)) : '<span class="faint">未锁定</span>')}
              ${r.remote_url ? `<br><a class="tiny" href="${esc(r.remote_url)}" target="_blank" rel="noopener" style="color:var(--accent)">已推送 ↗</a>` : ''}
            </td>
            <td>
              ${r.source === 'imported' ? '<span class="tiny faint" style="margin-right:6px">只读记录，不能启动 / 续跑</span>' : ''}
              ${r.git_sha && r.source !== 'imported' ? `<button class="btn ghost sm" data-act="diff" data-id="${r.id}">Diff</button>
                              <button class="btn ghost sm" data-act="restore" data-id="${r.id}">恢复</button>
                              <button class="btn ghost sm" data-act="fork" data-id="${r.id}">Fork</button>
                              <button class="btn ghost sm" data-act="push" data-id="${r.id}" title="推送该快照到你的 GitHub 仓库">推送 GitHub</button>` : ''}
              <button class="btn ghost sm" data-act="attr" data-id="${r.id}" title="和上一次运行比，数据 / 代码 / 超参哪里变了">归因</button>
              ${r.status === 'finished' && r.source !== 'imported' ? `<button class="btn ghost sm" data-act="replicate" data-id="${r.id}" title="同配置换不同 seed 重复 N 次并汇总">重复验证</button>` : ''}
            </td>
          </tr>`).join('')}
      </tbody>
    </table>
    ${shown.length > runs.length
      ? `<div style="text-align:center;margin:8px 0"><button class="btn ghost sm" data-act="lineage-more">加载更多（还有 ${shown.length - runs.length} 条）</button></div>`
      : (shown.length && !runs.length ? '<div class="lineage-empty">没有失败状态的 run。</div>' : '')}
    <div id="diff-view"></div>`;
  box.querySelectorAll('button[data-act]').forEach(btn => {
    btn.onclick = () => {
      const rid = Number(btn.dataset.id);
      if (btn.dataset.act === 'diff') showRunDiff(rid);
      if (btn.dataset.act === 'attr') showRunAttribution(rid);
      if (btn.dataset.act === 'restore') doRestore(rid);
      if (btn.dataset.act === 'fork') doForkFromRun(rid);
      if (btn.dataset.act === 'push') doPushGitHub(rid);
      if (btn.dataset.act === 'replicate') {
        const sel = document.getElementById('repl-source');
        if (sel) { sel.value = String(rid); }
        const fold = document.getElementById('batch-fold');
        if (fold) fold.open = true;
        const panel = document.getElementById('replication-panel');
        if (panel) panel.scrollIntoView({ behavior: scrollAnim(), block: 'center' });
      }
    };
  });
  box.querySelectorAll('button[data-act="lineage-more"]').forEach(btn => {
    btn.onclick = () => { lineageLimit += 20; renderLineage(); };
  });
  const failedOnly = $('lineage-failed-only');
  if (failedOnly) {
    failedOnly.onchange = () => {
      lineageOnlyFailed = failedOnly.checked;
      lineageLimit = 20;
      renderLineage();
    };
  }
  focusHashRun();
}

// 从终端侧栏点某条运行的 ↗ 进来时会带 #run-<id>：展开代码区并高亮那一行。
// renderLineage 会被反复调用（状态刷新），所以滚动只做一次。
function focusHashRun() {
  const m = /^#run-(\d+)$/.exec(location.hash || '');
  if (!m) return;
  const tr = document.getElementById('run-' + m[1]);
  if (!tr) return;
  const body = tr.closest('.work-body');
  if (body && body.style.display === 'none') {
    if (typeof toggleWork === 'function') toggleWork(body.dataset.workBody || 'code');
    else body.style.display = '';
  }
  tr.classList.add('run-flash');
  if (window.__hashRunScrolled) return;
  window.__hashRunScrolled = true;
  setTimeout(() => {
    try { tr.scrollIntoView({ block: 'center' }); } catch (e) { /* noop */ }
  }, 80);
}

async function doPushGitHub(runId) {
  let configs = [];
  try { configs = await api('/api/github/configs'); } catch (e) { toast(e.message, true); return; }
  if (!configs.length) {
    if (!await confirmDanger({
      title: '尚未配置 GitHub', level: 'warn', confirmText: '去设置',
      message: '还没有可用的仓库配置，现在去设置页添加？'
    })) return;
    location.href = '/settings'; return;
  }
  let cfg = configs[0];
  if (configs.length > 1) {
    const choice = await askInput({
      title: '选择推送仓库', label: '仓库序号', value: '1',
      message: configs.map((c, i) => `${i + 1}. ${c.repo_full_name}`).join('；')
    });
    if (choice === null) return;
    const idx = Number(choice) - 1;
    if (!configs[idx]) return;
    cfg = configs[idx];
  }
  if (!await confirmDanger({
    title: '推送代码到 GitHub',
    message: `把 run #${runId} 的代码快照推送到 ${cfg.repo_full_name}（分支 ${cfg.default_branch}）。`,
    consequences: ['代码会上传到你的远程仓库', '推送记录与 commit 链接会写入报告'],
    confirmText: '确认推送'
  })) return;

  const body = { config_id: cfg.id, run_id: runId, ack_sensitive: false };
  try {
    let r = await api('/api/experiments/' + EXP.id + '/push', { method: 'POST', body });
    if (r.need_ack) {
      if (!await confirmDanger({
        title: '疑似敏感信息', level: 'warn', confirmText: '仍然推送',
        message: '扫描到以下内容，请确认后再继续：',
        consequences: (r.warnings || []).map(w => `${w.path}：${w.kind}`)
      })) return;
      body.ack_sensitive = true;
      r = await api('/api/experiments/' + EXP.id + '/push', { method: 'POST', body });
    }
    toast('已推送：' + r.url);
    if (typeof reload === 'function') await reload();
    else location.reload();
  } catch (e) { toast(e.message, true); }
}

async function showRunDiff(rid) {
  const view = $('diff-view');
  view.innerHTML = `<div class="diff-box">正在读取代码差异…</div>`;
  try {
    const d = await api(`/api/runs/${rid}/diff`);
    const base = d.base ? esc(d.base.slice(0, 8)) : '初始提交';
    view.innerHTML = `<div class="diff-box">
      <div class="diff-head"><b>Run #${rid} 代码差异</b><span class="tiny faint">${base} → ${esc((d.target || '').slice(0, 8))}</span>
        <button class="btn ghost sm" id="btn-close-diff">关闭</button></div>
      <pre class="diff-pre">${esc(d.patch || '无代码变更')}</pre>
    </div>`;
    $('btn-close-diff').onclick = () => { view.innerHTML = ''; };
  } catch (e) {
    view.innerHTML = `<div class="diff-box err">${esc(e.message)}</div>`;
  }
}

async function showRunAttribution(rid) {
  const view = $('diff-view');
  if (!view) return;
  view.innerHTML = `<div class="diff-box">正在比对数据 / 代码 / 超参…</div>`;
  const close = () => { view.innerHTML = ''; };
  try {
    const d = await api(`/api/runs/${rid}/attribution`);
    if (!d.available) {
      view.innerHTML = `<div class="diff-box">
        <div class="diff-head"><b>Run #${rid} 差异归因</b>
          <button class="btn ghost sm" id="btn-close-attr">关闭</button></div>
        <div class="tiny faint" style="padding:8px 0">${esc(d.reason || '暂时无法归因')}</div>
      </div>`;
      $('btn-close-attr').onclick = close;
      return;
    }
    const badge = s => s.changed === true ? '<span class="badge err">变了</span>'
      : s.changed === false ? '<span class="badge idle">未变</span>'
        : '<span class="badge">无记录</span>';
    const block = (title, s, body) => `<div class="diff-sec">
      <div class="diff-sec-head"><b>${title}</b>${badge(s)}
        ${s.reason ? `<span class="tiny faint">${esc(s.reason)}</span>` : ''}</div>
      ${body}
    </div>`;
    const lis = arr => arr.length
      ? `<ul class="diff-list">${arr.map(x => `<li>${x}</li>`).join('')}</ul>`
      : '<div class="tiny faint">—</div>';
    const dataBody = lis((d.sections.data.items || []).map(i =>
      `<span class="mono">${esc(i.name)}</span>：`
      + `${esc(i.before || '—')} → ${esc(i.after || '—')}`));
    const codeBody = lis((d.sections.code.files || []).map(f =>
      `<span class="mono">${esc(f.path)}</span> <span class="tiny">+${f.additions}/-${f.deletions}</span>`));
    const paramBody = lis((d.sections.params.items || []).map(i =>
      `<span class="mono">${esc(i.key)}</span>：`
      + `${esc(String(i.before))} → ${esc(String(i.after))}`));
    const codeCount = d.sections.code.changed
      ? `<div class="tiny faint">共 ${d.sections.code.file_count || (d.sections.code.files || []).length} 个文件，+${d.sections.code.additions}/-${d.sections.code.deletions}</div>` : '';
    view.innerHTML = `<div class="diff-box">
      <div class="diff-head"><b>Run #${rid} 差异归因</b>
        <span class="tiny faint">对照 #${d.base.id}（${d.base.sha ? esc(d.base.sha.slice(0, 8)) : '无快照'}）</span>
        <button class="btn ghost sm" id="btn-copy-attr">复制结论</button>
        <button class="btn ghost sm" id="btn-close-attr">关闭</button></div>
      <div class="tiny" style="padding:6px 0">${esc(d.summary)}</div>
      ${block('① 数据', d.sections.data, dataBody)}
      ${block('② 代码', d.sections.code, codeCount + codeBody)}
      ${block('③ 超参', d.sections.params, paramBody)}
      <div class="tiny faint">这里只回答「哪里变了」，不解释指标为什么升降；判断哪次更好请用假设台账。</div>
    </div>`;
    $('btn-close-attr').onclick = close;
    $('btn-copy-attr').onclick = () => {
      const text = `Run #${rid} vs #${d.base.id}\n${d.summary}\n`
        + `数据：${(d.sections.data.items || []).map(i => `${i.name} ${i.before}→${i.after}`).join('；') || '—'}\n`
        + `代码：${(d.sections.code.files || []).map(f => `${f.path} +${f.additions}/-${f.deletions}`).join('；') || '—'}\n`
        + `超参：${(d.sections.params.items || []).map(i => `${i.key} ${i.before}→${i.after}`).join('；') || '—'}`;
      if (navigator.clipboard) {
        navigator.clipboard.writeText(text).then(() => toast('已复制结论'),
          () => toast('复制失败，请手动选择文本', true));
      } else {
        toast('当前浏览器不支持一键复制', true);
      }
    };
  } catch (e) {
    view.innerHTML = `<div class="diff-box err">${esc(e.message)}</div>`;
  }
}

async function doRestore(rid) {
  if (!await confirmDanger({
    title: '恢复代码快照', level: 'warn', confirmText: '恢复',
    message: `把 run #${rid} 的代码快照恢复到当前实验？`,
    consequences: ['当前未提交的修改会被覆盖', '恢复动作会形成新的 git 提交']
  })) return;
  try {
    const r = await api(`/api/runs/${rid}/restore`, { method: 'POST' });
    toast(`已恢复 ${r.files} 个文件，新提交 ${(r.sha || '').slice(0, 8)}`);
    await reload();
  } catch (e) { toast(e.message, true); }
}

async function doForkFromRun(rid) {
  const title = await askInput({
    title: '从快照派生新实验', label: '新实验标题',
    value: `${EXP.title} · fork #${rid}`, confirmText: '创建'
  });
  if (!title) return;
  try {
    const r = await api(`/api/runs/${rid}/fork`, { method: 'POST', body: { title } });
    toast('已从该快照派生新实验');
    location.href = `/exp/${r.id}`;
  } catch (e) { toast(e.message, true); }
}

/* ---------------- N8 实验页成本-收益一行 ---------------- */
async function renderCostLine() {
  const box = $('cost-line');
  if (!box) return;
  try {
    const d = await api(`/api/experiments/${EXP.id}/roi`);
    if (!d.available) { box.textContent = ''; return; }
    const it = d.item || {};
    const money = v => '¥' + Number(v).toFixed(2);
    const pp = v => (v > 0 ? '+' : '') + (Number(v) * 100).toFixed(1) + 'pp';
    const parts = [];
    if (it.cost > 0) parts.push(`本实验花费 ${money(it.cost)}`);
    else parts.push('本实验没有计价花费（本机运行或未配 GPU 单价）');
    if (it.delta != null) {
      parts.push(it.delta > 0
        ? `相对对照 run ${pp(it.delta)}` + (it.cost_per_point != null
          ? `（${money(it.cost_per_point)}/点）` : '（花费未计价，算不出元/点）')
        : '相对对照 run 无正收益');
    } else {
      parts.push('还没有可比的对照 run');
    }
    box.textContent = parts.join('，') + '。仅供参考，不构成取舍依据。';
  } catch (e) {
    box.textContent = '';
  }
}

/* ---------------- N4 参数敏感性 ---------------- */
async function loadSensitivity() {
  const box = $('sensitivity-body');
  if (!box) return;
  box.innerHTML = '<div class="tiny faint">正在分析…</div>';
  try {
    const d = await api(`/api/experiments/${EXP.id}/sensitivity`);
    if (!d.available) {
      box.innerHTML = `<div class="tiny faint">${esc(d.reason || '样本不足，先多跑几组')}</div>`;
      return;
    }
    const rho = v => (v === null || v === undefined) ? '—' : v.toFixed(3);
    const rows = (d.params || []).map(p => {
      if (p.kind === 'numeric') {
        const bins = (p.bins || []).map(b =>
          `${b.range[0]}~${b.range[1]}：${b.mean.toFixed(4)}（n=${b.n}）`).join('；');
        return `<tr>
          <td class="mono">${esc(p.name)}</td>
          <td>${rho(p.rho)}</td>
          <td class="mono">${p.best_range ? p.best_range.join(' ~ ') : '—'}</td>
          <td class="tiny faint">${esc(bins)}</td>
        </tr>`;
      }
      const groups = (p.groups || []).map(g =>
        `${g.value}：${g.mean.toFixed(4)}±${g.std.toFixed(4)}（n=${g.n}）`).join('；');
      return `<tr>
        <td class="mono">${esc(p.name)}<span class="tiny faint"> · 分类</span></td>
        <td>—</td>
        <td>—</td>
        <td class="tiny faint">${esc(groups)}</td>
      </tr>`;
    }).join('');
    const sug = d.suggested_matrix;
    box.innerHTML = `
      <div class="tiny faint" style="margin-bottom:6px">
        指标 ${esc(d.metric)} · n=${d.n} · 聚合=末值 · 未做多重校正 · ${esc(d.note)}
      </div>
      <table class="lineage-table">
        <thead><tr><th>参数</th><th>ρ（秩相关）</th><th>最优区间</th><th>分箱均值 / 各取值均值</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="4" class="tiny faint">没有可分析的参数</td></tr>'}</tbody>
      </table>
      ${sug ? `<div class="sens-suggest">
        <b>下一轮建议</b> <span class="tiny faint">${esc(d.suggested_note || '')}</span>
        <pre class="sens-pre">${esc(JSON.stringify(sug, null, 2))}</pre>
        <button class="btn ghost sm" id="btn-sens-fill">复制到批量表单</button>
      </div>` : `<div class="tiny faint" style="margin-top:8px">${esc(d.suggested_note || '没有建议')}</div>`}`;
    const fill = $('btn-sens-fill');
    if (fill) fill.onclick = () => {
      const ta = $('batch-matrix');
      if (!ta) return;
      ta.value = JSON.stringify(sug);
      ta.focus();
      toast('已填入批量表单，确认后再点「提交批量运行」');
    };
  } catch (e) {
    box.innerHTML = `<div class="tiny faint">敏感性分析失败：${esc(e.message)}</div>`;
  }
}

function setupSensitivity() {
  const btn = $('btn-sensitivity');
  if (btn) btn.onclick = () => loadSensitivity();
}

function tickElapsed() {
  const r = S.run;
  if (!r || !r.started_at) return;
  const nowMs = Date.now() + S.clockSkew;
  const endMs = r.finished_at ? r.finished_at * 1000 : nowMs;
  $('st-elapsed').textContent = fmtDuration((endMs - r.started_at * 1000) / 1000);
}

function pushLog(line, kind) {
  const cls = kind || classify(line);
  S.logLines.push({ text: line, kind: cls });
  if (S.logLines.length > 2500) S.logLines.splice(0, S.logLines.length - 2100);
  S.logCount = S.logLines.length;
  const box = $('logbox');
  if (!box) return;
  if (S.logFilter === 'all' && !S.logSearch && !S.logFold && S.logLines.length <= S.logLimit) {
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    const span = document.createElement('span');
    span.className = 'l ' + cls;
    span.textContent = line;
    box.appendChild(span);
    if (atBottom) box.scrollTop = box.scrollHeight;
  } else if (S.logFilter === 'all' && !S.logSearch && !S.logFold) {
    if (!logRenderTimer) logRenderTimer = setTimeout(() => { logRenderTimer = null; renderLog(); }, 120);
  } else {
    renderLog();
  }
}

let logRenderTimer = null;
function highlightLog(text, q) {
  const e = esc(text);
  if (!q) return e;
  const needle = esc(q).toLowerCase();
  const lower = e.toLowerCase();
  let out = '', pos = 0, i;
  while ((i = lower.indexOf(needle, pos)) !== -1) {
    out += e.slice(pos, i) + '<mark>' + e.slice(i, i + needle.length) + '</mark>';
    pos = i + needle.length;
  }
  return out + e.slice(pos);
}
function renderLog() {
  const box = $('logbox');
  if (!box) return;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const oldHeight = box.scrollHeight, oldTop = box.scrollTop;
  let lines = S.logLines;
  if (S.logFilter === 'metric') lines = lines.filter(x => x.kind === 'metric');
  else if (S.logFilter === 'error') lines = lines.filter(x => x.kind === 'err' || x.kind === 'warn');
  else if (S.logFilter === 'stage') lines = lines.filter(x => x.kind === 'stage');
  if (S.logSearch) {
    const q = S.logSearch.toLowerCase();
    lines = lines.filter(x => x.text.toLowerCase().includes(q));
  }
  const start = Math.max(0, lines.length - S.logLimit);
  const view = lines.slice(start);
  let html = start > 0
    ? `<button type="button" class="log-more" id="log-more">加载更早的 ${start} 行</button>`
    : '';
  let prev = null, dup = 0;
  view.forEach(x => {
    if (S.logFold && x.text === prev) { dup++; return; }
    if (dup > 0) { html += `<span class="log-dup">… 重复 ×${dup + 1}</span>`; dup = 0; }
    prev = x.text;
    html += `<span class="l ${x.kind || ''}">${highlightLog(x.text, S.logSearch)}</span>`;
  });
  if (dup > 0) html += `<span class="log-dup">… 重复 ×${dup + 1}</span>`;
  box.innerHTML = html;
  const more = $('log-more');
  if (more) more.onclick = () => {
    S.logLimit += 400;
    renderLog();
    box.scrollTop = oldTop + (box.scrollHeight - oldHeight);
  };
  if (atBottom) box.scrollTop = box.scrollHeight;
}

function classify(line) {
  if (!line) return '';
  const l = line.toLowerCase();
  if (l.includes('@@metric')) return 'metric';
  if (l.includes('[stage]')) return 'stage';
  if (l.includes('traceback') || l.includes('error') || l.includes('exception') || l.includes('失败')) return 'err';
  if (l.includes('warn') || l.includes('警告')) return 'warn';
  return '';
}

function addMetric(name, value, step) {
  if (!S.series[name]) S.series[name] = [];
  const arr = S.series[name];
  arr.push({ v: value, s: step });
  if (arr.length > 800) arr.shift();
  scheduleDraw();
}

function scheduleDraw() {
  if (S.drawTimer) return;
  S.drawTimer = setTimeout(() => { S.drawTimer = null; drawCharts(); }, 60);
}

function drawCharts() {
  const box = $('charts');
  const names = Object.keys(S.series).filter(n => S.series[n].length > 1);
  if (!names.length) {
    if (!box.dataset.empty) { box.innerHTML = '<div class="tiny faint" style="padding:8px 2px">训练开始后，指标曲线会出现在这里</div>'; box.dataset.empty = '1'; }
    return;
  }
  box.dataset.empty = '';
  // 期刊插图配色：低饱和、可印刷
  const palette = ['#0F5F46', '#1F5C8B', '#A6702A', '#6B4A8E', '#9A2A1E', '#2A7F7F'];
  names.sort().forEach((n, i) => {
    let el = box.querySelector(`[data-m="${CSS.escape(n)}"]`);
    const pts = S.series[n];
    const last = pts[pts.length - 1].v;
    if (!el) {
      el = document.createElement('div');
      el.className = 'chart-box';
      el.dataset.m = n;
      el.innerHTML = `<div class="chart-title"><span>${esc(n)}</span><b></b></div><canvas></canvas>`;
      box.appendChild(el);
    }
    const meta4 = ((EXP || {}).metric_meta || {})[n] || {};
    el.querySelector('b').textContent = fmtNum(last) + (meta4.unit || '');
    drawLines(el.querySelector('canvas'), [{
      label: '实时',
      color: palette[i % palette.length],
      points: pts.map((p, j) => ({ x: p.s != null ? p.s : j, y: p.v })),
    }], { height: 96, area: true, xUnit: 'step', metricName: n });
  });
  // 叠加图跟着实时曲线走，但别每帧都回查历史（3s 节流够了）
  if (S.overlay && !S.overlayTimer) {
    S.overlayTimer = setTimeout(() => { S.overlayTimer = null; loadOverlay(); }, 3000);
  }
}

function fmtNum(v) {
  return fmt.num(v);
}

/* --------- A4/U1/U2：多次 run 的同一指标叠加在同一张画布上 --------- */
const OVERLAY_COLORS = ['#0F5F46', '#1F5C8B', '#A6702A', '#6B4A8E', '#9A2A1E', '#2A7F7F'];

// 颜色跟着 run_id 走，勾选/隐藏某条不会让其余曲线换色
function overlayColor(runId) {
  return OVERLAY_COLORS[Number(runId) % OVERLAY_COLORS.length];
}

async function loadOverlay(force) {
  const box = $('charts-overlay');
  const hint = $('overlay-hint');
  if (!box) return;
  if (!S.overlay && !force) { box.innerHTML = ''; return; }
  const names = Object.keys(S.series).filter(n => S.series[n].length > 1).sort().slice(0, 6);
  if (!names.length) {
    box.innerHTML = '';
    if (hint) hint.textContent = '还没有可叠加的指标';
    return;
  }
  try {
    const x = S.overlayX === 'wall' ? 'wall' : 'step';
    const data = await api(`/api/experiments/${EXP.id}/series?metrics=${encodeURIComponent(names.join(','))}&x=${x}`);
    S.overlayData = data;
    renderOverlay();
  } catch (e) {
    if (hint) hint.textContent = '叠加失败：' + (e.message || e);
  }
}

function renderOverlay() {
  const box = $('charts-overlay');
  const hint = $('overlay-hint');
  const data = S.overlayData;
  if (!box || !data) return;
  const x = data.x === 'wall' ? 'wall' : 'step';
  const rail = box.closest('.mon-body') || box.parentElement;
  const keepTop = rail ? rail.scrollTop : 0;
  box.innerHTML = '';
  let metricCount = 0, runTotal = 0;
  (data.metrics || []).forEach(m => {
    const runs = m.runs || [];
    if (runs.length < 2) return;
    let shown = runs.filter(r => !S.overlayHidden.has(r.run_id));
    if (!shown.length) shown = runs.slice(-2);
    // 末值差异 < 0.5% 的曲线折叠掉（只在开启时）
    if (S.overlayDiff && shown.length > 2) {
      const lastVals = shown.map(r => { const p = (r.points || []).slice(-1)[0]; return p ? p.y : 0; });
      const lo = Math.min(...lastVals), hi = Math.max(...lastVals);
      const reach = Math.max(Math.abs(hi), Math.abs(lo), 1e-9);
      if ((hi - lo) / reach < 0.005) shown = shown.slice(-2);
    }
    const shownIds = new Set(shown.map(r => r.run_id));
    const legend = runs.map(r => {
      const on = shownIds.has(r.run_id);
      const base = Number(S.overlayBase) === Number(r.run_id);
      return `<button type="button" class="ov-chip${on ? ' on' : ''}${base ? ' base' : ''}" data-run="${r.run_id}"
        style="--c:${overlayColor(r.run_id)}"
        title="${on ? '点击隐藏' : '点击显示'}，双击设为基线">${on ? '■' : '□'} #${esc(r.run_id)}${base ? '<i>基</i>' : ''}</button>`;
    }).join('');
    const lastP = (shown[shown.length - 1].points || []).slice(-1)[0];
    const el = document.createElement('div');
    el.className = 'chart-box';
    el.dataset.m = m.name;
    el.innerHTML = `<div class="chart-title"><span>${esc(m.name)}</span><b>${lastP ? fmtNum(lastP.y) : ''}</b></div>
      <canvas></canvas><div class="ov-legend">${legend}</div>`;
    box.appendChild(el);
    const series = shown.map(r => ({
      label: '#' + r.run_id,
      color: overlayColor(r.run_id),
      points: (r.points || []).map(p => ({ x: p.x, y: p.y, run: r.run_id, mid: p.metric_id })),
    }));
    drawLines(el.querySelector('canvas'), series, {
      height: 96,
      band: shown.length >= 2 ? m.band : null,
      xUnit: x === 'wall' ? 's' : 'step',
      metricName: m.name,
      eid: EXP.id,
    });
    metricCount++;
    runTotal = Math.max(runTotal, runs.length);
  });
  if (hint) {
    hint.textContent = metricCount
      ? `${metricCount} 个指标 · 最多 ${runTotal} 次 run · ${x === 'wall' ? '按时间' : '按 step'}`
      : '这些指标只有一次 run，暂无叠加';
  }
  if (rail) rail.scrollTop = keepTop;
  renderOverlayCompare();
}

/* ---------------- U4：叠加图上就地比较 ---------------- */

function overlayVisibleRuns() {
  const ids = new Set();
  ((S.overlayData || {}).metrics || []).forEach(m => {
    (m.runs || []).forEach(r => {
      if (!S.overlayHidden.has(Number(r.run_id))) ids.add(Number(r.run_id));
    });
  });
  return Array.from(ids);
}

function renderOverlayCompare() {
  const box = $('ov-compare');
  if (!box) return;
  const ids = S.overlay ? overlayVisibleRuns() : [];
  if (ids.length < 4) {
    box.style.display = 'none';
    box.innerHTML = '';
    return;
  }
  const half = Math.floor(ids.length / 2);
  const chips = ids.map(id =>
    `<button type="button" class="ov-chip on" data-drop="${id}" style="--c:${overlayColor(id)}"
      title="从比较中剔除">#${id} ×</button>`).join('');
  box.style.display = '';
  box.innerHTML = `<div class="ov-cmp-head">
      <b>就地比较</b>
      <span class="tiny faint">${ids.length} 条可见，按开始时间对半分（前 ${half} 条为基线）</span>
      <button class="btn sm" id="ov-cmp-run">算差异</button>
    </div>
    <div class="ov-cmp-chips">${chips}</div>
    <div id="ov-cmp-result"></div>`;
  $('ov-cmp-run').onclick = runOverlayCompare;
  box.querySelectorAll('[data-drop]').forEach(el => {
    el.onclick = () => {
      S.overlayHidden.add(Number(el.dataset.drop));
      toast(`已从比较中剔除 #${el.dataset.drop}`);
      renderOverlay();          // 重建后自动重算
      if ($('ov-cmp-run')) runOverlayCompare();
    };
  });
}

async function runOverlayCompare() {
  const res = $('ov-cmp-result');
  if (!res) return;
  const ts = new Map((EXP.runs || []).map(r => [Number(r.id), r.started_at || 0]));
  const ids = overlayVisibleRuns().sort((a, b) => (ts.get(a) || 0) - (ts.get(b) || 0));
  const half = Math.floor(ids.length / 2);
  const A = ids.slice(0, half), B = ids.slice(half);
  if (A.length < 2 || B.length < 2) {
    res.innerHTML = '<div class="tiny faint">可见运行不足 4 条，无法分组（每组至少 2 条）</div>';
    return;
  }
  const names = ((S.overlayData || {}).metrics || []).map(m => m.name).slice(0, 8);
  res.innerHTML = `<div class="tiny faint">正在计算 ${names.length} 个指标…</div>`;
  const rows = [];
  for (const name of names) {
    try {
      const r = await api(`/api/experiments/${EXP_ID}/stats`, {
        method: 'POST', body: { metric: name, groups: { A, B }, method: 'holm', dry_run: true },
      });
      (r.comparisons || []).forEach(c => rows.push({ name, c }));
    } catch (e) {
      rows.push({ name, err: e.message });
    }
  }
  const body = rows.map(({ name, c, err }) => {
    if (err) {
      return `<tr><td>${esc(name)}</td><td colspan="5" class="tiny faint">计算失败：${esc(err)}</td></tr>`;
    }
    if (!c.ok) {
      return `<tr><td>${esc(name)}</td><td colspan="5" class="tiny faint">${esc(c.reason || '数据不足')}（n=${c.n_a || 0}/${c.n_b || 0}）</td></tr>`;
    }
    const adj = c.p_adjusted != null ? c.p_adjusted : c.p_u;
    const sig = c.significant_adjusted != null ? c.significant_adjusted : c.significant;
    return `<tr><td>${esc(name)}</td>
      <td class="mono">${esc(c.mean_a)}</td>
      <td class="mono">${esc(c.mean_b)}</td>
      <td class="mono">${adj == null ? '—' : Number(adj).toFixed(4)}</td>
      <td class="mono">${c.cohen_d == null ? '—' : Number(c.cohen_d).toFixed(2)}</td>
      <td>${sig ? '<span class="badge ok">显著</span>' : '<span class="badge idle">不显著</span>'}</td></tr>`;
  }).join('');
  res.innerHTML = `<table class="mt ov-cmp-table"><thead><tr>
      <th>指标</th><th>基线均值</th><th>对比均值</th><th>p(校正)</th><th>d</th><th></th>
    </tr></thead><tbody>${body}</tbody></table>
    <div class="tiny faint">A = #${A.join(', #')} · B = #${B.join(', #')} · Holm 校正。这里只做速看，不写入报告；要落库请用下面的「组间统计对比」。</div>`;
}

function bindOverlay() {
  const btn = $('overlay-toggle');
  if (btn && !btn.dataset.bound) {
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => {
      S.overlay = !S.overlay;
      btn.classList.toggle('on', !!S.overlay);
      btn.textContent = S.overlay ? '收起叠加图' : '叠加历史 run';
      loadOverlay();
    });
  }
  const box = $('charts-overlay');
  if (box && !box.dataset.legendBound) {
    box.dataset.legendBound = '1';
    box.addEventListener('click', e => {
      const chip = e.target.closest('.ov-chip');
      if (!chip) return;
      const rid = Number(chip.dataset.run);
      if (S.overlayHidden.has(rid)) S.overlayHidden.delete(rid);
      else S.overlayHidden.add(rid);
      renderOverlay();
    });
    box.addEventListener('dblclick', e => {
      const chip = e.target.closest('.ov-chip');
      if (!chip) return;
      e.preventDefault();
      S.overlayBase = Number(chip.dataset.run);
      renderOverlay();
      toast(`已将 #${S.overlayBase} 设为基线`);
    });
  }
  const xSel = $('overlay-x');
  if (xSel && !xSel.dataset.bound) {
    xSel.dataset.bound = '1';
    xSel.onchange = () => {
      S.overlayX = xSel.value === 'wall' ? 'wall' : 'step';
      if (S.overlay) loadOverlay(true);
    };
  }
  const diffBox = $('overlay-diff');
  if (diffBox && !diffBox.dataset.bound) {
    diffBox.dataset.bound = '1';
    diffBox.onchange = () => {
      S.overlayDiff = !!diffBox.checked;
      renderOverlay();
    };
  }
}

function renderGpu(gpus) {
  if (!gpus || !gpus.length) return;
  $('gpu-box').style.display = '';
  $('gpu-box').innerHTML = gpus.map(g => {
    const pct = g.mem_total ? (g.mem_used / g.mem_total * 100) : 0;
    return `<div class="gpu-row">
      <span style="width:20px">${esc(g.index)}</span>
      <span style="width:52px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(g.name)}">${esc(g.name.slice(0, 8))}</span>
      <div class="gpu-bar"><i style="width:${Math.min(100, g.util)}%"></i></div>
      <span style="width:86px;text-align:right">${g.util.toFixed(0)}% · ${(g.mem_used / 1024).toFixed(1)}/${(g.mem_total / 1024).toFixed(0)}G</span>
    </div>`;
  }).join('');
}

/* ---------------- 运行落点：代码放在服务器哪个目录 ---------------- */
const DL_LABELS = {
  '': '自动（按代码默认）',
  hf: 'HuggingFace',
  'hf-mirror': 'HF 镜像（hf-mirror.com）',
  modelscope: '魔搭 ModelScope'
};

function renderPlacement() {
  const box = $('placement-body');
  if (!box) return;
  const p = EXP.placement || {};
  const dir = p.remote_dir || '';
  const planned = p.planned_dir || '';
  const remoteSub = p.remote_subdir || '';
  const src = p.download_source || '';
  const canWrite = PERM.can_write;
  const opts = Object.keys(DL_LABELS).map(v =>
    `<option value="${esc(v)}" ${src === v ? 'selected' : ''}>${esc(DL_LABELS[v])}</option>`).join('');
  const hostLine = p.host_id
    ? `${esc(p.host_name || '主机 #' + p.host_id)}${p.host_kind === 'local' ? ' <span class="tiny faint">（本机）</span>' : ''}`
    : '<span class="tiny faint">创建时未指定，运行时再选</span>';
  box.innerHTML = `
    <div class="placement-grid">
      <div class="placement-cell">
        <span class="tiny faint">执行机器</span>
        <div>${hostLine}</div>
      </div>
      <div class="placement-cell">
        <span class="tiny faint">最近一次实际目录</span>
        <div class="mono tiny">${dir
          ? `<code>${esc(dir)}</code> <button type="button" class="btn ghost sm" data-copy="${esc(dir)}">复制</button>`
          : '<span class="tiny faint">还没运行过；运行后这里显示真实路径</span>'}</div>
      </div>
      <div class="placement-cell">
        <span class="tiny faint">下次运行会放在</span>
        <div class="mono tiny">${planned ? `<code>${esc(planned)}</code>` : '<span class="tiny faint">—</span>'}</div>
      </div>
      <div class="placement-cell">
        <span class="tiny faint">数据 / 模型下载</span>
        <div>${esc(DL_LABELS[src] || src || DL_LABELS[''])}</div>
      </div>
    </div>
    ${p.error ? `<div class="tiny warn-text" style="margin-top:8px">目录设置有问题：${esc(p.error)}</div>` : ''}
    ${canWrite ? `<div class="placement-edit">
      <input type="text" id="placement-subdir" value="${esc(remoteSub)}" readonly
             placeholder="默认：主机工作目录" title="${esc(remoteSub)}" aria-label="代码在服务器上的父目录">
      <button type="button" class="btn sm" id="btn-pick-placement">选择文件夹</button>
      <button type="button" class="btn ghost sm" id="btn-clear-placement">用默认</button>
      <label class="tiny faint" style="display:inline-flex;align-items:center;gap:6px">下载来源
        <select id="placement-dl">${opts}</select>
      </label>
      <button type="button" class="btn sm" id="btn-save-placement">保存位置</button>
    </div>` : ''}`;
  const saveBtn = box.querySelector('#btn-save-placement');
  if (saveBtn) saveBtn.onclick = savePlacement;
  const pickBtn = box.querySelector('#btn-pick-placement');
  const clearBtn = box.querySelector('#btn-clear-placement');
  const subInput = box.querySelector('#placement-subdir');
  if (pickBtn && subInput) {
    pickBtn.onclick = async () => {
      const host = currentRunHost();
      const hid = Number((host && host.id) || p.host_id || 0);
      const isLocal = host ? (host.kind || 'ssh') === 'local' : p.host_kind === 'local';
      if (!hid && !isLocal) {
        return toast('先在页面上方选择运行服务器（点「跑在本机 / 跑在 xxx」徽标）', true);
      }
      const path = await openFolderPicker({
        hostId: hid,
        local: isLocal,
        startPath: subInput.value.trim(),
        title: '选择代码在服务器上的父文件夹',
        previewSuffix: `exp${EXP_ID}_r<运行号>`
      });
      if (path) { subInput.value = path; subInput.title = path; }
    };
    subInput.onclick = () => pickBtn.click();
  }
  if (clearBtn && subInput) {
    clearBtn.onclick = () => { subInput.value = ''; subInput.title = ''; };
  }
  box.querySelectorAll('[data-copy]').forEach(btn => {
    btn.onclick = async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.copy);
        toast('目录已复制');
      } catch (e) {
        toast('复制失败，请手动选择目录文本', true);
      }
    };
  });
}

async function savePlacement() {
  const sub = $('placement-subdir');
  const dl = $('placement-dl');
  const btn = $('btn-save-placement');
  if (!sub || !btn) return;
  btn.disabled = true; btn.textContent = '保存中…';
  const prevSrc = (EXP.placement || {}).download_source || '';
  try {
    const r = await api(`/api/experiments/${EXP_ID}/placement`, {
      method: 'POST',
      body: { remote_subdir: sub.value.trim(), download_source: dl ? dl.value : '' }
    });
    EXP.placement = r.placement || EXP.placement;
    renderPlacement();
    updatePreviews();
    const srcChanged = ((r.placement || {}).download_source || '') !== prevSrc;
    const hasCode = !!(EXP.code && (EXP.code.files || []).length);
    toast({ message: srcChanged && hasCode
      ? '已保存：下载来源变了，建议点「重新生成代码」让脚本改用新来源'
      : '已保存：下次运行按新位置上传', type: 'success' });
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false; btn.textContent = '保存位置';
  }
}

/* ---------------- 数据刷新 ---------------- */
async function reload() {
  // reload 会重建编辑器 DOM：先把未保存的修改落盘，避免轮询/任务完成把改动冲掉
  let keepEditor = false;
  if (S.dirty) {
    try { await saveCode(true); }
    catch (e) { keepEditor = true; }   // 保存失败：保留当前编辑器与 dirty，不重建
  }
  const d = await api(`/api/experiments/${EXP_ID}`);
  EXP = { ...EXP, ...d };
  S.files = d.files || [];
  S.status = d.status;
  if (d.latest_run) S.run = d.latest_run;
  try { EXP.run_datasets = JSON.parse((d.latest_run || {}).dataset_json || '[]'); }
  catch { EXP.run_datasets = []; }
  safeRender(renderPlan);
  if (!keepEditor) safeRender(renderCode);
  safeRender(renderSummary);
  safeRender(() => renderRun(S.run));
  safeRender(loadSmokePanel);
  safeRender(renderLineage);
  safeRender(renderMode);
  safeRender(renderReplication);
  safeRender(() => { reloadHypotheses(); });   // N1：run 结束后建议判定要跟着变
  safeRender(renderCostLine);                  // N8：花费与收益跟着 run 变
  safeRender(renderCriteria);
  safeRender(renderAudits);
  safeRender(renderUsage);
  safeRender(renderDatasetBind);
  safeRender(renderPlacement);
  safeRender(renderRepro);
  safeRender(renderGuard);
  safeRender(renderEnergy);
  safeRender(renderStatsCompare);
  safeRender(renderAITrust);
  safeRender(applyFocusMode);
  safeRender(renderKaka);
  safeRender(() => setStatus(d.status));
  safeRender(updatePreviews);
  safeRender(loadLastCodeError);                // 刷新后仍能「按上次报错补全方案」
  $('btn-replan').disabled = false;
  $('btn-recode').disabled = false;
  $('btn-plan').disabled = false;
  $('btn-code').disabled = false;
  $('crit-cancel') && ($('criteria-editor').style.display = 'none');
}

/* 上次生成代码失败的原因：只在「还没有代码」时问一次后端，
   拿回来画到方案卡顶部，页面刷新后也能继续按报错补方案。 */
let codeErrorFetched = false;
async function loadLastCodeError() {
  if (codeErrorFetched || S.lastCodeError) return;
  codeErrorFetched = true;
  if (((EXP.code || {}).files || []).length) return;   // 已经有代码，不必提示
  try {
    const r = await api(`/api/experiments/${EXP_ID}/last-error?kind=code`, { fresh: true });
    if (r && r.error) { S.lastCodeError = r.error; renderPlan(); }
  } catch (e) {
    // 辅助信息，取不到不打扰
  }
}

async function loadMetrics() {
  // fresh：始终取最新数据，但并发的多次调用仍会被 api() 合并成 1 个请求（T36）
  const r = await api(`/api/experiments/${EXP_ID}/metrics`, { fresh: true });
  S.series = {};
  for (const [k, v] of Object.entries(r.series || {})) S.series[k] = v;
  scheduleDraw();
}

/* ---------------- H6：多种子重复 ---------------- */
let replTimer = null;

function replSourceOptions() {
  const runs = (EXP.runs || []).filter(r => r.status === 'finished' && r.source !== 'imported');
  return runs.map(r => {
    const st = r.started_at ? fmtClock(r.started_at) : '';
    return `<option value="${r.id}">run #${r.id} · ${st}${r.git_sha ? ' · ' + esc(String(r.git_sha).slice(0, 7)) : ''}</option>`;
  }).join('');
}

function renderReplication() {
  const sel = document.getElementById('repl-source');
  if (!sel) return;
  const cur = sel.value;
  sel.innerHTML = replSourceOptions() || '<option value="">还没有已完成的 run</option>';
  if (cur) sel.value = cur;
  const policy = document.getElementById('repl-seed-policy');
  if (policy) policy.onchange = () => {
    const box = document.getElementById('repl-seeds');
    if (box) box.style.display = policy.value === 'fixed_list' ? '' : 'none';
  };
  loadReplicationSummary();
}

async function loadReplicationSummary() {
  const list = document.getElementById('repl-list');
  try {
    const batches = await api(`/api/experiments/${EXP_ID}/batches`);
    const reps = (batches.items || batches || []).filter(b => b.kind === 'replication');
    if (!reps.length) {
      if (list) list.innerHTML = '<div class="tiny faint">还没有重复组。选一个已完成的 run，换不同 seed 重复几次。</div>';
      const card = document.getElementById('replication-card');
      if (card) card.style.display = 'none';
      return;
    }
    const latest = reps[0];
    const d = await api(`/api/experiments/${EXP_ID}/batches/${latest.id}/replication`);
    if (list) list.innerHTML = replicationHtml(d, true);
    renderReplicationCard(d);
    const active = ['0', '1'].includes(String(latest.started));
    if (active) {
      if (replTimer) clearInterval(replTimer);
      replTimer = setTimeout(loadReplicationSummary, 8000);
    } else if (replTimer) { clearInterval(replTimer); replTimer = null; }
  } catch (e) { /* 重复汇总失败不打扰页面 */ }
}

function replicationHtml(d, compact) {
  const s = d.summary || {};
  const metrics = s.metrics || {};
  if (!Object.keys(metrics).length) {
    return `<div class="tiny faint" style="margin-top:8px">重复组 #${(d.batch || {}).id}：还没有跑完的重复 run。</div>`;
  }
  let rows = Object.entries(metrics).map(([name, st]) => {
    const ci = st.ci95 ? `[${Number(st.ci95[0]).toPrecision(4)}, ${Number(st.ci95[1]).toPrecision(4)}]` : '样本不足，不给区间';
    return `<tr><td class="tiny">${esc(name)}</td><td class="tiny">${st.n}</td>
      <td class="tiny">${Number(st.mean).toPrecision(5)} ± ${Number(st.std).toPrecision(3)}</td>
      <td class="tiny">${ci}</td><td class="tiny faint">${esc(st.ci_method || '')}</td></tr>`;
  }).join('');
  let html = `<div class="tiny" style="margin-top:8px">重复组 #${(d.batch || {}).id}：n=${s.n}（跑完 ${s.finished_n}），seed 策略 ${esc(s.seed_policy)}</div>
    <table class="ds-table" style="margin-top:4px"><thead><tr><th>指标</th><th>n</th><th>均值 ± 标准差</th><th>95% 区间</th><th></th></tr></thead>
    <tbody>${rows}</tbody></table>
    <div class="tiny faint" style="margin-top:4px">${esc(s.note || '')}</div>`;
  const cmp = d.compare;
  if (cmp && (cmp.items || []).length) {
    html += '<div class="tiny" style="margin-top:6px">与对照 run #' + cmp.baseline_run_id + ' 比较：</div>';
    html += cmp.items.map(it => {
      const cls = it.verdict === 'inconclusive' ? 'idle' : (it.verdict === 'better' ? 'ok' : 'warn');
      return `<div class="tiny"><span class="badge ${cls}">${esc(it.verdict === 'inconclusive' ? '不结论' : (it.verdict === 'better' ? '超出噪声·更好' : '超出噪声·更差'))}</span>
        ${esc(it.metric)}：差值 ${Number(it.diff).toPrecision(4)}，种子噪声 ${Number(it.noise_std).toPrecision(3)}</div>`;
    }).join('');
    html += `<div class="tiny faint">${esc(cmp.note || '')}</div>`;
  }
  return html;
}

function renderReplicationCard(d) {
  const card = document.getElementById('replication-card');
  if (!card) return;
  const s = d.summary || {};
  const metrics = s.metrics || {};
  const names = Object.keys(metrics);
  if (!names.length) { card.style.display = 'none'; return; }
  const first = metrics[names[0]];
  const cmp = (d.compare && d.compare.items || []).find(x => x.metric === names[0]);
  const verdict = cmp ? (cmp.verdict === 'inconclusive' ? '差值落在种子噪声内，不结论'
    : (cmp.verdict === 'better' ? '差值超出种子噪声（方向更好）' : '差值超出种子噪声（更差）')) : '';
  card.style.display = '';
  card.innerHTML = `<div class="sec-head"><div class="sec-title">重复性</div><span class="eyebrow">Replication</span>
      <span class="badge ${cmp && cmp.verdict === 'inconclusive' ? 'idle' : 'run'}">n=${s.finished_n || 0}</span></div>
    <div class="card-pad">
      <div class="tiny">${esc(names[0])}：均值 ${Number(first.mean).toPrecision(5)} ± ${Number(first.std).toPrecision(3)}
        ${first.ci95 ? `，95% CI [${Number(first.ci95[0]).toPrecision(4)}, ${Number(first.ci95[1]).toPrecision(4)}]` : ''}</div>
      ${verdict ? `<div class="tiny" style="margin-top:4px">${esc(verdict)}</div>` : ''}
      <div class="tiny faint">只估种子方差，不能替代独立复现；采纳与否由人决定。</div>
    </div>`;
}

async function submitReplication() {
  const sel = document.getElementById('repl-source');
  const rid = Number((sel || {}).value || 0);
  if (!rid) return toast('选一个已完成的 run 作为重复源', true);
  const n = Number((document.getElementById('repl-n') || {}).value || 3);
  const policy = (document.getElementById('repl-seed-policy') || {}).value || 'random';
  const seedsRaw = (document.getElementById('repl-seeds') || {}).value || '';
  const body = { n, seed_policy: policy };
  if (policy === 'fixed_list') {
    body.seeds = seedsRaw.split(/[,，\s]+/).map(x => Number(x)).filter(Boolean);
  }
  const ok = await confirmDanger({
    title: '提交多种子重复', level: 'warn', confirmText: '提交',
    message: `会复制 run #${rid} 的代码快照、数据版本与参数，用 ${n} 个不同 seed 重复跑。`,
    consequences: ['这是 ' + n + ' 倍卡时，提交前会按 n × 单次预估预扣', '只估种子方差，不能替代独立复现']
  });
  if (!ok) return;
  const btn = $('btn-repl-run');
  if (btn) { btn.disabled = true; btn.textContent = '提交中…'; }
  try {
    const r = await api(`/api/runs/${rid}/replicate`, { method: 'POST', body });
    toast(`已提交重复组 #${r.batch_id}：${r.n} 次`);
    loadReplicationSummary();
  } catch (e) { toast(e.message, true); }
  finally { if (btn) { btn.disabled = false; btn.textContent = '提交重复验证'; } }
}

/* ---------------- H5：检查点登记 ---------------- */
function ckptRunId() {
  const rid = (S.run && S.run.id) || (EXP.latest_run && EXP.latest_run.id) || 0;
  return Number(rid) || 0;
}

async function loadCheckpoints(scan) {
  const box = $('ckpt-list');
  const rid = ckptRunId();
  if (!box) return;
  if (!rid) { box.innerHTML = '<div class="tiny faint">还没有运行记录。</div>'; return; }
  box.innerHTML = '<div class="tiny faint">正在读取检查点…</div>';
  try {
    let d;
    if (scan) {
      const r = await api(`/api/runs/${rid}/checkpoints/scan`, { method: 'POST' });
      d = r.view || r;
    } else {
      d = await api(`/api/runs/${rid}/checkpoints?refresh=1`, { noCache: true });
      // 当前 run 没有检查点（比如正在跑的新 run）时，回退到最近一个有检查点的正式 run，
      // 并在标题里写清来自哪个 run，避免让人以为「这次一个权重都没存」。
      if (!((d || {}).items || []).length) {
        for (const r of (EXP.runs || [])) {
          if (r.status !== 'finished' || r.id === rid) continue;
          const d2 = await api(`/api/runs/${r.id}/checkpoints?refresh=1`, { noCache: true });
          if (((d2 || {}).items || []).length) { d = d2; d.fallback_run = r.id; break; }
        }
      }
    }
    renderCheckpoints(d, rid);
  } catch (e) {
    box.innerHTML = `<div class="tiny err">${esc(e.message)}</div>`;
  }
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + ' GB';
  if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(0) + ' KB';
  return n + ' B';
}

function renderCheckpoints(d, rid) {
  const box = $('ckpt-list');
  if (!box) return;
  const items = (d && d.items) || [];
  if (!items.length) {
    box.innerHTML = `<div class="tiny faint">${esc((d && d.note) || '没有识别出的检查点。')}</div>`;
    return;
  }
  const roleBadge = it => it.role === 'best' ? '<span class="badge ok">best</span>'
    : it.role === 'last' ? '<span class="badge run">last</span>'
    : it.role === 'regular' ? '<span class="badge idle">regular</span>' : '';
  const fromRun = d.fallback_run ? `<div class="tiny faint">来自 run #${d.fallback_run}（当前 run 还没有检查点）</div>` : '';
  let html = fromRun + '<table class="ds-table"><thead><tr><th>权重</th><th>step / epoch</th><th>指标</th>'
    + '<th>大小</th><th>标签</th><th>来源</th><th>操作</th></tr></thead><tbody>';
  items.forEach(it => {
    const metric = it.metric_name ? `${esc(it.metric_name)}=${esc(it.metric_value)}` : '<span class="faint">未关联</span>';
    const stepTxt = [it.step != null ? 'step ' + esc(it.step) : '', it.epoch != null ? 'epoch ' + esc(it.epoch) : '']
      .filter(Boolean).join(' · ') || '<span class="faint">待确认</span>';
    const stale = it.stale ? ' <span class="badge err" title="远端文件不存在或大小变化">已失效</span>' : '';
    html += `<tr>
      <td class="tiny"><b>${esc(it.name)}</b>${stale}<div class="tiny faint mono">${esc(it.path)}</div></td>
      <td class="tiny">${stepTxt}</td>
      <td class="tiny">${metric}</td>
      <td class="tiny">${fmtBytes(it.size)}</td>
      <td class="tiny">${roleBadge(it) || '—'}</td>
      <td class="tiny faint">${esc(it.source || 'name')}</td>
      <td class="tiny">
        ${PERM.can_write ? `<button class="btn ghost sm" data-ckpt-role="best" data-id="${it.id}">best</button>
        <button class="btn ghost sm" data-ckpt-role="last" data-id="${it.id}">last</button>
        <button class="btn ghost sm" data-ckpt-role="" data-id="${it.id}">取消</button>` : ''}
        ${PERM.can_write && it.step == null ? `<button class="btn ghost sm" data-ckpt-edit="${it.id}">补 step</button>` : ''}
        <a class="btn ghost sm" href="/api/checkpoints/${it.id}/model-card" target="_blank" rel="noopener">模型卡</a>
        ${it.artifact_id ? `<a class="btn ghost sm" href="/api/artifacts/${it.artifact_id}/download">下载</a>` : ''}
        ${PERM.can_run && !it.stale ? `<button class="btn ghost sm" data-ckpt-resume="${it.id}">评估 / 续跑</button>` : ''}
      </td></tr>`;
  });
  html += '</tbody></table>';
  html += `<div class="tiny faint" style="margin-top:6px">识别不出的留在「待确认」，可手动补 step / 标签；标签是规则或人工标记，不构成统计结论。</div>`;
  box.innerHTML = html;
  box.querySelectorAll('[data-ckpt-role]').forEach(b => b.onclick = async () => {
    try {
      await api(`/api/checkpoints/${b.dataset.id}/role`, {
        method: 'POST', body: { role: b.dataset.ckptRole }
      });
      toast('已更新标签');
      loadCheckpoints(false);
    } catch (e) { toast(e.message, true); }
  });
  box.querySelectorAll('[data-ckpt-edit]').forEach(b => b.onclick = async () => {
    const cur = box.querySelector(`[data-ckpt-edit="${b.dataset.ckptEdit}"]`).closest('tr')
      .querySelector('td').querySelector('b').textContent;
    const step = window.prompt(`给「${cur}」补训练 step（只填数字；不确定就取消）`, '');
    if (step === null) return;
    try {
      await api(`/api/checkpoints/${b.dataset.ckptEdit}/update`, {
        method: 'POST', body: { step: step }
      });
      toast('已补 step');
      loadCheckpoints(false);
    } catch (e) { toast(e.message, true); }
  });
  box.querySelectorAll('[data-ckpt-resume]').forEach(b => b.onclick = async () => {
    try {
      const r = await api(`/api/checkpoints/${b.dataset.ckptResume}/resume-plan`);
      if (r.checkpoint && r.checkpoint.stale) return toast('这个权重在远端已不存在，不能续跑', true);
      S.forceResume = r.resume_ckpt;
      S.forceDatasets = r.dataset_ids || [];
      toast('已预填检查点与数据版本，点「运行实验」确认启动');
      document.getElementById('btn-run').focus();
    } catch (e) { toast(e.message, true); }
  });
}

/* ---------------- H3：开跑前试跑 ---------------- */
async function doSmoke() {
  if (S.dirty) { try { await saveCode(true); } catch (e) { return; } }
  const hid = await pickHost();
  if (!hid) return;
  const btn = $('btn-smoke');
  if (btn) { btn.disabled = true; btn.textContent = '试跑中…'; }
  S.staticSmoke = null;
  try {
    const r = await api(`/api/experiments/${EXP_ID}/run`, {
      method: 'POST',
      body: { host_id: hid, dataset_ids: selectedDatasetIds(),
              queue: !!(document.getElementById('run-queue-toggle') || {}).checked,
              priority: Number(($('run-priority') || {}).value || 0),
              purpose: 'smoke' }
    });
    if (r.queued) {
      toast(`并发已满，试跑已排队：第 ${r.position} 位`);
      loadRunQueue();
      return;
    }
    if (r.static_only) {
      S.staticSmoke = r.smoke || {};
      renderSmoke(S.staticSmoke, null);
      toast(r.ok ? '这段代码不支持试跑契约，只做了静态检查（未实际启动）'
                 : '静态检查发现阻塞项，先修代码', !r.ok);
      return;
    }
    S.run = { id: r.run_id, status: 'uploading', purpose: 'smoke',
              started_at: Date.now() / 1000 };
    renderSmokeRunning(S.run);
    toast('已开始试跑：只验证能启动，不验证效果（最长 10 分钟）');
  } catch (e) {
    toast(e.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '先试跑'; }
  }
}

async function loadSmokePanel(runId) {
  try {
    const info = await api(`/api/experiments/${EXP_ID}/smoke`, { fresh: true });
    let result = null, run = info.run || null;
    if (runId) {
      const d = await api(`/api/runs/${runId}/smoke`, { fresh: true });
      result = d.result || null;
      run = { id: runId, status: d.status, purpose: d.purpose, smoke_json: '' };
    } else if (run && run.smoke_json) {
      try { result = JSON.parse(run.smoke_json); } catch (e) { result = null; }
    }
    if (run && ['pending', 'uploading', 'setup', 'running'].includes(run.status)) {
      renderSmokeRunning(run);
      return;
    }
    renderSmoke(result, run, info);
  } catch (e) { /* 试跑面板是增强信息，取不到不打扰 */ }
}

function renderSmokeRunning(run) {
  const box = $('smoke-card'), body = $('smoke-body'), badge = $('smoke-badge');
  if (!box || !body) return;
  box.style.display = '';
  if (badge) badge.innerHTML = '<span class="badge run">试跑中</span>';
  body.innerHTML = `<div class="tiny">run #${esc(run.id)} · 正在试跑：只验证能启动、第一个 batch 能过，不验证效果。</div>
    <div class="tiny faint" style="margin-top:6px">最长 10 分钟；试跑结果不进指标表、不进统计 / 对比 / 报告。</div>`;
}

function smokeItemsHtml(items) {
  if (!items || !items.length) return '';
  return `<ul class="tight" style="margin:6px 0 0 16px;padding:0">${items.map(i => {
    const cls = i.status === 'fail' ? 'err' : i.status === 'warn' ? 'warn' : 'ok';
    return `<li class="tiny"><span class="badge ${cls}">${esc(i.status)}</span>
      <b>${esc(i.label || i.key)}</b> ${esc(i.detail || '')}
      ${i.fix ? `<span class="faint">→ ${esc(i.fix)}</span>` : ''}</li>`;
  }).join('')}</ul>`;
}

function renderSmoke(result, run, info) {
  const box = $('smoke-card'), body = $('smoke-body'), badge = $('smoke-badge');
  if (!box || !body) return;
  const staticOnly = result && result.mode === 'static';
  if (!result && !(info && (info.supports || (info.run && info.run.id)))) {
    box.style.display = 'none';
    return;
  }
  box.style.display = '';
  const ok = !!(result && result.ok);
  const cls = staticOnly ? 'idle' : (ok ? 'ok' : 'err');
  const label = staticOnly ? (ok ? '仅静态检查 · 未见阻塞' : '仅静态检查 · 有阻塞')
                           : (ok ? '试跑通过' : '试跑失败');
  if (badge) badge.innerHTML = `<span class="badge ${cls}">${esc(label)}</span>`;
  let html = '';
  if (!result) {
    html = `<div class="tiny faint">还没有试跑记录。生成代码支持试跑契约时会先用 1–2 步验证能启动。</div>`;
  } else if (staticOnly) {
    html = `<div class="tiny">仅静态检查，未实际启动：语法、入口与（可选的）依赖 / 数据路径。
      它不能证明第一个 batch 能跑通。</div>` + smokeItemsHtml(result.items);
  } else {
    const mins = Math.max(0, Math.round((result.duration_sec || 0) / 60));
    html = `<div class="tiny">${ok ? '试跑通过' : '试跑失败'}${result.duration_sec ? ` · 用时 ${mins} 分钟` : ''}
      · run #${esc((run || {}).id || '')}</div>
      <div class="tiny faint">只验证能启动、第一个 batch 能过，不验证效果；结果不进指标 / 统计 / 对比 / 报告。</div>`;
    if (!ok && result.reason) {
      html += `<div class="tiny err" style="margin-top:8px">${esc(result.reason)}</div>`;
    }
    if (!ok && result.traceback_tail && result.traceback_tail.length) {
      html += `<pre class="tiny mono" style="margin-top:8px;max-height:180px;overflow:auto">${esc(result.traceback_tail.join('\n'))}</pre>`;
    }
    if (!ok && result.log_tail && result.log_tail.length) {
      html += `<details style="margin-top:8px"><summary class="tiny faint">最后 ${result.log_tail.length} 行日志</summary>
        <pre class="tiny mono" style="max-height:220px;overflow:auto">${esc(result.log_tail.join('\n'))}</pre></details>`;
    }
    if (result.metrics && Object.keys(result.metrics).length) {
      html += `<div class="tiny faint" style="margin-top:8px">试跑指标（仅展示，不入库）：` +
        Object.entries(result.metrics).map(([k, v]) => `${esc(k)}=${esc(v)}`).join(' · ') + '</div>';
    }
  }
  const actions = [];
  if (PERM.can_run && result && (ok || staticOnly && ok)) {
    actions.push('<button class="btn sm" data-smoke-act="full">按原配置正式运行</button>');
  }
  if (!ok && run && run.id && PERM.can_write) {
    actions.push('<button class="btn ghost sm" data-smoke-act="repair">让卡卡修</button>');
  }
  if (PERM.can_write && info && !info.supports) {
    actions.push('<span class="tiny faint">这段代码没有写 REKIT_SMOKE 分支，只能做静态检查；重新生成代码可带上试跑契约。</span>');
  }
  if (actions.length) html += `<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">${actions.join('')}</div>`;
  body.innerHTML = html;
  const full = body.querySelector('[data-smoke-act="full"]');
  if (full) full.onclick = () => doRun();
  const repair = body.querySelector('[data-smoke-act="repair"]');
  if (repair) repair.onclick = () => {
    if (run && run.id) S.run = { ...(S.run || {}), id: run.id };
    doRepair(false);
  };
}

/* ---------------- H4：运行进度预测 ---------------- */
let etaTimer = null;

function fmtDur(sec) {
  sec = Math.max(0, Math.round(Number(sec) || 0));
  const h = Math.floor(sec / 3600), m = Math.round((sec % 3600) / 60);
  if (h) return `${h}h${String(m).padStart(2, '0')}m`;
  return `${m}min`;
}

function fmtClock(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} `
    + `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function safeEtaPoll() {
  const box = document.getElementById('eta-line');
  if (!box) return;
  const running = S.run && ['pending', 'uploading', 'setup', 'running'].includes(S.run.status)
    && (S.run.purpose || 'full') !== 'smoke';
  if (!running) {
    if (etaTimer) { clearInterval(etaTimer); etaTimer = null; }
    if (S.run && S.run.status === 'finished' && S.lastEta) renderEtaLine(S.lastEta, true);
    else { box.style.display = 'none'; }
    return;
  }
  if (!etaTimer) {
    loadEta();
    etaTimer = setInterval(loadEta, 30000);
  }
}

async function loadEta() {
  if (!S.run || !S.run.id) return;
  try {
    const d = await api(`/api/runs/${S.run.id}/eta`, { noCache: true });
    if (d && d.eta) { S.lastEta = d.eta; renderEtaLine(d.eta, false); }
  } catch (e) { /* ETA 是附加信息，失败不打扰 */ }
}

function renderEtaLine(eta, done) {
  const box = document.getElementById('eta-line');
  if (!box) return;
  if (!eta) { box.style.display = 'none'; return; }
  const conf = { high: '高', medium: '中', low: '低' }[eta.confidence] || '低';
  let text = `已跑 ${fmtDur(eta.elapsed_sec || 0)}`;
  if (eta.remaining_p50_sec != null) {
    text += ` · 预计还需 ${fmtDur(eta.remaining_p50_sec)}–${fmtDur(eta.remaining_p90_sec)}`
      + ` · 预计 ${fmtClock(eta.finish_at_p50)}–${fmtClock(eta.finish_at_p90)} 完成`;
    if (eta.billable) {
      text += ` · 预计花费 ¥${Number(eta.cost_p50 || 0).toFixed(1)}–${Number(eta.cost_p90 || 0).toFixed(1)}`;
    }
  } else {
    text += ' · 还没有足够进度数据';
  }
  box.style.display = '';
  box.innerHTML = `<span class="tiny">${esc(text)}</span>
    <span class="badge ${eta.confidence === 'high' ? 'ok' : eta.confidence === 'medium' ? 'run' : 'idle'}"
          title="${esc(eta.basis || '')}">置信度 ${conf}</span>
    <span class="tiny faint">${esc(eta.basis || '')}</span>`;
}

/* ---------------- SSE：退避重连 + 后台暂停 + 手动重连（T33） ---------------- */
let sseTimer = null;          // 1s 计时器：只负责刷新「已断开 N 秒」提示
let sseRetryTimer = null;     // 退避重连的 setTimeout
let sseBackoff = 1000;        // 当前退避间隔：1s → 2s → 4s → 8s → 30s 封顶
let ssePausedHidden = false;  // 是否因标签页隐藏而主动断开
const SSE_BACKOFF_MAX = 30000;

function stopSSETimers() {
  if (sseTimer) { clearInterval(sseTimer); sseTimer = null; }
  if (sseRetryTimer) { clearTimeout(sseRetryTimer); sseRetryTimer = null; }
}
function terminalStatus() {
  return ['done', 'finished', 'failed', 'stopped', 'lost'].includes(EXP && EXP.status);
}
function setSSEState(state, text) {
  const badge = document.getElementById('sse-state');
  const banner = document.getElementById('sse-banner');
  const bannerText = document.getElementById('sse-banner-text');
  const viewLog = document.getElementById('sse-view-log');
  const hardReload = document.getElementById('sse-hard-reload');
  if (badge) {
    const defaults = { ok: '已连接', idle: '已结束', off: '重连中', err: '连接失败' };
    badge.textContent = text || defaults[state] || '未知';
    badge.className = 'sse-state ' + state;
  }
  if (banner) banner.style.display = state === 'ok' || state === 'idle' ? 'none' : '';
  if (bannerText && (state === 'off' || state === 'err')) bannerText.textContent = text || '实时连接已断开，正在重连…';
  if (viewLog) viewLog.style.display = state === 'err' ? '' : 'none';
  if (hardReload) hardReload.style.display = state === 'err' ? '' : 'none';
}
function connectSSE() {
  stopSSETimers();
  if (S.es) { try { S.es.close(); } catch (e) { /* noop */ } S.es = null; }
  // 断线重连时带上游标，服务端从事件日志补发断线期间的内容
  const qs = S.lastEventId ? `?last_id=${encodeURIComponent(S.lastEventId)}` : '';
  const es = new EventSource(`/api/experiments/${EXP_ID}/stream${qs}`);
  S.es = es;
  es.onopen = () => {
    sseBackoff = 1000;
    S.reconnectFailures = 0;
    stopSSETimers();
    setSSEState(terminalStatus() ? 'idle' : 'ok');
    loadMetrics().catch(e => console.warn('[metrics] 加载失败', e && e.message));
  };
  // U10：重连补齐提示——补发是静默的，用户会以为日志没动
  es.addEventListener('replay', ev => {
    let n = 0;
    try { n = Number(JSON.parse(ev.data).count) || 0; } catch (e) { /* 忽略坏帧 */ }
    if (n > 0) {
      pushLog(`· 已补齐断线期间的 ${n} 条事件`, 'sys');
      toast(`已补齐断线期间的 ${n} 条事件`);
    }
  });
  es.onmessage = ev => {
    if (ev.lastEventId) {
      S.lastEventId = ev.lastEventId;
      if (S.seenEventIds.has(ev.lastEventId)) return;
      S.seenEventIds.add(ev.lastEventId);
      if (S.seenEventIds.size > 5000) S.seenEventIds.delete(S.seenEventIds.values().next().value);
    }
    let d;
    try { d = JSON.parse(ev.data); } catch { return; }
    handle(d);
  };
  es.onerror = () => {
    // 先关掉这条连接：EventSource 自带的固定间隔重连不受控，改由下面自己排期
    try { es.close(); } catch (e) { /* noop */ }
    if (S.es === es) S.es = null;
    if (terminalStatus()) { setSSEState('idle'); return; }
    if (document.hidden) {
      ssePausedHidden = true;
      setSSEState('off', '标签页在后台，已暂停实时连接');
      return;
    }
    S.reconnectFailures++;
    if (S.reconnectFailures > 20) {
      stopSSETimers();
      setSSEState('err', `实时连接失败（已重试 ${S.reconnectFailures} 次），请检查服务或刷新页面`);
      return;
    }
    const wait = sseBackoff;
    sseBackoff = Math.min(sseBackoff * 2, SSE_BACKOFF_MAX);
    const downAt = Date.now();
    if (sseTimer) clearInterval(sseTimer);
    setSSEState('off', `实时连接已断开，${Math.round(wait / 1000)} 秒后重试（第 ${S.reconnectFailures} 次）`);
    sseTimer = setInterval(() => {
      const sec = Math.floor((Date.now() - downAt) / 1000);
      setSSEState('off', `实时连接已断开 ${sec} 秒，正在重连…（第 ${S.reconnectFailures} 次）`);
    }, 1000);
    sseRetryTimer = setTimeout(connectSSE, wait);
  };
  S.reconnect = () => {
    stopSSETimers();
    sseBackoff = 1000;
    S.reconnectFailures = 0;
    connectSSE();
    toast('正在重新连接…');
  };
}

/* 标签页隐藏时主动断开（服务端 sse_subscribers 随之回落），可见后按游标续传 */
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (!S.es) return;
    try { S.es.close(); } catch (e) { /* noop */ }
    S.es = null;
    stopSSETimers();
    ssePausedHidden = true;
    if (!terminalStatus()) setSSEState('off', '标签页在后台，已暂停实时连接');
  } else if (ssePausedHidden) {
    ssePausedHidden = false;
    sseBackoff = 1000;
    S.reconnectFailures = 0;
    connectSSE();
    // U10：回来时 run 可能已经结束，等补齐事件后拉一次全量，避免停在旧状态
    const wasRunning = !terminalStatus();
    setTimeout(() => { if (wasRunning) reload(); }, 1800);
  }
});

function handle(d) {
  switch (d.type) {
    case 'log':
      pushLog(d.line);
      break;
    case 'note':
      pushLog('· ' + d.message, d.level === 'error' ? 'err' : d.level === 'warn' ? 'warn' : 'sys');
      // 生成方案 / 代码时把后台真实阶段写进进度条，不让用户对着猜出来的阶段干等
      if (S.jobKind) updateJobNote(d.message);
      if (d.level === 'error') toast(d.message, true);
      break;
    case 'metric':
      addMetric(d.name, d.value, d.step);
      break;
    case 'gpu':
      renderGpu(d.gpus);
      break;
    case 'status':
      applyRunStatus(d);
      setStatus(d.status);
      renderKaka();
      document.dispatchEvent(new CustomEvent('kaka:alert'));
      break;
    case 'summary':
      EXP.summary = d.data;
      renderSummary();
      loadMetrics();
      renderKaka();
      document.dispatchEvent(new CustomEvent('kaka:alert'));
      break;
    case 'job':
      onJob(d);
      break;
  }
}

/* T10：status 事件优先就地更新，只有「首次见到该 run」或「失败/失联需诊断」才回源拉取 */
function applyRunStatus(d) {
  const rid = d.run_id;
  const st = d.run_status || d.status;
  const terminalBad = st === 'failed' || st === 'lost';
  if (rid && S.run && S.run.id === rid) {
    S.run.status = st;
    if (d.finished_at) S.run.finished_at = d.finished_at;
    if (d.exit_code != null) S.run.exit_code = d.exit_code;
    renderRun(S.run);
    if ((S.run.purpose || 'full') === 'smoke') {
      // H3：试跑收尾后把 smoke_json 拉回来画结论卡
      if (['finished', 'failed', 'stopped', 'lost'].includes(st)) {
        setTimeout(() => loadSmokePanel(rid), 600);
      } else {
        renderSmokeRunning(S.run);
      }
    }
  }
  if (rid && (!S.run || S.run.id !== rid || terminalBad)) loadRunInfo(rid);
}

async function loadRunInfo(runId) {
  try {
    const runs = await api(`/api/experiments/${EXP_ID}/runs`);
    const r = runs.find(x => x.id === runId);
    if (r) { renderRun(r); }
  } catch { }
}

/* 长任务过程反馈：阶段进度 + 已耗时，完成后自动收起 */
let jobTimer = null;
let jobButtons = [];

/* 后台任务真实阶段：SSE note 一到达就替换掉按时间猜的占位文案 */
function updateJobNote(message) {
  const note = document.getElementById('job-note');
  const fill = document.getElementById('job-fill');
  if (!note || !message) return;
  S.jobRealNote = true;
  S.jobNotes = (S.jobNotes || 0) + 1;
  note.textContent = message;
  if (fill) fill.style.width = Math.min(92, 12 + S.jobNotes * 6) + '%';
}
function startJob(kind) {
  const box = document.getElementById('job-progress');
  if (!box) return;
  if (box.style.display !== 'none' && box.dataset.kind === kind) return;
  box.dataset.kind = kind;
  box.style.display = '';
  S.jobKind = kind;
  S.jobRealNote = false;
  S.jobNotes = 0;
  const titles = { plan: '正在生成实验方案', code: '正在生成实验代码', repair: '正在按报错修复代码', run: '正在部署并启动实验' };
  const stages = kind === 'run'
    ? ['正在准备运行环境…', '正在上传代码与依赖…', '正在启动远程进程…', '等待首批日志…']
    : kind === 'repair'
      ? ['正在读取失败日志与诊断…', 'AI 正在定位并改写代码…', '正在校验并准备重跑…']
      : ['正在读取实验上下文…', '模型正在生成内容…', '正在整理并校验结果…'];
  const busyIds = { plan: ['btn-plan', 'btn-replan'], code: ['btn-code', 'btn-recode'], repair: ['btn-ai-repair', 'btn-ai-repair-only'], run: ['btn-run'] };
  jobButtons = (busyIds[kind] || []).map(id => document.getElementById(id)).filter(Boolean);
  jobButtons.forEach(btn => btn.setAttribute('aria-busy', 'true'));
  const title = document.getElementById('job-title');
  const note = document.getElementById('job-note');
  const elapsed = document.getElementById('job-elapsed');
  const fill = document.getElementById('job-fill');
  const viewLog = document.getElementById('job-view-log');
  if (viewLog) viewLog.style.display = kind === 'run' ? '' : 'none';
  if (title) title.textContent = titles[kind] || '正在处理…';
  let stage = 0;
  if (note) note.textContent = stages[0];
  if (fill) fill.style.width = '12%';
  const t0 = Date.now();
  if (jobTimer) clearInterval(jobTimer);

  jobTimer = setInterval(() => {
    const sec = (Date.now() - t0) / 1000;
    if (elapsed) elapsed.textContent = fmtDuration(sec);
    // 有真实阶段后只让计时器推进进度条，不再改文案
    if (!S.jobRealNote) {
      const next = Math.min(stages.length - 1, Math.floor(sec / 8));
      if (next !== stage) { stage = next; if (note) note.textContent = stages[stage]; }
      if (fill) fill.style.width = Math.min(86, 12 + Math.floor(sec / 1.5)) + '%';
    }
  }, 1000);
}
function finishJob() {
  if (jobTimer) { clearInterval(jobTimer); jobTimer = null; }
  S.jobKind = '';
  S.jobRealNote = false;
  jobButtons.forEach(btn => btn.removeAttribute('aria-busy'));
  jobButtons = [];
  const box = document.getElementById('job-progress');
  if (box) { box.style.display = 'none'; delete box.dataset.kind; }
  const viewLog = document.getElementById('job-view-log');
  if (viewLog) viewLog.style.display = 'none';
}
function onJob(d) {
  const map = { plan: ['btn-plan', '生成方案', 'btn-replan', '重新生成方案'],
                code: ['btn-code', '生成代码', 'btn-recode', '重新生成代码'],
                repair: ['btn-ai-repair', 'AI 修复并重跑', 'btn-ai-repair-only', '只修复代码'],
                run: ['btn-run', '运行实验'] };
  const m = map[d.kind];
  if (!m) return;
  const b0 = $(m[0]);
  const b2 = m[2] ? $(m[2]) : null;
  if (d.state === 'started') {
    if (b0) {
      b0.disabled = true;
      b0.textContent = d.kind === 'plan' ? '生成中…' : d.kind === 'code' ? '编写中…'
        : d.kind === 'repair' ? '修复中…' : '部署中…';
    }
    if (b2) b2.disabled = true;
    startJob(d.kind);
  } else if (d.state === 'done') {
    if (b0) { b0.disabled = false; b0.textContent = m[1]; }
    if (b2) { b2.disabled = false; b2.textContent = m[3]; }
    finishJob();
    // 代码终于写出来了：之前的失败提示可以收掉；方案重做成功同理
    if (d.kind === 'code' || d.kind === 'plan' || d.kind === 'repair') S.lastCodeError = '';
    reload();
    if (d.kind === 'repair') toast({ message: 'AI 已修复代码', type: 'success' });
    else if (d.kind !== 'run') toast({ message: d.kind === 'plan' ? '方案已生成' : '代码已生成', type: 'success' });
  } else if (d.state === 'error') {
    if (b0) { b0.disabled = false; b0.textContent = m[1]; }
    if (b2) { b2.disabled = false; b2.textContent = m[3]; }
    finishJob();
    // 代码写不出来时留着报错原文，方案卡里就能一键「按报错补全方案」；
    // 方案区默认是折叠的，顺手展开并滚过去，别让用户找不到那个按钮
    if (d.kind === 'code') {
      S.lastCodeError = d.error || '';
      setWorkOpen('plan', true);
      const card = document.getElementById('sec-plan');
      if (card) card.scrollIntoView({ behavior: scrollAnim(), block: 'start' });
      toast('代码没生成出来，已打开实验方案——可以按报错补全后再试', true);
    } else {
      toast(d.error || '任务失败', true);
    }
    reload();
  }
}

/* ---------------- 动作 ---------------- */
async function doPlan(feedback, codeError) {
  $('btn-plan').disabled = true;
  startJob('plan');
  try {
    await api(`/api/experiments/${EXP_ID}/plan`,
      { method: 'POST', body: { feedback: feedback || '', code_error: codeError || '' } });
  } catch (e) { finishJob(); toast(e.message, true); $('btn-plan').disabled = false; }
}

async function doCode(feedback) {
  cancelAutoSave();   // 生成 / 重写代码时取消待执行的自动保存
  $('btn-code').disabled = true;
  startJob('code');
  try {
    await api(`/api/experiments/${EXP_ID}/code`,
      { method: 'POST', body: { feedback: feedback || '' } });
  } catch (e) { finishJob(); toast(e.message, true); $('btn-code').disabled = false; }
}

/* 实验创建时选的执行位置：本机 或 某台服务器；临时切换记在 S.hostOverride */
function expTargetHostId() {
  const target = String(EXP.exec_target || 'ssh');
  if (target === 'local') {
    const local = HOSTS.find(h => (h.kind || 'ssh') === 'local');
    return local ? local.id : 0;
  }
  const hid = Number(EXP.default_host_id || 0);
  return (hid && HOSTS.some(h => h.id === hid)) ? hid : 0;
}

function currentRunHost() {
  const hid = S.hostOverride || expTargetHostId();
  return HOSTS.find(h => h.id === hid) || null;
}

function renderExecTarget() {
  const el = $('btn-exec-target');
  if (!el) return;
  const host = currentRunHost();
  const isLocal = !host || (host.kind || 'ssh') === 'local';
  el.textContent = isLocal ? '跑在本机' : `跑在 ${host.name}`;
  el.title = isLocal
    ? '这次运行在部署本应用的机器上执行，不连 SSH；点击可临时切到服务器'
    : `这次运行落在 ${host.name}（${host.username}@${host.host}）；点击可临时切换`;
}

function pickHost(force) {
  return new Promise(resolve => {
    if (!HOSTS.length) { toast('请先到「服务器」页添加一台服务器', true); resolve(null); return; }
    // 实验已定执行位置时不再每次弹窗；force=true 是用户主动点徽标要改
    if (!force) {
      const preset = S.hostOverride || expTargetHostId();
      if (preset) { resolve(preset); return; }
    }
    if (HOSTS.length === 1) { resolve(HOSTS[0].id); return; }
    const m = document.createElement('div');
    m.style.cssText = 'position:fixed;inset:0;background:#00000030;display:flex;align-items:center;justify-content:center;z-index:200';
    m.innerHTML = `<div class="card" style="width:380px;overflow:hidden">
      <div class="sec-head"><div class="sec-title">选择运行服务器</div></div>
      <div>${HOSTS.map(h => `<div class="host-card" data-id="${h.id}" style="cursor:pointer">
        <div class="h-main"><b>${esc(h.name)}</b><small>${
          (h.kind || 'ssh') === 'local' ? '本机直接执行，不用 SSH'
                                        : esc(h.username) + '@' + esc(h.host)}</small></div>
        ${(h.kind || 'ssh') === 'local' ? '<span class="badge">本机</span>'
          : (h.gpu ? '<span class="badge ok">GPU</span>' : '')}
      </div>`).join('')}</div>
      <div style="padding:12px 18px;border-top:1px solid var(--border);text-align:right">
        <button class="btn sm" id="m-cancel">取消</button>
      </div></div>`;
    document.body.appendChild(m);
    const done = v => { m.remove(); resolve(v); };
    m.querySelectorAll('.host-card').forEach(el => el.onclick = () => done(Number(el.dataset.id)));
    m.querySelector('#m-cancel').onclick = () => done(null);
    m.onclick = e => { if (e.target === m) done(null); };
  });
}

/* F22/U5：运行队列 —— 本项目正在跑 + 排队 + 预算挂起 */
const QUEUE_STATES = {
  running: { label: '运行中', cls: 'ok' },
  queued: { label: '排队中', cls: 'run' },
  blocked_budget: { label: '预算暂停', cls: 'warn' },
};

function queueBudgetHtml(b, canManage) {
  if (!b || !b.enabled) return '';
  const budget = Number(b.budget || 0);
  const settled = Number(b.actual || 0);
  const reserved = Number(b.reserved || 0);
  const used = Number(b.used || 0);
  const ratio = budget > 0 ? Math.min(100, (used / budget) * 100) : 0;
  const over = budget > 0 && used >= budget;
  const resume = canManage && Number(b.blocked || 0) > 0
    ? `<button type="button" class="btn sm quiet" id="queue-resume">恢复挂起 ${b.blocked} 项</button>` : '';
  return `<div class="queue-budget${over ? ' over' : ''}">
    <div class="tiny">已结算 <b>${settled.toFixed(2)}</b> · 预扣中 <b>${reserved.toFixed(2)}</b> · 月上限 <b>${budget.toFixed(2)}</b>${resume}</div>
    <div class="queue-budget-bar"><i style="width:${ratio}%"></i></div>
    ${over ? '<div class="tiny queue-budget-warn">本月预算已用尽：新任务会挂起，已在跑的不受影响。</div>' : ''}
  </div>`;
}

async function loadRunQueue() {
  const box = $('run-queue');
  if (!box) return;
  const pid = Number(EXP.project_id || 0);
  const canManage = String(window.__EXP_ROLE__ || '') === 'owner';
  let budget = null, d = { items: [] };
  try { if (pid) budget = await api(`/api/projects/${pid}/budget`); } catch (_) { /* 预算读不到不影响队列 */ }
  try { d = await api('/api/run-queue' + (pid ? `?project_id=${pid}` : '')); } catch (_) { return; }
  const items = d.items || [];
  const rows = items.map(it => {
    const meta = QUEUE_STATES[it.state] || { label: it.state, cls: '' };
    const pos = it.state === 'queued' ? ` · 第 ${it.position} 位` : '';
    const prio = Number(it.priority || 0);
    const prioText = prio > 0 ? '高优先级' : (prio < 0 ? '低优先级' : '');
    const why = it.state === 'blocked_budget'
      ? `<div class="tiny faint">${esc(it.error || '本月预算已用尽，等待恢复')}</div>` : '';
    const cancel = it.state === 'queued'
      ? `<button class="btn sm quiet" onclick="cancelQueuedRun(${it.id})">取消</button>` : '';
    let etaText = '';
    if (it.eta) {
      if (it.state === 'queued' && it.eta.start_at) {
        etaText = `<div class="tiny faint">预计 ${fmtClock(it.eta.start_at)} 之后开始（按当前运行估算，不保证）</div>`;
      } else if (it.state === 'running' && it.eta.remaining_sec != null) {
        etaText = `<div class="tiny faint">预计还需 ${fmtDur(it.eta.remaining_sec)} · ${fmtClock(it.eta.finish_at_p50)} 完成</div>`;
      }
    }
    return `<div class="run-queue-item">
      <span class="badge ${meta.cls}">${meta.label}</span>
      <span class="mono tiny">#${it.experiment_id}</span> ${esc(it.exp_title || '')}
      <span class="tiny faint">${esc(it.username || '')}${it.host_name ? ' · ' + esc(it.host_name) : ''}${pos}${prioText ? ' · ' + prioText : ''}</span>
      ${it.state === 'queued' && it.wait_reason ? `<div class="tiny faint">${esc(it.wait_reason)}</div>` : ''}
      ${etaText}${why}${cancel}</div>`;
  }).join('');
  // 空队列也不隐藏：预算条需要有个地方被看见
  box.style.display = '';
  box.innerHTML = `<div class="tiny faint" style="margin-bottom:4px">并发上限 ${d.max_active || 0} · 当前运行 ${d.active || 0}${d.max_per_project ? ' · 单项目上限 ' + d.max_per_project : ''}</div>
    ${rows || '<div class="tiny faint" style="padding:4px 2px">暂无排队任务</div>'}
    ${queueBudgetHtml(budget, canManage)}`;
  const rb = $('queue-resume');
  if (rb) rb.onclick = () => resumeBlockedRuns(pid);
}

async function resumeBlockedRuns(pid) {
  if (!pid) return;
  if (!window.confirm('把因预算挂起的任务放回队列（不会立即启动，等队列巡检接手）。继续？')) return;
  try {
    const r = await api('/api/run-queue/resume', { method: 'POST', body: { project_id: pid } });
    toast(`已恢复 ${r.resumed || 0} 个排队任务`);
    loadRunQueue();
  } catch (e) { toast(e.message, true); }
}

async function cancelQueuedRun(qid) {
  try {
    await api(`/api/run-queue/${qid}/cancel`, { method: 'POST' });
    toast('已从队列移除');
    loadRunQueue();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- U3 提交前可比性预检 ---------------- */

/** 提交前预演一次可比性；失败/超时返回 null（降级放行，不拦人）。 */
async function runPrecheck(opts = {}) {
  const body = { dataset_ids: selectedDatasetIds() };
  if (opts.matrix) body.matrix = opts.matrix;
  try {
    return await Promise.race([
      api(`/api/experiments/${EXP_ID}/precheck`, { method: 'POST', body }),
      new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 2500)),
    ]);
  } catch (_) {
    return null;
  }
}

function hidePrecheck() {
  const box = $('precheck-box');
  if (!box) return;
  box.style.display = 'none';
  box.innerHTML = '';
}

/**
 * 渲染预检结果。onProceed=强制提交，onRetry=统一后重新预检。
 * ok 时直接调 onProceed，不打断流程。
 */
function renderPrecheck(res, onProceed, onRetry) {
  const box = $('precheck-box');
  const factors = ((res && res.factors) || []).filter(f => !f.ok);
  if (!box || !factors.length) {
    hidePrecheck();
    return onProceed();
  }
  if (res.level === 'ok') {
    hidePrecheck();
    return onProceed();
  }
  const blocker = res.level === 'blocker';
  const rows = factors.slice(0, 4).map(f => {
    const vals = Object.entries(f.detail || {}).map(([k, v]) => {
      const who = Number(k) < 0 ? '本次' : `#${k}`;
      return `<span class="tiny faint">${who} = ${esc(String(v))}</span>`;
    }).join(' ');
    return `<div class="precheck-row"><b>${esc(f.label)}</b> ${vals}
      <div class="tiny faint">${esc(f.why || '')}</div></div>`;
  }).join('');
  const more = factors.length > 4
    ? `<div class="tiny faint">另有 ${factors.length - 4} 项差异</div>` : '';
  const badge = blocker
    ? '<span class="badge err">会阻断统计</span>'
    : '<span class="badge warn">可跑，需标注</span>';
  const unify = blocker && (res.base_datasets || []).length
    ? '<button class="btn sm" id="precheck-unify">按上次的数据版本提交</button>' : '';
  const proceed = blocker ? '' : '<button class="btn sm" id="precheck-go">仍要提交</button>';
  box.className = 'precheck-box ' + (blocker ? 'blocker' : 'warn');
  box.style.display = '';
  box.innerHTML = `<div class="precheck-head">${badge}
      <b>提交前检查：${blocker ? '与上一次运行不可比' : '与上一次运行有差异'}</b>
      <span class="tiny faint">基线 #${res.base_run_id}${res.pending > 1 ? ` · 本次 ${res.pending} 组` : ''}</span>
      <button class="btn sm quiet precheck-close" type="button" aria-label="关闭">×</button></div>
    ${rows}${more}
    <div class="precheck-actions">${unify}${proceed}
      <button class="btn sm quiet" id="precheck-cancel">取消</button></div>`;
  const close = hidePrecheck;
  const go = $('precheck-go');
  if (go) go.onclick = () => { close(); onProceed(); };
  $('precheck-cancel').onclick = close;
  box.querySelector('.precheck-close').onclick = close;
  const un = $('precheck-unify');
  if (un) un.onclick = () => {
    const ids = (res.base_datasets || []).map(d => Number(d.id));
    const inputs = document.querySelectorAll('#dataset-bind input[type=checkbox]');
    inputs.forEach(el => { el.checked = ids.includes(Number(el.value)); });
    close();
    if ((res.base_datasets_missing || []).length) {
      toast('上次用的数据集已不在项目里，勾选项可能不完整', true);
    }
    onRetry();
  };
}

/** 提交成功后回看：预检提示过的差异是否真的发生了变化 */
function notePrecheckOutcome() {
  const f = ((S.lastPrecheck || {}).factors || []).filter(x => !x.ok);
  if (f.length) setTimeout(() => toast(`提交前提示的 ${f.length} 项差异，跑完后可在对比里确认`), 900);
  S.lastPrecheck = null;
}

async function doRun(forcePrecheck) {
  if (!forcePrecheck) {
    const pc = await runPrecheck({});
    S.lastPrecheck = pc;
    if (pc && pc.level !== 'ok') {
      return renderPrecheck(pc, () => doRun(true), () => doRun());
    }
    hidePrecheck();
  }
  if (S.dirty) { try { await saveCode(true); } catch (e) { return; } }
  const hid = await pickHost();
  if (!hid) return;
  // 跑前成本预估：按该主机历史卡时给区间，只提示不拦截
  try {
    const est = await api(`/api/hosts/${hid}/cost-estimate?experiment_id=${EXP_ID}`);
    if (est && est.samples) {
      const money = est.billable ? `，约 ¥${est.cost_p50}–${est.cost_p90}` : '';
      toast(`按${est.basis}：预计 ${est.hours_p50}–${est.hours_p90} 小时${money}`);
    }
  } catch (_) { /* 预估失败不影响启动 */ }
  // 续跑提示：扫到上次留下的 checkpoint 就问一句，确定=从断点续跑，取消=从头重跑
  let resumeCkpt = S.forceResume || '';
  try {
    if (resumeCkpt) { /* H5：已从检查点面板预填，不再重复询问 */ } else {
    const ck = await api(`/api/experiments/${EXP_ID}/artifacts`);
    const latest = ck && ck.checkpoint && ck.checkpoint.latest;
    if (latest && latest.abs_path) {
      const yes = window.confirm(
        `发现上次训练的断点：${latest.name}\n路径：${latest.abs_path}\n\n` +
        `确定 = 从断点续跑（启动时注入 REKIT_PARAM_RESUME_FROM）\n取消 = 从头重跑`);
      if (yes) resumeCkpt = latest.abs_path;
    }
    }
  } catch (_) { /* 没有产物就正常起跑 */ }
  S.forceResume = '';
  const btn = $('btn-run');
  btn.disabled = true; btn.textContent = '部署中…';
  startJob('run');
  const wantQueue = !!($('run-queue-toggle') && $('run-queue-toggle').checked);
  try {
    const r = await api(`/api/experiments/${EXP_ID}/run`, {
      method: 'POST',
      body: { host_id: hid, dataset_ids: selectedDatasetIds(), queue: wantQueue,
              resume_ckpt: resumeCkpt,
              priority: Number(($('run-priority') || {}).value || 0),
              deadline_at: (($('run-deadline') || {}).value || ''),
              window: (($('run-window-start') || {}).value
                       ? { start: $('run-window-start').value } : null) }
    });
    if (r.queued) {
      // F22：并发满了，已进队列 —— 恢复按钮，等后台有空位自动起跑
      finishJob();
      btn.disabled = false; btn.textContent = '运行实验';
      toast(`并发已满（上限 ${r.max_active}），已排队：第 ${r.position} 位`);
      notePrecheckOutcome();
      loadRunQueue();
      return;
    }
    S.series = {};
    $('logbox').innerHTML = '';
    S.logLines = [];
    S.logCount = 0;
    EXP.run_datasets = r.datasets || [];
    toast('已开始部署，日志会实时出现在右侧');
    notePrecheckOutcome();
    if (r.dataset_changed) {
      setTimeout(() => toast({
        message: '本次绑定的数据版本与上次不同，跨运行对比时请注意口径', type: 'warn'
      }), 600);
    }
    S.run = { id: r.run_id, started_at: Date.now() / 1000, status: 'uploading' };
    setStatus('uploading');
    $('charts').innerHTML = '';
    renderDatasetBind();
    renderRepro();
  } catch (e) {
    finishJob();
    toast(e.message, true);
    btn.disabled = false; btn.textContent = '运行实验';
  }
}

async function doAddNote() {
  const box = $('note-body');
  const body = (box && box.value || '').trim();
  if (!body) return toast('先写点内容再提交', true);
  const btn = $('btn-note');
  btn.disabled = true;
  try {
    await api(`/api/experiments/${EXP_ID}/notes`, {
      method: 'POST',
      body: { body, run_id: (S.run && S.run.id) || null }
    });
    box.value = '';
    EXP.audits = [{ action: '批注', stage: 'note', ts: Date.now() / 1000,
                    detail: { body } }, ...(EXP.audits || [])];
    safeRender(renderAudits);
    toast('批注已记录');
  } catch (e) {
    toast(e.message, true);
  }
  btn.disabled = false;
}

async function doSummarize() {
  const run = S.run;
  if (!run) return toast('还没有运行记录', true);
  $('btn-summarize').disabled = true;
  try {
    const s = await api(`/api/runs/${run.id}/summarize`, { method: 'POST' });
    EXP.summary = s;
    renderSummary();
    toast('已重新总结');
  } catch (e) { toast(e.message, true); }
  $('btn-summarize').disabled = false;
}

function exportReport() {
  if (!EXP.summary) return toast('还没有结论可导出', true);
  window.location.href = `/api/experiments/${EXP_ID}/report.md`;
}

function exportDocx() {
  if (!EXP.summary) return toast('还没有结论可导出', true);
  window.location.href = `/api/experiments/${EXP_ID}/report.docx`;
}

async function exportCloudDoc() {
  if (!EXP.summary) return toast('还没有结论可导出', true);
  const provider = $('cloud-doc-provider').value;
  const btn = $('btn-export-cloud');
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '导出中…';
  try {
    const r = await api(`/api/experiments/${EXP_ID}/export/cloud`, {
      method: 'POST', body: { provider }
    });
    toast('已导出到' + r.label);
    if (r.url) window.open(r.url, '_blank', 'noopener');
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
}

async function swapInnovation() {
  const input = $('innov-file');
  input.value = '';
  input.onchange = async () => {
    const file = input.files && input.files[0];
    if (!file) return;
    if (!await confirmDanger({
      title: '更换创新点文稿', level: 'warn', confirmText: '替换',
      message: `用「${file.name}」的内容替换当前创新点？替换后建议重新生成方案。`,
      consequences: ['当前创新点文本会被覆盖']
    })) return;
    const fd = new FormData();
    fd.append('file', file);
    try {
      // 同 index.js：裸 fetch 必须自带 CSRF token，否则 403「页面已过期」
      const tok = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
      const r = await fetch('/api/extract', {
        method: 'POST',
        headers: tok ? { 'X-CSRF-Token': tok } : {},
        body: fd,
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || '文稿读取失败');
      await api(`/api/experiments/${EXP_ID}/innovation`,
        { method: 'POST', body: { innovation: d.text } });
      EXP.innovation = d.text;
      $('innov-text').textContent = d.text;
      toast('已更换创新点文稿，可重新生成方案');
      await reload();
    } catch (e) { toast(e.message, true); }
  };
  input.click();
}

/* ---------------- baseline 代码（可选，作为改造起点） ---------------- */
async function refreshBaselineCount() {
  if (!$('baseline-count')) return;
  try {
    const d = await api(`/api/experiments/${EXP_ID}/baseline`, { noCache: true });
    const n = d.count || 0;
    $('baseline-count').textContent = n ? ` · ${n}` : '';
    $('btn-baseline-code').title = n
      ? `已带 ${n} 个 baseline 文件，重新生成方案/代码时以它为起点；可继续追加`
      : '上传 baseline 代码（.py/.ipynb/整个项目 zip），生成方案时以它为改造起点';
  } catch (e) { /* 老实验没这个接口时忽略 */ }
}

function pickBaselineCode(kind) {
  const input = kind === 'dir' ? $('baseline-dir') : $('baseline-file');
  _pickBaseline(input);
  if (input) input.click();
}

// 单个 / 多个文件、整个文件夹都走同一条上传路径：相对路径放字段名里
function _pickBaseline(input) {
  if (!input || input.dataset.bound) return;
  input.dataset.bound = '1';
  input.onchange = async () => {
    const files = Array.from(input.files || []);
    input.value = '';
    if (!files.length) return;
    const SKIP = new Set(['.git', '__MACOSX', '__pycache__', '.idea', '.vscode',
      'node_modules', '.venv', 'venv', 'dist', 'build']);
    const OK = /\.(py|ipynb|md|markdown|txt|json|ya?ml|toml|cfg|ini|sh|bash|r|jl|cpp|cc|c|h|hpp|java|js|ts|vue|sql|csv|tsv|zip)$/i;
    const items = [];
    let skipped = 0;
    files.forEach(f => {
      const rel = String(f.webkitRelativePath || f.name || '').replace(/^\.\//, '').replace(/^\/+/, '');
      const parts = rel.split('/').filter(Boolean);
      if (!rel || parts.some(p => SKIP.has(p) || p.startsWith('.')) || !OK.test(rel)) { skipped++; return; }
      items.push({ f, rel });
    });
    if (!items.length) { toast('这些文件里没有可上传的代码', true); return; }
    const fd = new FormData();
    items.forEach(({ f, rel }) => fd.append('file:' + rel, f, f.name));
    const tok = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
    try {
      const r = await fetch(`/api/experiments/${EXP_ID}/baseline`, {
        method: 'POST',
        headers: tok ? { 'X-CSRF-Token': tok } : {},
        body: fd,
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || '上传失败');
      toast(`baseline 已上传 ${d.count} 个文件${skipped ? `（跳过 ${skipped} 个非代码文件）` : ''}`);
      await refreshBaselineCount();
    } catch (e) { toast(e.message, true); }
  };
}

/* ---------------- 初始化 ---------------- */
// 单个渲染模块出错不应中断整页初始化（否则按钮绑定失效、页面停在静态占位）
function safeRender(fn, label) {
  try { fn(); }
  catch (e) { console.error('[render:' + (label || fn.name || '?') + ']', e); }
}

function init() {
  applyPerms();
  // 交互先绑定：任何模块渲染失败都不影响「查看 →」「收起 ↑」等折叠按钮
  setupWorkCards();
  setupPanels();
  setupRunOptions();
  safeRender(() => {
    renderExecTarget();
    const btn = $('btn-exec-target');
    if (btn) btn.onclick = async () => {
      const hid = await pickHost(true);
      if (!hid) return;
      S.hostOverride = hid;
      renderExecTarget();
      const h = currentRunHost();
      toast(h && (h.kind || 'ssh') !== 'local'
        ? `本次运行改到 ${h.name}（只影响这一次）`
        : '本次运行改回本机（只影响这一次）');
    };
  });
  safeRender(renderPlan);
  safeRender(renderCode);
  safeRender(renderSummary);
  safeRender(() => renderRun(S.run));
  safeRender(loadSmokePanel);
  safeRender(renderLineage);
  safeRender(renderMode);
  safeRender(renderHypotheses);
  safeRender(setupHypotheses);
  safeRender(renderCriteria);
  safeRender(renderAudits);
  safeRender(renderUsage);
  safeRender(renderDatasetBind);
  safeRender(renderPlacement);
  safeRender(renderRepro);
  safeRender(renderGuard);
  safeRender(renderEnergy);
  safeRender(renderStatsCompare);
  safeRender(bindPaperKit);
  safeRender(renderAITrust);
  safeRender(() => setStatus(EXP.status));
  safeRender(renderCostLine);
  safeRender(setupSensitivity);
  safeRender(setupKakaActions);
  safeRender(renderKaka);
  safeRender(updatePreviews);
  safeRender(bindOverlay);

  // R8：日志尾不再随首屏 JSON 下发，进入页面后按需拉一次（失败就等 SSE 增量）
  if (S.run && S.run.id) {
    api(`/api/runs/${S.run.id}/tail`, { noCache: true })
      .then(d => {
        if (d && d.log_tail) d.log_tail.split('\n').filter(Boolean).forEach(l => pushLog(l));
      })
      .catch(() => { /* 日志取不到不影响其他面板 */ });
  }
  loadMetrics().catch(e => console.warn('[metrics] 加载失败', e && e.message));
  // T33：后台标签页不占服务端流，回到前台再连
  if (document.hidden) {
    ssePausedHidden = true;
    setSSEState('off', '标签页在后台，已暂停实时连接');
  } else {
    connectSSE();
  }
  const sseReconnect = document.getElementById('sse-reconnect');
  if (sseReconnect) sseReconnect.onclick = () => { if (S.reconnect) S.reconnect(); };
  const sseViewLog = document.getElementById('sse-view-log');
  if (sseViewLog) sseViewLog.onclick = () => {
    const box = $('logbox');
    if (box) box.scrollIntoView({ behavior: scrollAnim(), block: 'center' });
  };
  const sseHardReload = document.getElementById('sse-hard-reload');
  if (sseHardReload) sseHardReload.onclick = () => location.reload();
  const jobViewLog = document.getElementById('job-view-log');
  if (jobViewLog) jobViewLog.onclick = () => {
    const box = $('logbox');
    if (box) box.scrollIntoView({ behavior: scrollAnim(), block: 'center' });
  };
  setInterval(tickElapsed, 1000);
  tickElapsed();

  $('btn-mode').onclick = async () => {
    const next = (EXP.mode || 'autonomous') === 'copilot' ? 'autonomous' : 'copilot';
    try {
      await api(`/api/experiments/${EXP_ID}/mode`, { method: 'POST', body: { mode: next } });
      toast(next === 'copilot' ? '已切换到副驾驶模式，阶段间将等待确认' : '已切换到自主模式');
      await reload();
    } catch (e) { toast(e.message, true); }
  };
  $('btn-edit-criteria').onclick = openCriteriaEditor;
  $('btn-swap-innov').onclick = swapInnovation;
  if ($('btn-baseline-code')) {
    // 先把两个 input 的 change 绑好，再让按钮只负责唤起选择框
    _pickBaseline($('baseline-file'));
    _pickBaseline($('baseline-dir'));
    $('btn-baseline-code').onclick = () => pickBaselineCode('file');
    if ($('btn-baseline-dir')) $('btn-baseline-dir').onclick = () => pickBaselineCode('dir');
    refreshBaselineCount();
  }
  $('btn-plan').onclick = doPlan;
  $('btn-replan').onclick = async () => {
    if (!await confirmDanger({
      title: '重新生成方案', level: 'warn', confirmText: '重新生成',
      message: '这会覆盖当前方案。', consequences: ['已有的方案内容会被新版本替换', '变更前的内容会写入审计轨迹']
    })) return;
    doPlan();
  };
  $('btn-code').onclick = doCode;
  $('btn-recode').onclick = async () => {
    if (!await confirmDanger({
      title: '重新生成代码', level: 'warn', confirmText: '重新生成',
      message: '这会覆盖当前代码文件。', consequences: ['未保存的手工修改会丢失', '运行前会自动锁定的快照不受影响']
    })) return;
    doCode();
  };
  $('btn-run').onclick = doRun;
  safeRender(renderReplication);
  if ($('btn-repl-run')) $('btn-repl-run').onclick = submitReplication;
  const ckptFold = document.getElementById('checkpoints-fold');
  if (ckptFold) ckptFold.addEventListener('toggle', () => {
    if (ckptFold.open) safeRender(() => loadCheckpoints(false));
  });
  if ($('btn-ckpt-scan')) $('btn-ckpt-scan').onclick = () => loadCheckpoints(true);
  if ($('btn-smoke')) $('btn-smoke').onclick = doSmoke;
  if ($('btn-note')) $('btn-note').onclick = doAddNote;
  // F22：排队面板进页面就刷一次，之后 30 秒一轮（队列变化不会推送）
  loadRunQueue();
  setInterval(loadRunQueue, 30000);
  $('btn-save-code').onclick = () => { saveCode().catch(() => {}); };
  $('btn-summarize').onclick = doSummarize;
  $('btn-save-conclusion').onclick = saveSummaryAsConclusion;
  const btnReview = $('btn-self-review');
  if (btnReview) btnReview.onclick = async () => {
    btnReview.disabled = true; btnReview.textContent = '审稿中…';
    try {
      const r = await api('/api/experiments/' + EXP.id + '/review', { method: 'POST', body: {} });
      if (r.error) { toast(r.error, true); }
      else {
        window.__EXP__.review = r.review;
        renderReview();
        toast('AI 自审完成');
      }
    } catch (e) { toast(e.message, true); }
    finally { btnReview.disabled = false; btnReview.textContent = 'AI 自审'; }
  };
  $('btn-export').onclick = exportReport;
  $('btn-export-docx').onclick = exportDocx;
  $('btn-export-cloud').onclick = exportCloudDoc;
  const toggleInnov = $('btn-toggle-innov');
  if (toggleInnov) toggleInnov.onclick = () => {
    const b = $('innov-body');
    if (b) b.style.display = b.style.display === 'none' ? '' : 'none';
  };
  $('log-search').oninput = e => { S.logSearch = e.target.value.trim().toLowerCase(); renderLog(); };
  $('log-filter').onchange = e => { S.logFilter = e.target.value; renderLog(); };
  $('btn-log-fold').onclick = () => {
    S.logFold = !S.logFold;
    $('btn-log-fold').textContent = S.logFold ? '展开' : '折叠';
    $('btn-log-fold').className = 'btn ghost sm log-btn' + (S.logFold ? ' on' : '');
    renderLog();
  };
  $('btn-scroll').onclick = () => {
    const b = $('logbox'); b.scrollTop = b.scrollHeight;
  };
  $('btn-stop').onclick = async () => {
    if (!S.run) return;
    if (!await confirmDanger({
      title: '停止运行', level: 'warn', confirmText: '停止',
      message: `将向 run #${S.run.id} 的远程进程发送停止信号。`,
      consequences: ['已产出的指标与日志会保留', '停止状态会写入审计并记录退出码']
    })) return;
    try { await api(`/api/runs/${S.run.id}/stop`, { method: 'POST' }); toast('已发送停止信号'); }
    catch (e) { toast(e.message, true); }
  };
  window.addEventListener('resize', () => scheduleDraw());

  // 页面在跑但没拿到状态时，主动校准一次
  setTimeout(async () => {
    if (['running', 'uploading', 'setup'].includes(EXP.status)) {
      try { await loadMetrics(); } catch { }
    }
  }, 1200);
}

init();

// 语言切换后重绘动态生成的徽章/谱系文案（服务端数据不变）
window.addEventListener('i18n:change', () => {
  if (typeof renderRun === 'function' && S.run) renderRun(S.run);
  if (typeof renderLineage === 'function') renderLineage();
});

/* ==================== 63 血缘 DAG / 参数网格 / 产物 ==================== */

const LK_W = 150, LK_H = 40, LK_GAP_X = 176, LK_GAP_Y = 58, LK_PAD = 14;

async function initLineageGraph() {
  const box = $('lineage-graph');
  if (!box) return;
  try {
    const g = await api(`/api/experiments/${EXP_ID}/lineage`);
    renderLineageGraph(box, g);
  } catch (e) {
    box.innerHTML = `<div class="tiny faint">血缘图加载失败：${esc(e.message)}</div>`;
  }
}

function renderLineageGraph(box, g) {
  const nodes = (g && g.nodes) || [];
  if (!nodes.length) { box.innerHTML = '<div class="tiny faint">还没有派生关系</div>'; return; }
  const byId = {}, depth = {};
  nodes.forEach(n => { byId[n.id] = n; });
  const calc = (n, guard) => {
    if (depth[n.id] != null) return depth[n.id];
    guard = guard || new Set();
    if (!n.parent || !byId[n.parent] || guard.has(n.id)) return (depth[n.id] = 0);
    guard.add(n.id);
    return (depth[n.id] = calc(byId[n.parent], guard) + 1);
  };
  nodes.forEach(n => calc(n));
  const levels = {};
  nodes.forEach(n => { (levels[depth[n.id]] = levels[depth[n.id]] || []).push(n); });
  const cols = Math.max(...Object.keys(levels).map(Number)) + 1;
  let rows = 1;
  Object.values(levels).forEach(a => { rows = Math.max(rows, a.length); });
  const width = LK_PAD * 2 + cols * LK_GAP_X;
  const height = LK_PAD * 2 + rows * LK_GAP_Y;
  const pos = {};
  Object.keys(levels).forEach(d => levels[d].forEach((n, i) => {
    pos[n.id] = { x: LK_PAD + Number(d) * LK_GAP_X, y: LK_PAD + i * LK_GAP_Y };
  }));
  let svg = `<svg class="lk-svg" viewBox="0 0 ${width} ${height}" width="100%" height="${height}">`;
  (g.edges || []).forEach(e => {
    const a = pos[e.from], b = pos[e.to];
    if (!a || !b) return;
    const x1 = a.x + LK_W, y1 = a.y + LK_H / 2, x2 = b.x, y2 = b.y + LK_H / 2;
    const mx = (x1 + x2) / 2;
    svg += `<path class="lk-edge" d="M${x1} ${y1} C${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}"/>`;
    svg += `<text class="lk-label" x="${mx}" y="${(y1 + y2) / 2 - 5}">${esc(e.label || '')}</text>`;
  });
  nodes.forEach(n => {
    const p = pos[n.id];
    svg += `<g class="lk-node${n.current ? ' on' : ''}" data-id="${n.id}">
      <rect x="${p.x}" y="${p.y}" width="${LK_W}" height="${LK_H}" rx="8"/>
      <text x="${p.x + 10}" y="${p.y + 17}">${esc(String(n.title || '').slice(0, 15))}</text>
      <text class="lk-sub" x="${p.x + 10}" y="${p.y + 32}">#${n.id} · ${esc(n.sha || '')} · ${esc(n.status || '')}</text>
    </g>`;
  });
  svg += '</svg>';
  box.innerHTML = svg;
  box.querySelectorAll('.lk-node').forEach(el => {
    el.onclick = () => {
      const id = Number(el.dataset.id);
      if (id && id !== EXP_ID) location.href = `/exp/${id}`;
    };
  });
}

async function doBatchRun(forcePrecheck) {
  const raw = ($('batch-matrix').value || '').trim();
  if (!raw) return toast('先填参数矩阵，例如 {"lr":["1e-3","1e-4"]}', true);
  let matrix;
  try { matrix = JSON.parse(raw); } catch (e) { return toast('矩阵必须是 JSON', true); }
  if (!forcePrecheck) {
    const pc = await runPrecheck({ matrix });
    S.lastPrecheck = pc;
    if (pc && pc.level !== 'ok') {
      return renderPrecheck(pc, () => doBatchRun(true), () => doBatchRun());
    }
    hidePrecheck();
  }
  const hid = await pickHost();
  if (!hid) return;
  const btn = $('btn-batch-run');
  btn.disabled = true;
  try {
    const r = await api(`/api/experiments/${EXP_ID}/batches`, {
      method: 'POST', body: {
        host_id: hid, matrix,
        priority: Number(($('batch-priority') || {}).value || 0),
        window: (($('batch-window-start') || {}).value
                 ? { start: $('batch-window-start').value } : null),
      }
    });
    if (r.error) toast(r.error, true);
    else { toast(`已提交 ${r.total} 组参数，串行执行`); notePrecheckOutcome(); loadBatches(); }
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; }
}

const PIPE_STATES = {
  pending: { label: '待开始', cls: '' },
  running: { label: '运行中', cls: 'run' },
  done: { label: '完成', cls: 'ok' },
  failed: { label: '失败', cls: 'warn' },
  skipped: { label: '跳过', cls: 'warn' },
  cancelled: { label: '已取消', cls: '' },
};

function fmtDuration(sec) {
  const n = Number(sec || 0);
  if (!n) return '—';
  if (n < 60) return `${n.toFixed(0)}s`;
  if (n < 3600) return `${(n / 60).toFixed(1)}min`;
  return `${(n / 3600).toFixed(1)}h`;
}

function batchStateText(started) {
  if (started === 3) return '已取消';
  if (started === 2) return '已结束';
  if (started === 1) return '运行中';
  return '排队中';
}

function pipelineItemHtml(b) {
  const steps = b.steps || [];
  const chain = steps.filter(s => s.status !== 'cancelled').map(s => s.name).join(' → ');
  const canCancel = b.started !== 2 && b.started !== 3;
  return `<div class="batch-item">
    <div class="batch-head" data-bid="${b.id}">
      <span class="batch-title">流水线 #${b.id}</span>
      <span class="tiny faint">${steps.length} 步 · ${batchStateText(b.started)}</span>
      <span class="tiny faint batch-summary">${esc(chain)}</span>
      ${canCancel ? `<button class="btn ghost sm" data-cancel-bid="${b.id}" data-kind="pipeline">取消流水线</button>` : ''}
    </div>
    <div class="batch-detail" id="batch-detail-${b.id}" style="display:none"></div>
  </div>`;
}

const HPO_STATES = {
  pending: { label: '待运行', cls: '' },
  running: { label: '运行中', cls: 'run' },
  finished: { label: '完成', cls: 'ok' },
  pruned: { label: '已剪枝', cls: 'warn' },
  failed: { label: '失败', cls: 'warn' },
  cancelled: { label: '已取消', cls: '' },
};

function hpoItemHtml(b) {
  let obj = {};
  try { obj = JSON.parse(b.objective_json || '{}'); } catch (e) { obj = {}; }
  const canCancel = b.started !== 2 && b.started !== 3;
  const best = b.best_trial_id ? ` · 最优 trial #${b.best_trial_id}` : '';
  const dir = obj.direction === 'lower' ? '越低越好' : '越高越好';
  return `<div class="batch-item">
    <div class="batch-head" data-bid="${b.id}">
      <span class="batch-title">HPO #${b.id}</span>
      <span class="tiny faint">最多 ${b.total} 个 trial · ${batchStateText(b.started)}${best}</span>
      <span class="tiny faint batch-summary">${esc(obj.metric || '目标指标')} ${esc(dir)}</span>
      ${canCancel ? `<button class="btn ghost sm" data-cancel-bid="${b.id}" data-kind="hpo">取消 HPO</button>` : ''}
    </div>
    <div class="batch-detail" id="batch-detail-${b.id}" style="display:none"></div>
  </div>`;
}

function ablationItemHtml(b) {
  const vs = (b.variants || []).map(v => v.name || '').filter(Boolean);
  const canCancel = b.started !== 2 && b.started !== 3;
  return `<div class="batch-item">
    <div class="batch-head" data-bid="${b.id}">
      <span class="batch-title">消融批次 #${b.id}</span>
      <span class="tiny faint">${b.total || 0} 个 run · ${batchStateText(b.started)}</span>
      <span class="tiny faint batch-summary">${esc('完整模型' + (vs.length ? ' / ' + vs.join(' / ') : ''))}</span>
      ${canCancel ? `<button class="btn ghost sm" data-cancel-bid="${b.id}" data-kind="ablation">取消消融</button>` : ''}
    </div>
    <div class="batch-detail" id="batch-detail-${b.id}" style="display:none"></div>
  </div>`;
}

function renderAblationDetail(box, t) {
  const rows = (t.rows || []).map(r => {
    const n = Number(r.n || 0);
    const val = n > 1 ? `${esc(String(r.mean))} ± ${esc(String(r.std))}（n=${n}）`
      : (n ? `${esc(String(r.mean))}（n=1）` : '—');
    let delta = '—';
    if (r.role === 'base') delta = '0（基线）';
    else if (!t.has_base) delta = '无基线';
    else if (r.delta != null) {
      delta = (Number(r.delta) > 0 ? '+' : '') + esc(String(r.delta));
      if (r.within_noise != null) delta += r.within_noise ? '（落在种子噪声内）' : '（超出种子噪声）';
    }
    const ci = r.ci95 ? `[${esc(String(r.ci95[0]))}, ${esc(String(r.ci95[1]))}]` : '样本不足';
    const parts = [];
    if (r.cost_delta != null) parts.push(`成本 ${r.cost_delta > 0 ? '+' : ''}${Number(r.cost_delta).toFixed(2)}`);
    if (r.duration_delta != null) parts.push(`耗时 ${r.duration_delta > 0 ? '+' : ''}${Number(r.duration_delta).toFixed(1)}s`);
    const runs = (r.runs || []).map(x => x.id ? `<a href="/exp/${EXP_ID}/runs/${x.id}" class="mono tiny">#${x.id}</a>` : '').filter(Boolean).join(' ');
    return `<tr>
      <td><b>${esc(r.variant || '')}</b>${r.role === 'base' ? ' <span class="badge ok">基线</span>' : ''}<div class="tiny faint">${runs}</div></td>
      <td>${val}</td>
      <td>${delta}</td>
      <td>${ci}</td>
      <td class="tiny">${parts.join('；') || '—'}</td>
      <td><span class="badge ${r.status === 'ok' ? 'ok' : (r.status === 'partial' ? 'run' : 'warn')}">${esc(r.status_label || r.status || '')}</span></td>
    </tr>`;
  }).join('');
  box.innerHTML = `<div class="tiny faint" style="margin-bottom:6px">
      主指标 ${esc(t.metric || '—')}（${t.direction === 'lower' ? '越低越好' : '越高越好'}）· ${esc(t.has_base ? '基线 = 完整模型' : '无基线，不计算 Δ')}
    </div>
    <div class="batch-table-wrap"><table class="batch-table"><thead><tr>
      <th>变体</th><th>主指标（n / 均值 ± 标准差）</th><th>相对完整模型的 Δ</th><th>95% CI</th><th>成本 / 耗时 Δ</th><th>状态</th>
    </tr></thead><tbody>${rows || '<tr><td colspan="6" class="tiny faint">还没有消融 run</td></tr>'}</tbody></table></div>
    <div class="tiny faint" style="margin-top:6px">${esc(t.note || '')}</div>`;
}

async function doAblationRun() {
  let base, variants;
  try { base = JSON.parse(($('ablation-base').value || '').trim() || '{}'); }
  catch (e) { return toast('基线参数必须是 JSON 对象', true); }
  try { variants = JSON.parse(($('ablation-variants').value || '').trim() || '[]'); }
  catch (e) { return toast('变体必须是 JSON 数组', true); }
  if (!base || typeof base !== 'object' || Array.isArray(base) || !Object.keys(base).length)
    return toast('请填写基线参数 base（例如 {"USE_STANDARDIZE": true}）', true);
  if (!Array.isArray(variants) || !variants.length) return toast('至少给 1 个消融变体', true);
  const seeds = Number(($('ablation-seeds') || {}).value || 1);
  if (!(seeds >= 1 && seeds <= 9)) return toast('seeds 需在 1～9 之间', true);
  if ((variants.length + 1) * seeds > 24) return toast('消融批次最多 24 个 run，请减少变体或 seeds', true);
  const hid = await pickHost();
  if (!hid) return;
  const btn = $('btn-ablation-run');
  btn.disabled = true;
  try {
    const r = await api(`/api/experiments/${EXP_ID}/batches`, {
      method: 'POST', body: { kind: 'ablation', host_id: hid, base, variants, seeds }
    });
    if (r.error) toast(r.error, true);
    else { toast(`已提交消融批次 #${r.batch_id}：共 ${r.total} 个 run，串行执行`); loadBatches(); }
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; }
}

async function loadBatches() {
  const box = $('batch-list');
  if (!box) return;
  let items = [];
  try { const d = await api(`/api/experiments/${EXP_ID}/batches`); items = d.items || []; }
  catch (e) { box.innerHTML = `<div class="tiny faint">批量任务加载失败：${esc(e.message)}</div>`; return; }
  if (!items.length) { box.innerHTML = '<div class="tiny faint">还没有批量任务</div>'; return; }
  box.innerHTML = items.map(b => {
    if ((b.kind || 'matrix') === 'pipeline') return pipelineItemHtml(b);
    if ((b.kind || 'matrix') === 'hpo') return hpoItemHtml(b);
    if ((b.kind || 'matrix') === 'ablation') return ablationItemHtml(b);
    const keys = Object.keys(b.matrix || {});
    const summary = keys.map(k => `${k}: ${[].concat(b.matrix[k]).join(' / ')}`).join('；');
    const state = batchStateText(b.started);
    return `<div class="batch-item">
      <div class="batch-head" data-bid="${b.id}">
        <span class="batch-title">批量 #${b.id}</span>
        <span class="tiny faint">共 ${b.total} 组 · ${state}</span>
        <span class="tiny faint batch-summary">${esc(summary)}</span>
      </div>
      <div class="batch-detail" id="batch-detail-${b.id}" style="display:none"></div>
    </div>`;
  }).join('');
  box.querySelectorAll('.batch-head').forEach(el => {
    el.onclick = ev => {
      if (ev.target.closest('[data-cancel-bid]')) return;
      toggleBatchDetail(Number(el.dataset.bid));
    };
  });
  box.querySelectorAll('[data-cancel-bid]').forEach(btn => {
    btn.onclick = ev => {
      ev.stopPropagation();
      cancelBatch(Number(btn.dataset.cancelBid), btn.dataset.kind || 'pipeline');
    };
  });
}

async function cancelBatch(bid, kind) {
  const isHpo = kind === 'hpo';
  const msg = isHpo
    ? '取消 HPO 批次？未开始的 trial 会标为已取消，当前正在跑的 trial 不打断。'
    : (kind === 'ablation'
      ? '取消消融批次？还没开始的变体 run 不再执行，当前正在跑的不打断。'
      : (kind === 'matrix'
        ? '取消参数矩阵批次？还没开始的组合不再执行，当前正在跑的不打断。'
        : '取消整条流水线？未开始的步骤会标为已取消，当前正在跑的这一步不打断。'));
  if (!window.confirm(msg)) return;
  try {
    const r = await api(`/api/experiments/${EXP_ID}/batches/${bid}/cancel`, { method: 'POST' });
    if (r.error) { toast(r.error, true); return; }
    toast(isHpo ? `已取消，${r.cancelled || 0} 个未开始 trial 不再执行`
                : (kind === 'ablation'
                  ? `已取消，${r.cancelled || 0} 个未开始消融 run 不再执行`
                  : `已取消，${r.cancelled || 0} 个未开始步骤不再执行`));
    loadBatches();
  } catch (e) { toast(e.message, true); }
}

async function doPipelineRun() {
  const raw = ($('pipeline-steps').value || '').trim();
  if (!raw) return toast('先填步骤定义，例如 [{"name":"train","entry":"train.py"}]', true);
  let steps;
  try { steps = JSON.parse(raw); } catch (e) { return toast('步骤必须是 JSON 数组', true); }
  if (!Array.isArray(steps) || !steps.length) return toast('步骤至少 1 步', true);
  const hid = await pickHost();
  if (!hid) return;
  const btn = $('btn-pipeline-run');
  btn.disabled = true;
  try {
    const r = await api(`/api/experiments/${EXP_ID}/pipelines`, {
      method: 'POST', body: { host_id: hid, steps }
    });
    if (r.error) toast(r.error, true);
    else { toast(`已提交 ${r.total} 步，按依赖顺序串行执行`); loadBatches(); }
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; }
}

async function toggleBatchDetail(bid) {
  const box = $(`batch-detail-${bid}`);
  if (!box) return;
  if (box.style.display !== 'none') { box.style.display = 'none'; return; }
  box.style.display = '';
  box.innerHTML = '<div class="tiny faint">加载中…</div>';
  try {
    const d = await api(`/api/experiments/${EXP_ID}/batches/${bid}`);
    if (d.error) { box.innerHTML = `<div class="tiny faint">${esc(d.error)}</div>`; return; }
    if (d.ablation) { renderAblationDetail(box, d.ablation); return; }
    if (d.trials) { renderHpoDetail(box, bid, d); return; }
    if (d.steps && d.steps.length) {
      // N5：时间线按步骤分组——步骤名 + 状态 + 耗时 + 对应 run
      const rows = d.steps.map(s => {
        const meta = PIPE_STATES[s.status] || { label: s.status || '', cls: '' };
        const dep = (s.depends_on || []).length
          ? `<span class="tiny faint">依赖 ${esc((s.depends_on || []).join('、'))}</span>` : '';
        return `<tr>
          <td>${s.index + 1}. <b>${esc(s.name)}</b> <span class="mono tiny">${esc(s.entry || '')}</span></td>
          <td><span class="badge ${meta.cls}">${meta.label}</span>${dep}</td>
          <td>${fmtDuration(s.duration)}</td>
          <td>${s.run_id ? `<a href="/exp/${EXP_ID}/runs/${s.run_id}" class="mono tiny">#${s.run_id}</a>` : '—'}</td>
          <td class="tiny faint">${esc(s.error || '')}</td>
        </tr>`;
      }).join('');
      const c = d.step_counts || {};
      box.innerHTML = `<div class="tiny faint">完成 ${c.done || 0}/${d.steps.length}
        ${c.failed ? ` · 失败 ${c.failed}` : ''}${c.skipped ? ` · 跳过 ${c.skipped}` : ''}${c.cancelled ? ` · 取消 ${c.cancelled}` : ''}</div>
        <div class="batch-table-wrap"><table class="batch-table"><thead><tr>
          <th>步骤</th><th>状态</th><th>耗时</th><th>run</th><th>说明</th>
        </tr></thead><tbody>${rows}</tbody></table></div>`;
      return;
    }
    const keys = [];
    (d.runs || []).forEach(r => Object.keys(r.params || {}).forEach(k => {
      if (!keys.includes(k)) keys.push(k);
    }));
    const mnames = d.metrics || [];
    const head = ['#run', ...keys, ...mnames, '状态'].map(h => `<th>${esc(h)}</th>`).join('');
    const rows = (d.runs || []).map(r => {
      const cells = [`<td>#${r.id}</td>`]
        .concat(keys.map(k => `<td>${esc(String((r.params || {})[k] ?? ''))}</td>`))
        .concat(mnames.map(m => {
          const v = (r.metrics || {})[m];
          return `<td>${v == null ? '-' : esc(String(Math.round(v * 1000) / 1000))}</td>`;
        }))
        .concat([`<td>${esc(r.status || '')}</td>`]);
      return `<tr>${cells.join('')}</tr>`;
    }).join('');
    const p = d.progress || {};
    box.innerHTML = `<div class="tiny faint">进度 ${p.done || 0}/${p.total || 0}（成功 ${p.ok || 0}）</div>
      <div class="batch-table-wrap"><table class="batch-table"><thead><tr>${head}</tr></thead>
      <tbody>${rows || '<tr><td colspan="3" class="tiny faint">还没有子 run</td></tr>'}</tbody></table></div>`;
  } catch (e) { box.innerHTML = `<div class="tiny faint">${esc(e.message)}</div>`; }
}

function renderHpoDetail(box, bid, d) {
  const trials = d.trials || [];
  const obj = d.objective || {};
  const p = d.progress || {};
  const rows = trials.map(t => {
    const meta = HPO_STATES[t.state] || { label: t.state || '', cls: '' };
    const params = Object.keys(t.params || {}).map(k =>
      `<span class="mono tiny">${esc(k)}=${esc(String(t.params[k]))}</span>`).join(' ');
    const val = t.objective_value == null ? '—' : esc(String(Math.round(t.objective_value * 1000) / 1000));
    const cost = t.cost ? `¥${Number(t.cost).toFixed(2)}` : '—';
    const best = t.best ? ' <span class="badge ok">best</span>' : '';
    const run = t.run_id ? `<a href="/exp/${EXP_ID}/runs/${t.run_id}" class="mono tiny">#${t.run_id}</a>` : '—';
    return `<tr${t.best ? ' class="hpo-best-row"' : ''}>
      <td>${t.trial_index}${best}</td>
      <td>${params || '—'}</td>
      <td>${val}</td>
      <td><span class="badge ${meta.cls}">${meta.label}</span></td>
      <td>${cost}</td>
      <td>${run}</td>
      <td class="tiny faint">${esc(t.reason || '')}</td>
    </tr>`;
  }).join('');
  const stop = d.stop_reason ? `<div class="tiny faint">停止原因：${esc(d.stop_reason)}</div>` : '';
  const actions = `
    <div class="batch-actions" style="margin-top:8px">
      <button class="btn ghost sm" data-hpo-rerun="${bid}">用最优组合再跑一次</button>
      <button class="btn ghost sm" data-hpo-conclude="${bid}">写入结论库</button>
    </div>`;
  box.innerHTML = `<div class="tiny faint">已完成 ${p.done || 0}/${p.total || trials.length}
    · 成功 ${p.ok || 0} · 剪枝 ${p.pruned || 0}
    ${obj.metric ? ` · 目标 ${esc(obj.metric)}（${obj.direction === 'lower' ? '越低越好' : '越高越好'}）` : ''}</div>
    ${stop}
    <div class="batch-table-wrap"><table class="batch-table"><thead><tr>
      <th>trial</th><th>参数</th><th>目标值</th><th>状态</th><th>花费</th><th>run</th><th>说明</th>
    </tr></thead><tbody>${rows || '<tr><td colspan="7" class="tiny faint">还没有 trial</td></tr>'}</tbody></table></div>
    ${actions}`;
  const rerun = box.querySelector('[data-hpo-rerun]');
  if (rerun) rerun.onclick = () => hpoBestRerun(bid);
  const conclude = box.querySelector('[data-hpo-conclude]');
  if (conclude) conclude.onclick = () => hpoConclude(bid);
}

async function hpoBestRerun(bid) {
  try {
    const r = await api(`/api/experiments/${EXP_ID}/batches/${bid}/best-rerun`, {
      method: 'POST', body: {},
    });
    if (r.error) toast(r.error, true);
    else { toast(`已用最优组合起 run #${r.run_id}`); loadBatches(); }
  } catch (e) { toast(e.message, true); }
}

async function hpoConclude(bid) {
  try {
    const r = await api(`/api/experiments/${EXP_ID}/batches/${bid}/conclude`, {
      method: 'POST', body: {},
    });
    if (r.error) toast(r.error, true);
    else toast(`已写入结论库 #${r.conclusion_id}`);
  } catch (e) { toast(e.message, true); }
}

async function doHpoRun() {
  const raw = ($('hpo-space').value || '').trim();
  if (!raw) return toast('先填参数空间，例如 {"lr":[0.001,0.0001]}', true);
  let space;
  try { space = JSON.parse(raw); } catch (e) { return toast('参数空间必须是 JSON', true); }
  const metric = ($('hpo-metric').value || '').trim();
  const direction = $('hpo-direction').value || 'higher';
  const maxTrials = Number($('hpo-trials').value || 12);
  if (!(maxTrials >= 1 && maxTrials <= 24)) return toast('trial 数需在 1～24 之间', true);
  const hid = await pickHost();
  if (!hid) return;
  const btn = $('btn-hpo-run');
  btn.disabled = true;
  try {
    const body = { kind: 'hpo', host_id: hid, space, max_trials: maxTrials,
                   objective: { direction } };
    if (metric) body.objective.metric = metric;
    const r = await api(`/api/experiments/${EXP_ID}/batches`, { method: 'POST', body });
    if (r.error) toast(r.error, true);
    else { toast(`已提交 HPO：最多 ${r.total} 个 trial`); loadBatches(); }
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; }
}

function fmtSize(n) {
  n = Number(n || 0);
  if (n >= 1024 * 1024 * 1024) return (n / 1073741824).toFixed(1) + ' GB';
  if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(0) + ' KB';
  return n + ' B';
}


/* G3：实验关联参考文献 */
const REF_REL_LABEL = { source: '来源', related: '相关工作', baseline: '基线' };

async function loadExpRefs() {
  const box = $('exp-ref-list');
  if (!box) return;
  try {
    const r = await api(`/api/experiments/${EXP_ID}/refs`);
    const items = r.items || [];
    box.innerHTML = items.length
      ? items.map(x => `<div style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin:3px 0">
          <span class="badge idle">${esc(REF_REL_LABEL[x.relation] || x.relation)}</span>
          <span><b>${esc(x.title)}</b> <span class="faint">${esc(x.authors || '')} ${x.year || ''}</span></span>
          ${(PERM && PERM.can_write) ? `<button class="btn ghost sm" data-ref-unlink="${x.id}">移除</button>` : ''}
        </div>`).join('')
      : '<div class="tiny faint">还没有关联文献；在项目「文献」页收藏后回来关联。</div>';
    box.querySelectorAll('[data-ref-unlink]').forEach(b => b.onclick = async () => {
      try {
        await api(`/api/experiments/${EXP_ID}/refs/${b.dataset.refUnlink}`, { method: 'DELETE' });
        toast('已移除'); loadExpRefs();
      } catch (e) { toast(e.message, true); }
    });
    const sel = $('exp-ref-select');
    if (sel && EXP.project_id) {
      try {
        const pr = await api(`/api/projects/${EXP.project_id}/refs`);
        const linked = new Set(items.map(x => Number(x.id)));
        sel.innerHTML = '<option value="">选择项目文献</option>' +
          (pr.items || []).filter(x => !linked.has(Number(x.id)))
            .map(x => `<option value="${x.id}">${esc(x.title.slice(0, 70))} (${x.year || '—'})</option>`).join('');
      } catch (_) { /* 读不到项目文献不影响实验页 */ }
    }
  } catch (e) {
    box.innerHTML = `<span style="color:var(--err)">文献加载失败：${esc(e.message)}</span>`;
  }
}

async function linkExpRef() {
  const sel = $('exp-ref-select');
  const rel = $('exp-ref-relation');
  const rid = Number((sel && sel.value) || 0);
  if (!rid) return toast('先选择一篇文献', true);
  try {
    await api(`/api/experiments/${EXP_ID}/refs`, {
      method: 'POST', body: { ref_id: rid, relation: (rel && rel.value) || 'source' }
    });
    toast('已关联文献'); loadExpRefs();
  } catch (e) { toast(e.message, true); }
}


/* G4：迭代计划 */
const ITER_STATUS = { active: '进行中', done: '已达成', stopped: '已停止' };
const ITER_ROUND = { suggested: '待确认', running: '运行中', done: '完成', failed: '失败', skipped: '已跳过', stopped: '已停止' };

async function loadIterations() {
  const box = $('iter-list');
  if (!box) return;
  try {
    const d = await api(`/api/experiments/${EXP_ID}/iteration-plans`);
    const plans = d.items || [];
    const sum = $('iter-summary');
    if (sum) sum.textContent = plans.length ? `${plans.length} 个计划` : '';
    if (!plans.length) {
      box.innerHTML = '<div class="tiny faint">还没有迭代计划。给它一个目标，系统会在每轮结束后给下一轮建议。</div>';
      return;
    }
    box.innerHTML = plans.map(p => {
      const rounds = (p.rounds || []).map(r => {
        const ev = r.evidence || {};
        const sg = r.suggestion || {};
        const params = sg.params ? Object.entries(sg.params).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(' ') : '';
        const why = (r.rationale || ev.rationale || []).map(x => `<div class="tiny faint">· ${esc(x)}</div>`).join('');
        return `<div class="iter-round" style="padding:6px 0;border-top:1px dashed var(--line)">
          <span class="badge idle">第 ${r.round_index} 轮</span>
          <span class="badge ${r.status === 'done' ? 'ok' : (r.status === 'running' ? 'run' : (r.status === 'failed' ? 'warn' : 'idle'))}">${esc(ITER_ROUND[r.status] || r.status)}</span>
          <span class="tiny">${esc(sg.metric || '')} ${ev.best !== undefined && ev.best !== null ? '实测 ' + ev.best : ''}${ev.cost ? ' · 花费 ' + ev.cost : ''}</span>
          ${params ? `<div class="tiny faint">参数：${esc(params.slice(0, 220))}</div>` : ''}
          ${why}
          ${r.status === 'suggested' ? `<div style="margin-top:4px">
            <button class="btn sm" data-iter-exec="${p.id}">执行本轮</button>
            <button class="btn ghost sm" data-iter-skip="${p.id}">跳过</button></div>` : ''}
        </div>`;
      }).join('');
      const pending = p.pending || (p.rounds || []).find(r => r.status === 'suggested');
      return `<div class="iter-plan" style="margin-bottom:14px">
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <b>计划 #${p.id}</b>
          <span class="badge ${p.status === 'active' ? 'run' : (p.status === 'done' ? 'ok' : 'warn')}">${esc(ITER_STATUS[p.status] || p.status)}</span>
          <span class="tiny faint">${esc(p.metric || '主指标')} ${p.direction === 'lower' ? '≤' : '≥'} ${p.target === null ? '—' : p.target} · 最多 ${p.max_rounds} 轮${p.budget_limit ? ' · 预算 ' + p.budget_limit : ''}</span>
          ${p.stop_reason ? `<span class="tiny" style="color:var(--warn)">${esc(p.stop_reason)}</span>` : ''}
          ${p.status === 'active' ? `<label class="tiny" style="display:inline-flex;gap:4px;align-items:center"><input type="checkbox" data-iter-auto="${p.id}" ${p.auto ? 'checked' : ''}>自动</label>
            <button class="btn ghost sm" data-iter-stop="${p.id}">停止</button>` : ''}
        </div>
        ${rounds || '<div class="tiny faint">等待生成建议…</div>'}
      </div>`;
    }).join('');
    box.querySelectorAll('[data-iter-exec]').forEach(b => b.onclick = () => iterExec(b.dataset.iterExec));
    box.querySelectorAll('[data-iter-skip]').forEach(b => b.onclick = () => iterSkip(b.dataset.iterSkip));
    box.querySelectorAll('[data-iter-stop]').forEach(b => b.onclick = () => iterStop(b.dataset.iterStop));
    box.querySelectorAll('[data-iter-auto]').forEach(b => b.onchange = () => iterAuto(b.dataset.iterAuto, b.checked));
  } catch (e) { box.innerHTML = `<div class="tiny err">${esc(e.message)}</div>`; }
}

async function iterCreate() {
  const metric = ($('iter-metric') || {}).value || '';
  const targetEl = $('iter-target');
  const body = {
    metric: metric.trim(),
    direction: ($('iter-direction') || {}).value || 'higher',
    target: targetEl && targetEl.value !== '' ? Number(targetEl.value) : null,
    max_rounds: Number(($('iter-rounds') || {}).value || 3),
    budget_limit: Number(($('iter-budget') || {}).value || 0),
    auto: !!($('iter-auto') && $('iter-auto').checked),
  };
  if (!body.metric) return toast('先填主指标，例如 val/acc', true);
  if (body.target === null) return toast('先填目标阈值', true);
  try {
    await api(`/api/experiments/${EXP_ID}/iteration-plans`, { method: 'POST', body });
    toast('迭代计划已创建'); loadIterations();
  } catch (e) { toast(e.message, true); }
}

async function iterExec(pid) {
  try {
    const r = await api(`/api/iteration-plans/${pid}/execute`, { method: 'POST', body: {} });
    toast(`已提交第 ${(r.round || {}).round_index || ''} 轮：${r.total} 组参数`);
    loadIterations(); loadBatches();
  } catch (e) { toast(e.message, true); }
}
async function iterSkip(pid) {
  try { await api(`/api/iteration-plans/${pid}/skip`, { method: 'POST', body: {} }); toast('已跳过本轮'); loadIterations(); }
  catch (e) { toast(e.message, true); }
}
async function iterStop(pid) {
  if (!window.confirm('停止后计划不再自动推进，已产生的轮次保留。继续？')) return;
  try { await api(`/api/iteration-plans/${pid}/stop`, { method: 'POST', body: {} }); toast('已停止'); loadIterations(); }
  catch (e) { toast(e.message, true); }
}
async function iterAuto(pid, on) {
  try { await api(`/api/iteration-plans/${pid}/auto`, { method: 'POST', body: { auto: on } }); toast(on ? '已开启自动执行' : '已改为人工确认'); }
  catch (e) { toast(e.message, true); }
}

const btnIterCreate = $('btn-iter-create');
if (btnIterCreate) btnIterCreate.onclick = iterCreate;
if ($('iter-list')) loadIterations();

const ART_KIND_LABEL = { model: '模型', figure: '图表', data: '数据', log: '日志', other: '文件' };

async function loadArtifacts() {
  const box = $('artifact-list');
  if (!box) return;
  try {
    const d = await api(`/api/experiments/${EXP_ID}/artifacts`);
    const items = d.items || [];
    if (!items.length) {
      box.innerHTML = '<div class="tiny faint">暂无产物（run 结束后会自动登记远端输出目录）</div>';
      return;
    }
    box.innerHTML = items.map(a => `<div class="artifact-item">
      <span class="artifact-kind k-${esc(a.kind || 'other')}">${esc(ART_KIND_LABEL[a.kind] || '文件')}</span>
      <span class="artifact-name" title="${esc(a.path || '')}">${esc(a.name || '')}</span>
      <span class="tiny faint">${fmtSize(a.size)} · run #${a.run_id || 0}</span>
      <a class="btn ghost sm" href="/api/artifacts/${a.id}/download">下载</a>
    </div>`).join('');
  } catch (e) {
    box.innerHTML = `<div class="tiny faint">产物加载失败：${esc(e.message)}</div>`;
  }
}

async function rescanArtifacts() {
  const rid = (S.run && S.run.id) || (EXP.latest_run && EXP.latest_run.id);
  if (!rid) return toast('没有可扫描的运行记录', true);
  try {
    const r = await api(`/api/runs/${rid}/artifacts/scan`, { method: 'POST', body: {} });
    if (r.error) toast(r.error, true);
    else { toast(`已登记 ${r.count} 个产物`); loadArtifacts(); }
  } catch (e) { toast(e.message, true); }
}

if ($('btn-batch-run')) $('btn-batch-run').onclick = doBatchRun;
if ($('btn-pipeline-run')) $('btn-pipeline-run').onclick = doPipelineRun;
if ($('btn-hpo-run')) $('btn-hpo-run').onclick = doHpoRun;
if ($('btn-ablation-run')) $('btn-ablation-run').onclick = doAblationRun;
if ($('btn-exp-ref-link')) $('btn-exp-ref-link').onclick = linkExpRef;
if ($('exp-ref-list')) loadExpRefs();
if ($('btn-artifact-rescan')) $('btn-artifact-rescan').onclick = rescanArtifacts;
initLineageGraph();
loadBatches();
loadArtifacts();
