/* E3 盲评评分页：一次一题，键盘 1–5 给第一个维度打分；提交后锁定。 */
(function () {
  const BOOT = window.__EVAL__ || {};
  const box = document.getElementById('eval-boot');
  if (!box) return;
  const blindTag = document.getElementById('boot-blind');
  const statusTag = document.getElementById('boot-status');
  if (blindTag && BOOT.task && BOOT.task.blind) blindTag.innerHTML = ' <span class="badge idle">盲评</span>';
  if (statusTag && BOOT.task) {
    statusTag.innerHTML = BOOT.task.status === 'closed'
      ? '<span class="badge idle">已关闭</span>' : '<span class="badge ok">进行中</span>';
  }

  const rubric = BOOT.rubric || [];
  const items = {};
  (BOOT.items || []).forEach(it => { items[String(it.id)] = it; });
  let queue = (BOOT.mine || []).filter(a => a.status !== 'done');
  let idx = 0;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function shell(html) { box.innerHTML = '<div class="card-pad">' + html + '</div>'; }

  function finishedSummary() {
    const total = (BOOT.mine || []).length;
    const done = total - queue.length;
    return `<div class="hint" style="margin-bottom:10px">你分到 ${total} 题，已完成 ${done} 题。</div>`;
  }

  function renderDone() {
    shell(finishedSummary() +
      '<div class="hint">没有待评的题了。提交后不可修改；有疑问请联系任务创建者。</div>' +
      '<div style="margin-top:10px"><a class="btn ghost sm" href="/exp/' +
      BOOT.task.experiment_id + '">返回实验</a></div>');
  }

  function renderItem() {
    const a = queue[idx];
    const item = items[String(a.item_id)] || { payload: '' };
    const payload = BOOT.task.blind ? item.payload : item.payload;
    const dims = rubric.map((r, i) => `
      <label class="field" style="max-width:220px"><span>${esc(r.label || r.key)}（${r.min}–${r.max}）</span>
        <input type="number" class="ev-score" data-key="${esc(r.key)}" min="${r.min}" max="${r.max}" step="1"
          value="" placeholder="${i === 0 ? '按 1–5 快速打分' : ''}"></label>`).join('');
    const progress = `第 ${idx + 1} / ${queue.length} 题`;
    shell(finishedSummary() +
      `<div class="tiny faint" style="margin-bottom:6px">${progress}${BOOT.task.blind ? ' · 盲评：不显示 run / 臂信息' : ''}</div>
       <div class="card" style="background:var(--bg);margin-bottom:12px">
         <div class="card-pad" style="white-space:pre-wrap;line-height:1.65;max-height:46vh;overflow:auto">${esc(payload || '（这题没有正文，请按实验上下文评分）')}</div>
       </div>
       <div style="display:flex;gap:12px;flex-wrap:wrap">${dims}</div>
       <label class="field" style="margin-top:10px"><span>备注（可选）</span>
         <textarea id="ev-comment" rows="2" style="width:100%" placeholder="为什么这样打分"></textarea></label>
       <div style="display:flex;gap:8px;margin-top:10px">
         <button class="btn primary" id="ev-submit">提交并下一题</button>
         <span class="tiny faint" id="ev-hint">${BOOT.task.status === 'closed' ? '任务已关闭，不能提交' : ''}</span>
       </div>`);
    const first = box.querySelector('.ev-score');
    if (first) first.focus();
    box.querySelectorAll('.ev-score').forEach(inp => {
      inp.addEventListener('keydown', e => {
        if (e.key >= '1' && e.key <= '5') { inp.value = e.key; }
      });
    });
    const submit = document.getElementById('ev-submit');
    if (submit) submit.onclick = submitItem;
  }

  async function submitItem() {
    if (BOOT.task.status === 'closed') return;
    const a = queue[idx];
    const scores = {};
    let filled = 0;
    box.querySelectorAll('.ev-score').forEach(inp => {
      const v = inp.value.trim();
      if (v !== '') { scores[inp.dataset.key] = Number(v); filled += 1; }
    });
    if (!filled) { toast('请至少给一项打分', true); return; }
    const btn = document.getElementById('ev-submit');
    btn.disabled = true;
    try {
      await api('/api/eval-assignments/' + a.id + '/rating', {
        method: 'POST',
        body: { scores: scores, comment: (document.getElementById('ev-comment') || {}).value || '' }
      });
      toast('已提交，感谢评审');
      queue.splice(idx, 1);
      if (!queue.length) renderDone(); else { idx = Math.min(idx, queue.length - 1); renderItem(); }
    } catch (e) {
      btn.disabled = false;
      toast(e.message, true);
    }
  }

  async function renderCreator() {
    // 创建者：看进度与一致性；自己没有题。
    try {
      const r = await api('/api/eval-tasks/' + BOOT.tid, { fresh: true });
      const stats = r.stats || {};
      const rows = (r.assignments || []).map(a =>
        `<tr><td>${esc(a.rater_name)}</td><td class="tiny">#${a.item_id}${a.arm ? ' · ' + esc(a.arm) : ''}</td>
         <td class="tiny">${a.status === 'done' ? '已评' : '待评'}</td>
         <td class="tiny">${a.status === 'done' ? JSON.stringify(a.scores) : '—'}</td></tr>`).join('');
      shell(`<div class="hint">你是任务创建者，不能评自己的题。把下面的链接发给评者：</div>
        <div class="tiny mono" style="word-break:break-all;margin:6px 0 12px">${esc(location.origin + '/eval/' + BOOT.tid)}</div>
        <div class="hint">评者 ${stats.rater_count || 0} 人 · 完成 ${stats.completed || 0}/${stats.expected || 0} 题次
        · ICC(2,1) ${stats.icc == null ? '—' : Number(stats.icc).toFixed(3)}</div>
        <table class="grid-table" style="width:100%;margin-top:8px"><thead><tr><th>评者</th><th>题</th><th>状态</th><th>分数</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="4" class="tiny faint">还没有分派评者</td></tr>'}</tbody></table>`);
    } catch (e) { shell('<div class="tiny err">' + esc(e.message) + '</div>'); }
  }

  if (BOOT.is_creator && !queue.length) { renderCreator(); return; }
  if (!queue.length) { renderDone(); return; }
  renderItem();
})();
