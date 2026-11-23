const ta = document.getElementById('new-innovation');
const fileInput = document.getElementById('file-input');
const dropWrap = document.getElementById('drop-wrap');
const fileChip = document.getElementById('file-chip');

let hintTimer = null;
function startHint(el, label) {
  const t0 = Date.now();
  if (hintTimer) clearInterval(hintTimer);
  hintTimer = setInterval(() => { el.textContent = `${label} ${fmtDuration((Date.now() - t0) / 1000)}`; }, 1000);
}
function stopHint() { if (hintTimer) { clearInterval(hintTimer); hintTimer = null; } }

const createPanel = document.getElementById('create-panel');
const toggleCreate = document.getElementById('btn-toggle-create');
if (toggleCreate) toggleCreate.onclick = () => {
  const show = createPanel.style.display === 'none';
  createPanel.style.display = show ? '' : 'none';
  toggleCreate.textContent = show ? '收起创建面板' : '＋ 新建实验';
  if (show) createPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });
};
const onbCreate = document.getElementById('onb-create');
if (onbCreate) onbCreate.onclick = () => {
  if (toggleCreate && createPanel.style.display === 'none') toggleCreate.click();
};

document.getElementById('btn-pick-file').onclick = () => fileInput.click();

fileInput.onchange = () => {
  if (fileInput.files[0]) loadFile(fileInput.files[0]);
  fileInput.value = '';
};

['dragenter', 'dragover'].forEach(ev => dropWrap.addEventListener(ev, e => {
  e.preventDefault(); e.dataTransfer.dropEffect = 'copy'; dropWrap.classList.add('drag');
}));
['dragleave', 'dragend'].forEach(ev => dropWrap.addEventListener(ev, e => {
  if (!dropWrap.contains(e.relatedTarget)) dropWrap.classList.remove('drag');
}));
dropWrap.addEventListener('drop', e => {
  e.preventDefault(); dropWrap.classList.remove('drag');
  const f = e.dataTransfer.files && e.dataTransfer.files[0];
  if (f) loadFile(f);
});

document.getElementById('btn-clear-file').onclick = () => {
  ta.value = ''; fileChip.hidden = true; ta.focus();
};

async function loadFile(file) {
  if (ta.value.trim() && !await confirmDanger({
    title: '替换创新点', level: 'warn', confirmText: '替换',
    message: `文本框里已经有内容，用「${file.name}」的内容替换？`,
    consequences: ['当前文本框里的内容会被覆盖']
  })) return;
  const hint = document.getElementById('create-hint');
  hint.textContent = `读取 ${file.name}…`;
  const fd = new FormData(); fd.append('file', file);
  try {
    const r = await fetch('/api/extract', { method: 'POST', body: fd });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || `读取失败 ${r.status}`);
    ta.value = d.text;
    document.getElementById('file-name').textContent = d.name;
    document.getElementById('file-meta').textContent = `${d.chars.toLocaleString()} 字 · ${(file.size / 1024).toFixed(0)} KB`;
    fileChip.hidden = false;
    const titleEl = document.getElementById('new-title');
    if (!titleEl.value.trim()) {
      const firstLine = d.text.split('\n').map(s => s.trim()).find(s => s.length >= 4) || '';
      const guess = firstLine.replace(/^#+\s*/, '').slice(0, 60).trim()
        || d.name.replace(/\.[^.]+$/, '').replace(/[_-]+/g, ' ').trim();
      titleEl.value = guess;
    }
    toast('已读取 ' + d.name);
  } catch (e) { toast(e.message, true); }
  finally { hint.textContent = ''; }
}

const TEMPLATES = window.__PAGE__.templates;
const projectSel = document.getElementById('project-select');
const templateSel = document.getElementById('template-select');
templateSel.onchange = async () => {
  const t = TEMPLATES.find(x => x.id === templateSel.value);
  if (!t) return;
  if (ta.value.trim() && !await confirmDanger({
    title: '套用实验模板', level: 'warn', confirmText: '套用',
    message: `用「${t.name}」的内容替换当前创新点？`,
    consequences: ['当前创新点文本框会被覆盖']
  })) return;
  ta.value = t.innovation;
  const titleEl = document.getElementById('new-title');
  if (!titleEl.value.trim()) titleEl.value = t.name;
};

document.getElementById('btn-toggle-batch').onclick = () => {
  const p = document.getElementById('batch-panel');
  p.style.display = p.style.display === 'none' ? '' : 'none';
};

document.getElementById('btn-batch-create').onclick = async () => {
  let params;
  try { params = JSON.parse(document.getElementById('batch-params').value.trim() || '{}'); }
  catch (e) { return toast('参数矩阵不是合法 JSON', true); }
  const btn = document.getElementById('btn-batch-create');
  const hint = document.getElementById('batch-hint');
  btn.disabled = true; hint.textContent = '创建中…'; startHint(hint, '创建中…');
  try {
    const r = await api('/api/experiments/batch', {
      method: 'POST',
      body: {
        template_id: templateSel.value,
        project_id: Number(projectSel.value) || 0,
        innovation: ta.value.trim(),
        params: params,
        title_prefix: document.getElementById('batch-prefix').value.trim(),
      }
    });
    const result = document.getElementById('batch-result');
    if (result) {
      result.innerHTML = `<span>已创建 <b>${r.count}</b> 个实验，选择下一步：</span>
        <a class="btn sm primary-action" href="/exp/${r.ids[0]}">打开第一个实验</a>
        <button type="button" class="btn sm" id="batch-stay">留在列表查看</button>`;
      result.style.display = 'flex';
      const stay = document.getElementById('batch-stay');
      if (stay) stay.onclick = () => { result.style.display = 'none'; };
    }
    toast({ message: `已创建 ${r.count} 个实验`, type: 'success' });
  } catch (e) { toast(e.message, true); }
  finally { stopHint(); btn.disabled = false; hint.textContent = ''; }
};

let cmpIds = [];
const cmpModal = document.getElementById('compare-modal');
const btnCompare = document.getElementById('btn-compare');
if (btnCompare) btnCompare.onclick = async () => {
  cmpIds = Array.from(document.querySelectorAll('.batch-check:checked')).map(x => Number(x.value));
  if (cmpIds.length < 2) return toast('至少勾选两个实验', true);
  cmpModal.style.display = 'flex';
  const body = document.getElementById('cmp-body');
  body.innerHTML = '<div class="empty">加载对比数据…</div>';
  try {
    const d = await api('/api/batch/compare?ids=' + cmpIds.join(','));
    const names = d.metric_names || [];
    const head = '<tr><th>实验</th><th>参数</th><th>状态</th>' + names.map(n => `<th>${esc(n)}</th>`).join('') + '</tr>';
    const rows = (d.rows || []).map(r => {
      const params = Object.entries(r.params || {}).map(([k, v]) => `${k}=${v}`).join(' & ');
      const cells = names.map(n => {
        const m = r.metrics[n];
        return `<td class="mono">${m ? esc(m.last ?? '—') : '—'}</td>`;
      }).join('');
      return `<tr><td><a href="/exp/${r.id}">${esc(r.title)}</a></td>
        <td class="tiny">${esc(params || '—')}</td>
        <td>${statusBadge(r.run_status || r.status)}</td>${cells}</tr>`;
    }).join('');
    body.innerHTML = names.length || rows
      ? `<table class="mt"><thead>${head}</thead><tbody>${rows}</tbody></table>`
      : '<div class="empty">这些实验还没有可比对的指标，先运行几次再看。</div>';
  } catch (e) { body.innerHTML = `<div class="empty" style="color:var(--err)">${esc(e.message)}</div>`; }
};
function closeCompare() { cmpModal.style.display = 'none'; document.getElementById('btn-compare').focus(); }
document.getElementById('cmp-close').onclick = closeCompare;
cmpModal.onclick = e => { if (e.target === cmpModal) closeCompare(); };
document.addEventListener('keydown', e => { if (e.key === 'Escape' && cmpModal.style.display !== 'none') closeCompare(); });
document.getElementById('cmp-retry').onclick = async () => {
  const hostId = Number(document.getElementById('cmp-host').value);
  if (!hostId) return toast('请先在「服务器」页添加一台服务器', true);
  if (!await confirmDanger({
    title: '批量续跑', level: 'warn', confirmText: '开始续跑',
    message: '只对失败 / 失联 / 已停止且已有代码的实验重新入队。',
    consequences: ['符合条件的实验将重新排队运行']
  })) return;
  const btn = document.getElementById('cmp-retry');
  const hint = document.getElementById('cmp-hint');
  btn.disabled = true; hint.textContent = '提交中…'; startHint(hint, '提交中…');
  try {
    const r = await api('/api/batch/retry-failed', { method: 'POST', body: { ids: cmpIds, host_id: hostId } });
    toast(`已续跑 ${r.started.length} 项，跳过 ${r.skipped.length} 项`);
    if (r.started.length) { cmpModal.style.display = 'none'; reloadPreservingScroll(); }
    else hint.textContent = `跳过：${r.skipped.map(x => `#${x.id} ${x.reason}`).join('；')}`;
  } catch (e) { toast(e.message, true); }
  finally { stopHint(); btn.disabled = false; }
};

document.getElementById('btn-create').onclick = async () => {
  const title = document.getElementById('new-title').value.trim();
  const innovation = ta.value.trim();
  if (innovation.length < 10) return toast('创新点至少写 10 个字', true);
  const btn = document.getElementById('btn-create');
  btn.disabled = true; btn.textContent = '创建中…'; startHint(btn, '创建中…');
  try {
    const r = await api('/api/experiments', {
      method: 'POST',
      body: { title, innovation, template_id: templateSel.value, project_id: Number(projectSel.value) || 0 }
    });
    location.href = '/exp/' + r.id;
  } catch (e) {
    stopHint();
    toast(e.message, true);
    btn.disabled = false; btn.textContent = '创建实验 →';
  }
};

(function () {
  const list = document.getElementById('exp-list');
  if (!list) return;
  list.addEventListener('click', async e => {
    const btn = e.target.closest('[data-del-exp]');
    if (!btn) return;
    e.preventDefault();
    const row = btn.closest('.home-exp-card');
    const id = btn.dataset.delExp;
    const title = (row && row.dataset.title) || ('实验 #' + id);
    const ok = await confirmDanger({
      title: '删除实验',
      message: '即将删除实验「' + title + '」。',
      consequences: ['运行记录、指标与日志', '审计轨迹、分享链接与访客批注'],
      requireText: title,
      confirmText: '删除实验'
    });
    if (!ok) return;
    btn.disabled = true; btn.textContent = '待删除…';
    runUndoable('5 秒后删除「' + title + '」，点「撤销」可取消', async () => {
      btn.textContent = '删除中…';
      try {
        await api('/api/experiments/' + id, { method: 'DELETE', keepalive: true });
      } catch (err) {
        btn.disabled = false; btn.textContent = '×';
        throw err;
      }
      const group = row.closest('.project-group');
      row.remove();
      if (group && !group.querySelector('.home-exp-card')) group.remove();
      toast({ message: '实验已删除', type: 'success' });
    }, {
      duration: 5000,
      cancelMessage: '已撤销删除',
      onCancel: () => { btn.disabled = false; btn.textContent = '×'; },
      auditAction: 'ui_undo_delete_exp'
    });
  });
})();

(function () {
  const inp = document.getElementById('exp-search');
  const sel = document.getElementById('exp-status');
  const proj = document.getElementById('exp-project');
  const arch = document.getElementById('exp-archived');
  const items = Array.from(document.querySelectorAll('#exp-list .home-exp-card'));
  const groups = Array.from(document.querySelectorAll('#exp-list .project-group'));
  if (!inp) return;
  function apply() {
    const q = inp.value.trim().toLowerCase();
    const st = sel.value;
    const showArch = arch.checked;
    const projectId = proj ? proj.value : '';
    items.forEach(el => {
      const matchQ = !q || (el.dataset.title || '').toLowerCase().includes(q) ||
                     (el.dataset.tags || '').toLowerCase().includes(q) ||
                     (el.dataset.id || '').includes(q);
      const matchSt = !st || el.dataset.status === st;
      const matchProj = !projectId || el.dataset.projectId === projectId;
      const matchArch = showArch || el.dataset.archived !== '1';
      el.style.display = (matchQ && matchSt && matchProj && matchArch) ? '' : 'none';
    });
    groups.forEach(g => {
      const visible = Array.from(g.querySelectorAll('.home-exp-card')).some(el => el.style.display !== 'none');
      g.style.display = visible ? '' : 'none';
    });
  }
  const FK = 'rekit-exp-filters';
  function saveFilters() {
    try {
      sessionStorage.setItem(FK, JSON.stringify({
        q: inp.value, st: sel ? sel.value : '', p: proj ? proj.value : '', a: !!(arch && arch.checked)
      }));
    } catch (e) { /* noop */ }
  }
  function restoreFilters() {
    try {
      const raw = sessionStorage.getItem(FK);
      if (!raw) return;
      const f = JSON.parse(raw);
      inp.value = f.q || '';
      if (sel && f.st) sel.value = f.st;
      if (proj && f.p) proj.value = f.p;
      if (arch) arch.checked = !!f.a;
    } catch (e) { /* noop */ }
  }
  restoreFilters();
  const params = new URLSearchParams(location.search);
  const urlProject = params.get('project_id');
  const urlStatus = params.get('status');
  if (urlProject && proj) proj.value = urlProject;
  if (urlStatus && sel) sel.value = urlStatus;
  function changed() { apply(); saveFilters(); }
  inp.oninput = changed;
  if (sel) sel.onchange = changed;
  if (arch) arch.onchange = changed;
  if (proj) proj.onchange = changed;
  apply();
})();
