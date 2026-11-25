/* F16 + F19：知识库页 —— 跨项目结论检索 + 失败知识库 */
(function () {
  const $ = (id) => document.getElementById(id);
  const T = (k, f) => (window.I18n && I18n.t(k, f)) || f;

  let knSeq = 0;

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
        return `<article class="kn-item">
          <div class="kn-item-head">
            <b>${esc(c.title)}</b>${stale}
            <span class="tiny faint">${esc(c.project_name || '个人工作区')}</span>
          </div>
          <div class="kn-item-body">${esc((c.body || '').slice(0, 300))}</div>
          ${c.conditions ? `<div class="tiny faint">${esc(c.conditions.slice(0, 160))}</div>` : ''}
          <div class="kn-item-foot">
            ${tags}${refs ? `<span class="tiny faint">${esc(T('kn.basis', '依据'))}：${refs}</span>` : ''}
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
