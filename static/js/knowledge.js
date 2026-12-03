/* F16 + F19：知识库页 —— 跨项目结论检索 + 失败知识库 */
(function () {
  const $ = (id) => document.getElementById(id);
  const T = (k, f) => (window.I18n && I18n.t(k, f)) || f;

  let knSeq = 0;

  /* ---------- A6：证据抽屉（结论 → run → 指标点 → 复核历史） ---------- */
  const VS = {
    verified: { label: '已复核', cls: 'ok' },
    stale: { label: '依据已变，待复核', cls: 'err' },
    unverified: { label: '未复核', cls: 'warn' },
  };
  const vsOf = (c) => VS[c && c.verify_status] || VS.unverified;

  let drawer = null;
  function ensureDrawer() {
    if (drawer) return drawer;
    drawer = document.createElement('div');
    drawer.className = 'kn-drawer';
    drawer.hidden = true;
    drawer.innerHTML = `<div class="kn-drawer-mask"></div>
      <aside class="kn-drawer-panel" role="dialog" aria-modal="true" aria-label="结论证据溯源">
        <header class="kn-drawer-head">
          <b>证据溯源</b>
          <button type="button" class="btn ghost sm kn-drawer-close">关闭</button>
        </header>
        <div class="kn-drawer-body"><div class="tiny faint">加载中…</div></div>
      </aside>`;
    document.body.appendChild(drawer);
    drawer.querySelector('.kn-drawer-mask').onclick = closeDrawer;
    drawer.querySelector('.kn-drawer-close').onclick = closeDrawer;
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeDrawer(); });
    return drawer;
  }

  function closeDrawer() {
    if (drawer) drawer.hidden = true;
  }

  /* U7：就地复核 —— 看完差异直接给结论定性，不用再跳回项目页 */
  async function setVerify(cid, status) {
    let note = '';
    if (status === 'verified') {
      note = window.prompt('复核备注（可选，会写进审计）：', '') || '';
    }
    try {
      await api(`/api/conclusions/${cid}/verify`, {
        method: 'POST', body: { status, note },
      });
      toast(status === 'verified' ? '已标记为复核通过' : '已标为未复核');
      searchConclusions();
      openTrace(cid);
    } catch (e) {
      toast(e.message, true);
    }
  }

  async function openTrace(cid) {
    const d = ensureDrawer();
    d.hidden = false;
    const body = d.querySelector('.kn-drawer-body');
    body.innerHTML = '<div class="tiny faint">加载中…</div>';
    try {
      const t = await api('/api/conclusions/' + cid + '/trace');
      const c = t.conclusion || {};
      const vs = vsOf(c);
      const ev = (t.evidence || []).map((e) => {
        const run = e.run || {};
        const pts = (e.points || []).map((p, i) => ({ x: i, y: Number(p.value) }));
        const id = 'kn-spark-' + Math.random().toString(36).slice(2, 8);
        return `<div class="kn-ev">
          <div class="kn-ev-head">
            <b>run #${e.run_id || '?'}</b>
            ${run.status ? `<span class="badge ${run.status === 'finished' ? 'ok' : 'warn'}">${esc(run.status)}</span>` : '<span class="badge err">证据已删除</span>'}
            ${e.experiment_id ? `<a class="tiny" href="/exp/${e.experiment_id}#lineage-panel">打开实验 ↗</a>` : ''}
          </div>
          <div class="tiny faint">${e.metric ? '指标 ' + esc(e.metric) + ' · 记录值 ' + esc(e.value == null ? '—' : e.value) : '无指标锚点'}
            ${run.git_sha ? ' · commit ' + esc(String(run.git_sha).slice(0, 8)) : ''}</div>
          ${pts.length > 1 ? `<canvas id="${id}" height="56"></canvas>` : ''}
          ${e.clip ? `<blockquote class="tiny">${esc(e.clip)}</blockquote>` : ''}
        </div>`;
      }).join('');
      const hist = (t.history || []).map((h) =>
        `<li class="tiny"><b>${esc(vsOf({ verify_status: h.verify_status }).label)}</b>
          <span class="faint">${esc(h.changed_at ? new Date(h.changed_at * 1000).toLocaleString() : '')}
          ${h.changed_by ? ' · ' + esc(h.changed_by) : ''}</span></li>`).join('');
      // U7：拿「上次复核时」的证据快照和当前证据对比
      const prev = (t.history || []).find((h) => h.verify_status === 'verified');
      const keyOf = (e) => `${e.run_id || 0}|${e.metric || ''}`;
      const curKeys = (t.evidence || []).map(keyOf);
      const prevEv = prev ? (prev.evidence || []) : null;
      const prevKeys = prevEv ? prevEv.map(keyOf) : [];
      const added = prevEv ? (t.evidence || []).filter((e) => !prevKeys.includes(keyOf(e))) : [];
      const gone = prevEv ? prevEv.filter((e) => !curKeys.includes(keyOf(e))) : [];
      const rerun = prevEv ? (t.evidence || []).filter(
        (e) => e.run && Number(e.run.started_at || 0) > Number(prev.changed_at || 0)) : [];
      const valMoved = prevEv ? (t.evidence || []).filter((e) => {
        const old = prevEv.find((x) => keyOf(x) === keyOf(e));
        return old && String(old.value) !== String(e.value);
      }) : [];
      const diffBits = [];
      if (added.length) diffBits.push(`新增依据 ${added.length} 条`);
      if (gone.length) diffBits.push(`依据消失 ${gone.length} 条`);
      if (rerun.length) diffBits.push(`复核后重跑 ${rerun.length} 条`);
      if (valMoved.length) diffBits.push(`记录值变化 ${valMoved.length} 条`);
      const diffRows = [
        ...added.map((e) => `<div class="kn-diff-row"><span class="badge ok">新增</span> run #${e.run_id || '?'}${e.metric ? ' · ' + esc(e.metric) : ''}</div>`),
        ...gone.map((e) => `<div class="kn-diff-row"><span class="badge err">消失</span> run #${e.run_id || '?'}${e.metric ? ' · ' + esc(e.metric) : ''}</div>`),
        ...rerun.map((e) => `<div class="kn-diff-row"><span class="badge warn">重跑</span> run #${e.run_id} 在复核之后又跑过一次</div>`),
        ...valMoved.map((e) => {
          const old = prevEv.find((x) => keyOf(x) === keyOf(e));
          return `<div class="kn-diff-row"><span class="badge warn">变值</span> run #${e.run_id}${e.metric ? ' · ' + esc(e.metric) : ''}：${esc(old.value)} → <b>${esc(e.value)}</b></div>`;
        }),
      ].slice(0, 8).join('');
      const prevAt = prev && prev.changed_at
        ? new Date(prev.changed_at * 1000).toLocaleString() : '';
      const diffPanel = !prevEv
        ? '<div class="kn-diff tiny faint">还没有「已复核」记录，无从对比：先核一遍证据，再点下面的按钮。</div>'
        : (diffBits.length
          ? `<div class="kn-diff"><div class="tiny"><b>上次复核（${esc(prevAt)}）之后变了：</b>${diffBits.join(' · ')}</div>${diffRows}</div>`
          : `<div class="kn-diff tiny faint">与上次复核（${esc(prevAt)}）相比，依据没有变化。</div>`);
      body.innerHTML = `
        <div class="kn-trace-head">
          <b>${esc(c.title || '结论')}</b>
          <span class="badge ${vs.cls}">${esc(vs.label)}</span>
        </div>
        <p class="tiny faint">${esc(c.body || '').slice(0, 240)}</p>
        <h4 class="kn-sec">与上次复核相比</h4>
        ${diffPanel}
        <div class="kn-verify-actions">
          <button type="button" class="btn sm" data-verify="verified">标记为已复核</button>
          <button type="button" class="btn sm quiet" data-verify="unverified">标为未复核</button>
        </div>
        <h4 class="kn-sec">证据（${(t.evidence || []).length}）</h4>
        ${ev || '<div class="tiny faint">这条结论没有绑证据 run，无法回溯。</div>'}
        <h4 class="kn-sec">复核历史</h4>
        ${hist ? `<ul class="kn-hist">${hist}</ul>` : '<div class="tiny faint">还没有复核记录。</div>'}
        <p class="tiny faint">判定口径：结论卡里的数字只能引用「已复核」的证据；显示「依据已变」说明其 run 重跑或数据改动过，需要重新核对再引用。</p>`;
      body.querySelectorAll('[data-verify]').forEach((btn) => {
        btn.onclick = () => setVerify(Number(cid), btn.dataset.verify);
      });
      // 画证据指标曲线（与实验页同一套绘制函数）
      (t.evidence || []).forEach((e, i) => {
        const cv = body.querySelectorAll('canvas')[i];
        if (!cv || !(e.points || []).length) return;
        try {
          drawLines(cv, [{
            label: 'run #' + e.run_id,
            points: e.points.map((p, k) => ({ x: p.step == null ? k : Number(p.step), y: Number(p.value) })),
          }], { height: 56 });
        } catch (err) { /* 画不出曲线不影响证据阅读 */ }
      });
    } catch (e) {
      body.innerHTML = `<div class="tiny faint">加载失败：${esc(e.message)}</div>`;
    }
  }

  async function searchConclusions() {
    const box = $('kn-results');
    if (!box) return;
    const params = new URLSearchParams();
    const qText = ($('kn-q').value || '').trim();
    const tag = ($('kn-tag').value || '').trim();
    const metric = ($('kn-metric').value || '').trim();
    if (qText) params.set('q', qText);
    if (tag) params.set('tag', tag);
    if (metric) params.set('metric', metric);
    const seq = ++knSeq;
    box.innerHTML = `<div class="tiny faint">${esc(T('kn.searching', '检索中…'))}</div>`;
    try {
      const d = await api('/api/conclusions?' + params.toString());
      if (seq !== knSeq) return;           // 连续输入时只认最后一次
      const items = d.items || [];
      if (!items.length) {
        box.innerHTML = `<div class="tiny faint">${esc(T('kn.noResults', '没有匹配的结论。'))}</div>`;
        return;
      }
      box.innerHTML = items.map((c) => {
        const tags = (c.tags || '').split(',').map((s) => s.trim()).filter(Boolean)
          .map((t) => `<span class="kn-tag">${esc(t)}</span>`).join('');
        const refs = (c.evidence || []).slice(0, 3).map((ev) => {
          const eid = ev.experiment_id || c.source_experiment_id;
          const label = `run #${ev.run_id || '?'}${ev.metric ? ' · ' + esc(ev.metric) : ''}`;
          return eid ? `<a href="/experiments/${eid}">${label}</a>` : label;
        }).join('、');
        const stale = c.stale
          ? `<span class="badge warn" title="${esc(T('kn.staleTitle', '引用的 run 已不存在'))}：${(c.refs_missing || []).join(', ')}">${esc(T('kn.stale', '依据已失效'))}</span>`
          : '';
        const vs = vsOf(c);
        return `<article class="kn-item">
          <div class="kn-item-head">
            <b>${esc(c.title)}</b>${stale}
            <span class="badge ${vs.cls}" title="${vs.cls === 'err' ? '引用的 run 在复核后又跑过或数据改过；点「证据」看具体哪几条变了' : '结论卡的复核状态：只有「已复核」的证据才能写进正文'}">${esc(vs.label)}</span>
            <span class="tiny faint">${esc(c.project_name || '个人工作区')}</span>
          </div>
          <div class="kn-item-body">${esc((c.body || '').slice(0, 300))}</div>
          ${c.conditions ? `<div class="tiny faint">${esc(c.conditions.slice(0, 160))}</div>` : ''}
          <div class="kn-item-foot">
            ${tags}${refs ? `<span class="tiny faint">${esc(T('kn.basis', '依据'))}：${refs}</span>` : ''}
            <button type="button" class="btn ghost sm kn-trace" data-cid="${c.id}">证据</button>
          </div>
        </article>`;
      }).join('');
    } catch (e) {
      box.innerHTML = `<div class="tiny faint">${esc(T('kn.searchFailed', '检索失败'))}：${esc(e.message)}</div>`;
    }
  }

  async function loadFailures() {
    const box = $('kn-fail-list');
    if (!box) return;
    const pid = $('kn-project').value;
    box.innerHTML = `<div class="tiny faint">${esc(T('kn.loading', '加载中…'))}</div>`;
    try {
      const d = await api('/api/knowledge/failures' + (pid ? '?project_id=' + pid : ''));
      const items = d.items || [];
      if (!items.length) {
        box.innerHTML = `<div class="tiny faint">${esc(T('kn.noFailures', '还没有带诊断的失败记录。'))}</div>`;
        return;
      }
      box.innerHTML = items.map((f) => {
        const pct = Math.round((f.success_rate || 0) * 100);
        const fixes = (f.fixes || [])
          .map((x) => `<span class="kn-tag">${esc(x.text)} ×${x.count}</span>`).join('');
        const last = f.last_seen ? new Date(f.last_seen * 1000).toLocaleDateString() : '—';
        const runs = (f.runs || []).slice(0, 3).map((r) =>
          `<a href="/experiments/${r.experiment_id}">#${r.run_id}${r.fixed_next ? ' ✓' : ''}</a>`).join('、');
        return `<article class="kn-item">
          <div class="kn-item-head">
            <b class="mono">${esc(f.signature)}</b>
            <span class="badge ${f.severity === 'high' ? 'err' : 'warn'}">${esc(f.severity)}</span>
            <span class="tiny faint">×${f.count} · ${last} · ${f.avg_hours}h</span>
          </div>
          <div class="kn-item-body">${esc(f.cause || '')}</div>
          <div class="kn-item-foot">
            <span class="tiny">${esc(T('kn.willFix', '下次能修好'))}：<b>${pct}%</b>（${f.fixed}/${f.count}）</span>
            ${fixes}
          </div>
          ${runs ? `<div class="tiny faint">${esc(T('kn.recent', '最近实例'))}：${runs}</div>` : ''}
        </article>`;
      }).join('');
    } catch (e) {
      box.innerHTML = `<div class="tiny faint">${esc(T('kn.loadFailed', '加载失败'))}：${esc(e.message)}</div>`;
    }
  }

  // 证据按钮用事件委托：卡片是动态渲染的，逐个绑定会漏
  const results = $('kn-results');
  if (results) {
    results.addEventListener('click', (e) => {
      const btn = e.target.closest('.kn-trace');
      if (btn) openTrace(Number(btn.dataset.cid));
    });
  }

  const btn = $('kn-search');
  if (btn) btn.onclick = searchConclusions;
  const input = $('kn-q');
  if (input) {
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') searchConclusions(); });
    let timer = null;
    input.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(searchConclusions, 350);   // 边打边搜，但别每键一次请求
    });
  }
  const sel = $('kn-project');
  if (sel) sel.onchange = loadFailures;

  searchConclusions();
  loadFailures();
})();
