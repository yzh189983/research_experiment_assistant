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
  if (show) createPanel.scrollIntoView({ behavior: scrollAnim(), block: 'start' });
};
const onbCreate = document.getElementById('onb-create');
if (onbCreate) onbCreate.onclick = () => {
  if (toggleCreate && createPanel.style.display === 'none') toggleCreate.click();
};
// F2：⌘K「新建实验」动作跳到 /?new=1，直接展开创建面板
try {
  if (createPanel && new URLSearchParams(location.search).get('new') === '1'
      && createPanel.style.display === 'none' && toggleCreate) {
    toggleCreate.click();
  }
} catch (e) { /* 旧浏览器忽略 */ }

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
    // 有会话的写请求要带 CSRF token，裸 fetch 不带会被 403「页面已过期」
    const tok = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
    const r = await fetch('/api/extract', {
      method: 'POST',
      headers: tok ? { 'X-CSRF-Token': tok } : {},
      body: fd,
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || `读取失败 ${r.status}`);
    ta.value = d.text;
    document.getElementById('file-name').textContent = d.name;
    document.getElementById('file-meta').textContent = `${fmt.count(d.chars)} 字 · ${(file.size / 1024).toFixed(0)} KB`;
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

/* ---------- baseline 代码（可选）：单文件 / 多文件 / 整个文件夹 / zip ---------- */
const codeInput = document.getElementById('code-input');
const dirInput = document.getElementById('dir-input');
const codeChip = document.getElementById('code-chip');
const CODE_EXT = new Set(['.py', '.ipynb', '.md', '.markdown', '.txt', '.json', '.yaml',
  '.yml', '.toml', '.cfg', '.ini', '.sh', '.bash', '.r', '.jl', '.cpp', '.cc', '.c',
  '.h', '.hpp', '.java', '.js', '.ts', '.vue', '.sql', '.csv', '.tsv', '.zip']);
const SKIP_DIR = new Set(['.git', '__MACOSX', '__pycache__', '.idea', '.vscode',
  'node_modules', '.venv', 'venv', 'dist', 'build']);

// {file, rel}：rel 是相对路径，选文件夹时来自 webkitRelativePath
let baselineFiles = [];

function _relOf(f) {
  return String(f.webkitRelativePath || f.name || '').replace(/^\.\//, '').replace(/^\/+/, '');
}
function _codePickable(rel) {
  const parts = rel.split('/').filter(Boolean);
  if (!parts.length) return false;
  if (parts.some(p => SKIP_DIR.has(p) || p.startsWith('.'))) return false;
  const i = rel.lastIndexOf('.');
  return i >= 0 && CODE_EXT.has(rel.slice(i).toLowerCase());
}

function renderCodeChip() {
  if (!codeChip) return;
  if (!baselineFiles.length) { codeChip.hidden = true; return; }
  const total = baselineFiles.reduce((n, x) => n + x.file.size, 0);
  const rels = baselineFiles.map(x => x.rel);
  const isDir = rels.every(r => r.includes('/') && r.split('/')[0] === rels[0].split('/')[0]);
  document.getElementById('code-name').textContent = isDir
    ? `${rels[0].split('/')[0]}/ · ${rels.length} 个文件`
    : baselineFiles.length === 1 ? rels[0] : `${rels.length} 个文件`;
  document.getElementById('code-meta').textContent =
    total >= 1024 * 1024 ? `${(total / 1024 / 1024).toFixed(2)} MB`
      : total >= 1024 ? `${(total / 1024).toFixed(0)} KB` : `${total} B`;
  codeChip.hidden = false;
  if (typeof updateCreateSummary === 'function') updateCreateSummary();
}

function setBaselinePick(list) {
  const picked = [];
  let skipped = 0;
  Array.from(list || []).forEach(f => {
    const rel = _relOf(f);
    if (rel && _codePickable(rel)) picked.push({ file: f, rel });
    else skipped++;
  });
  const tip = document.getElementById('code-tip');
  if (!picked.length) {
    toast('这些文件里没有可上传的代码（支持 .py/.ipynb/.zip 等）', true);
    return;
  }
  baselineFiles = picked;
  renderCodeChip();
  const root = picked[0].rel.includes('/') ? picked[0].rel.split('/')[0] + '/' : '';
  tip.textContent = root
    ? `已选文件夹 ${root}，保留原目录结构${skipped ? `；跳过 ${skipped} 个非代码文件` : ''}`
    : skipped ? `跳过 ${skipped} 个非代码文件`
      : '上传后生成方案与代码时以它为改造起点（不是在它之外另写一套）。';
}

if (codeInput) {
  document.getElementById('btn-pick-code').onclick = () => codeInput.click();
  codeInput.onchange = () => {
    setBaselinePick(codeInput.files);
    codeInput.value = '';  // 允许再次选同一个文件
  };
  if (dirInput) {
    document.getElementById('btn-pick-dir').onclick = () => dirInput.click();
    dirInput.onchange = () => {
      setBaselinePick(dirInput.files);
      dirInput.value = '';
    };
  }
  document.getElementById('btn-clear-code').onclick = () => {
    baselineFiles = [];
    renderCodeChip();
    if (typeof updateCreateSummary === 'function') updateCreateSummary();
  };
}

async function uploadBaseline(eid) {
  const fd = new FormData();
  // 相对路径放进字段名，后端据此还原 src/model.py 这种层级
  baselineFiles.forEach(({ file, rel }) => fd.append('file:' + rel, file, file.name));
  const tok = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
  const res = await fetch(`/api/experiments/${eid}/baseline`, {
    method: 'POST',
    headers: tok ? { 'X-CSRF-Token': tok } : {},
    body: fd,
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(d.error || `上传失败 ${res.status}`);
  return d;
}

let TEMPLATES = window.__PAGE__.templates || [];
const projectSel = document.getElementById('project-select');
const templateSel = document.getElementById('template-select');

// F11：内置模板 + 当前项目的自定义模板（选了项目后动态刷新）
async function loadTemplates() {
  if (!templateSel) return;
  const pid = Number(projectSel && projectSel.value) || 0;
  try {
    const list = await api('/api/templates' + (pid ? '?project_id=' + pid : ''));
    if (Array.isArray(list)) TEMPLATES = list;
  } catch { return; }
  const keep = templateSel.value;
  const builtin = TEMPLATES.filter(t => !t.custom);
  const own = TEMPLATES.filter(t => t.custom);
  const opt = t => `<option value="${esc(t.id)}">${esc(t.name)}${t.has_content ? '（含方案/代码/判据）' : ''}</option>`;
  templateSel.innerHTML = '<option value="">— 不使用模板 —</option>'
    + (builtin.length ? `<optgroup label="内置模板">${builtin.map(opt).join('')}</optgroup>` : '')
    + (own.length ? `<optgroup label="项目模板">${own.map(opt).join('')}</optgroup>` : '');
  if (TEMPLATES.some(t => t.id === keep)) templateSel.value = keep;
  renderTemplateParams(TEMPLATES.find(t => t.id === templateSel.value));
}
if (projectSel) projectSel.addEventListener('change', loadTemplates);
loadTemplates();

// F21：模板参数化 —— 从 {{占位符}} 自动生成「填参数」小表单
const tplParamBox = document.getElementById('template-params');

function renderTemplateParams(t) {
  if (!tplParamBox) return;
  const keys = (t && t.placeholders) || [];
  if (!keys.length) { tplParamBox.style.display = 'none'; tplParamBox.innerHTML = ''; return; }
  const old = collectTemplateParams();
  tplParamBox.innerHTML = `<div class="tpl-params-head">模板参数 <em class="faint">留空则保留 {{占位符}}</em></div>`
    + `<div class="tpl-params-grid">${keys.map(k => `
        <label class="tpl-param"><span>${esc(k)}</span>
          <input type="text" data-tpl-param="${esc(k)}" value="${esc(old[k] || '')}"
                 placeholder="{{${esc(k)}}}">
        </label>`).join('')}</div>`;
  tplParamBox.style.display = '';
}

function collectTemplateParams() {
  const out = {};
  if (!tplParamBox) return out;
  tplParamBox.querySelectorAll('[data-tpl-param]').forEach(el => {
    const v = (el.value || '').trim();
    if (v) out[el.dataset.tplParam] = v;
  });
  return out;
}

templateSel.onchange = async () => {
  const t = TEMPLATES.find(x => x.id === templateSel.value);
  if (!t) { renderTemplateParams(null); return; }
  if (ta.value.trim() && !await confirmDanger({
    title: '套用实验模板', level: 'warn', confirmText: '套用',
    message: `用「${t.name}」的内容替换当前创新点？`,
    consequences: ['当前创新点文本框会被覆盖']
  })) return;
  ta.value = t.innovation;
  const titleEl = document.getElementById('new-title');
  if (!titleEl.value.trim()) titleEl.value = t.name;
  renderTemplateParams(t);
  const tip = document.getElementById('template-tip');
  const ph = (t.placeholders || []).length;
  if (tip) tip.textContent = t.has_content
    ? `所选模板会带出：实验方案 · 代码骨架 · 预注册判据${ph ? `（含 ${ph} 个可填参数）` : ''}`
    : '';
  // 模板里的占位符直接体现在创新点输入框，选了就提醒填参数
  if (ph) tplParamBox.classList.add('flash');
  setTimeout(() => tplParamBox.classList.remove('flash'), 700);
};

document.getElementById('btn-toggle-batch').onclick = () => {
  const p = document.getElementById('batch-panel');
  const adv = document.getElementById('create-advanced');
  if (p.style.display === 'none' && adv) adv.open = true;
  p.style.display = p.style.display === 'none' ? '' : 'none';
  if (p.style.display !== 'none') {
    const ta2 = document.getElementById('batch-params');
    if (ta2) ta2.focus();
  }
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
        // F21：模板占位符先填空表单；参数矩阵里同名键逐组覆盖
        template_params: collectTemplateParams(),
        ...execTargetPayload(), ...placementPayload(),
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
let cmpData = null;
let cmpTopOnly = false;
const cmpModal = document.getElementById('compare-modal');
const cmpTools = document.getElementById('cmp-tools');
const btnCompare = document.getElementById('btn-compare');

function cmpValue(row, name) {
  const m = (row.metrics || {})[name];
  if (!m) return null;
  const v = m.mean != null ? m.mean : m.last;
  return (v == null || !Number.isFinite(Number(v))) ? null : Number(v);
}

/* ---------- A4：散点（两个指标） + 平行坐标（多维） ---------- */
function cmpScatterSvg(rows, xName, yName, tops) {
  const pts = (rows || []).map(r => ({ r, x: cmpValue(r, xName), y: cmpValue(r, yName) }))
    .filter(p => p.x != null && p.y != null);
  if (pts.length < 2) return '';
  const xs = pts.map(p => p.x), ys = pts.map(p => p.y);
  const x0 = Math.min(...xs), x1 = Math.max(...xs);
  const y0 = Math.min(...ys), y1 = Math.max(...ys);
  const W = 420, H = 190, pad = { l: 44, r: 12, t: 12, b: 30 };
  const px = v => pad.l + ((v - x0) / ((x1 - x0) || 1)) * (W - pad.l - pad.r);
  const py = v => pad.t + (1 - (v - y0) / ((y1 - y0) || 1)) * (H - pad.t - pad.b);
  const dots = pts.map(p => {
    const top = tops.indexOf(p.r.id) >= 0;
    return `<circle cx="${px(p.x).toFixed(1)}" cy="${py(p.y).toFixed(1)}" r="${top ? 5 : 3.4}"
        fill="${top ? '#0F5F46' : '#8AA79B'}" fill-opacity="${top ? 0.95 : 0.6}"
        stroke="${top ? '#0F5F46' : 'none'}" stroke-width="1">
        <title>${esc(p.r.title)}：${esc(xName)}=${esc(p.x)} / ${esc(yName)}=${esc(p.y)}</title></circle>`;
  }).join('');
  return `<figure class="cmp-chart">
    <figcaption class="tiny faint">散点：横轴 ${esc(xName)} · 纵轴 ${esc(yName)}（深色为 Top-3，悬停看实验名）</figcaption>
    <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="指标散点图">
      <line x1="${pad.l}" y1="${H - pad.b}" x2="${W - pad.r}" y2="${H - pad.b}" stroke="#E9E7DE"/>
      <line x1="${pad.l}" y1="${pad.t}" x2="${pad.l}" y2="${H - pad.b}" stroke="#E9E7DE"/>
      <text x="${pad.l}" y="${H - 8}" font-size="9" fill="#7A7A72">${esc(x0.toFixed(3))}</text>
      <text x="${W - pad.r}" y="${H - 8}" font-size="9" fill="#7A7A72" text-anchor="end">${esc(x1.toFixed(3))}</text>
      <text x="${pad.l - 4}" y="${H - pad.b}" font-size="9" fill="#7A7A72" text-anchor="end">${esc(y0.toFixed(3))}</text>
      <text x="${pad.l - 4}" y="${pad.t + 8}" font-size="9" fill="#7A7A72" text-anchor="end">${esc(y1.toFixed(3))}</text>
      ${dots}
    </svg>
  </figure>`;
}

function cmpParallelSvg(rows, names, tops) {
  const dims = (names || []).slice(0, 5);
  if (dims.length < 2 || (rows || []).length < 2) return '';
  const W = 420, H = 170, pad = { l: 8, r: 8, t: 14, b: 22 };
  const ranges = dims.map(n => {
    const vs = (rows || []).map(r => cmpValue(r, n)).filter(v => v != null);
    return { n, lo: Math.min(...vs), hi: Math.max(...vs), any: vs.length };
  }).filter(d => d.any);
  if (ranges.length < 2) return '';
  const stepX = (W - pad.l - pad.r) / (ranges.length - 1);
  const posX = i => pad.l + i * stepX;
  const posY = (i, v) => {
    const d = ranges[i];
    const t = (v - d.lo) / ((d.hi - d.lo) || 1);
    return pad.t + (1 - t) * (H - pad.t - pad.b);
  };
  const axis = ranges.map((d, i) => {
    const x = posX(i);
    const label = `<text x="${x}" y="${H - 6}" font-size="9" fill="#7A7A72"
        text-anchor="${i === 0 ? 'start' : (i === ranges.length - 1 ? 'end' : 'middle')}">${esc(d.n)}</text>`;
    return `<line x1="${x}" y1="${pad.t}" x2="${x}" y2="${H - pad.b}" stroke="#E9E7DE"/>${label}`;
  }).join('');
  const lines = (rows || []).map(r => {
    const vals = ranges.map((d, i) => ({ i, v: cmpValue(r, d.n) })).filter(o => o.v != null);
    if (vals.length < 2) return '';
    const top = tops.indexOf(r.id) >= 0;
    const d = vals.map((o, k) => `${k ? 'L' : 'M'}${posX(o.i).toFixed(1)},${posY(o.i, o.v).toFixed(1)}`).join(' ');
    return `<path d="${d}" fill="none" stroke="${top ? '#0F5F46' : '#B9C7C0'}"
      stroke-width="${top ? 1.8 : 1.1}" stroke-opacity="${top ? 0.95 : 0.8}">
      <title>${esc(r.title)}</title></path>`;
  }).join('');
  return `<figure class="cmp-chart">
    <figcaption class="tiny faint">平行坐标：每根竖轴一个指标（各自归一化），一条线一个实验；深色为 Top-3</figcaption>
    <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="多指标平行坐标图">${axis}${lines}</svg>
  </figure>`;
}

function cmpTopIds() {
  if (!cmpData) return [];
  const name = document.getElementById('cmp-metric').value;
  const dir = document.getElementById('cmp-dir').value;
  const filled = (cmpData.rows || [])
    .map(r => ({ id: r.id, v: cmpValue(r, name) }))
    .filter(x => x.v != null);
  filled.sort((a, b) => (dir === 'max' ? b.v - a.v : a.v - b.v));
  return filled.slice(0, 3).map(x => x.id);
}

function renderCompare() {
  const body = document.getElementById('cmp-body');
  if (!cmpData) return;
  const names = cmpData.metric_names || [];
  const target = document.getElementById('cmp-metric').value || names[0] || '';
  const dir = document.getElementById('cmp-dir').value;
  const tops = cmpTopIds();
  const vals = (cmpData.rows || []).map(r => cmpValue(r, target)).filter(v => v != null);
  const lo = vals.length ? Math.min(...vals) : 0;
  const hi = vals.length ? Math.max(...vals) : 1;
  const hint = document.getElementById('cmp-top3-hint');
  hint.textContent = target
    ? `按 ${target}（${dir === 'max' ? '越大越好' : '越小越好'}）排序，共 ${cmpData.rows.length} 组${cmpTopOnly ? '，仅显示前 3' : ''}`
    : '';
  const head = '<tr><th>实验</th><th>参数</th><th>状态</th>'
    + names.map(n => `<th>${esc(n)}${n === target ? ' ★' : ''}</th>`).join('') + '<th></th></tr>';
  const visible = cmpTopOnly ? (cmpData.rows || []).filter(r => tops.includes(r.id)) : (cmpData.rows || []);
  const rows = visible.map(r => {
    const params = Object.entries(r.params || {}).map(([k, v]) => `${k}=${v}`).join(' & ');
    const cells = names.map(n => {
      const v = cmpValue(r, n);
      if (v == null) return '<td class="mono">—</td>';
      let bg = '';
      if (n === target && hi > lo) {
        const t = (v - lo) / (hi - lo);
        const good = dir === 'max' ? t : 1 - t;
        bg = ` style="background:rgba(47,110,90,${(0.06 + good * 0.22).toFixed(3)})"`;
      }
      return `<td class="mono"${bg}>${esc(v)}</td>`;
    }).join('');
    const rank = tops.indexOf(r.id);
    return `<tr class="${rank >= 0 ? 'cmp-top' : ''}">
      <td><a href="/exp/${r.id}">${esc(r.title)}</a>${rank >= 0 ? ` <span class="pill sm ok">Top${rank + 1}</span>` : ''}</td>
      <td class="tiny">${esc(params || '—')}</td>
      <td>${statusBadge(r.run_status || r.status)}</td>${cells}
      <td>${Object.keys(r.params || {}).length ? `<button class="btn ghost sm cmp-reuse" data-eid="${r.id}">复用组合</button>` : ''}</td>
    </tr>`;
  }).join('');
  // A2：批量对比同样过可比性门禁——不可比时不假装「最优组」有意义
  const comp = cmpData.comparability || {};
  const bad = comp.level === 'blocker';
  const factors = (comp.factors || []).filter(f => !f.ok && f.severity !== 'info');
  const compHtml = (comp.level === 'blocker' || comp.level === 'warn')
    ? `<div class="dv-warn" role="status" style="margin:0 0 10px">
         <b>${bad ? '⚠ 这些实验不可直接比较' : '⚠ 可比性有保留'}</b>
         ${cmpData.blocked_reason ? `<div class="tiny">${esc(cmpData.blocked_reason)}</div>` : ''}
         ${factors.slice(0, 6).map(f => `<div class="tiny">${esc(f.label)}：${esc(f.why || '')}
           <span class="faint">→ ${esc(f.suggestion || '')}</span></div>`).join('')}
         ${bad ? '<div class="tiny faint">表格与排名照常展示，但不做显著性结论：不可比的数字排名只会误导。</div>' : ''}
       </div>`
    : '';
  // A4：表格之外再给两个能看清「分布 / 多维权衡」的视图
  const xSel = document.getElementById('cmp-xmetric');
  const xName = (xSel && xSel.value) || names.find(n => n !== target) || target;
  const chartsHtml = names.length >= 2
    ? `<div class="cmp-charts">${cmpScatterSvg(visible, xName, target, tops)}${cmpParallelSvg(visible, names, tops)}</div>`
    : '';
  body.innerHTML = names.length || rows.length
    ? `${compHtml}${chartsHtml}<table class="mt"><thead>${head}</thead><tbody>${rows}</tbody></table>`
    : '<div class="empty">这些实验还没有可比对的指标，先运行几次再看。</div>';
  body.querySelectorAll('.cmp-reuse').forEach(btn => {
    btn.onclick = async () => {
      const row = (cmpData.rows || []).find(r => r.id === Number(btn.dataset.eid));
      if (!row) return;
      btn.disabled = true;
      try {
        const r = await api('/api/experiments/batch', {
          method: 'POST',
          body: {
            params: row.params,
            innovation: '参数复用：' + row.title + '，沿用对比表中该组的参数配置，继续验证同一假设与判据是否稳定。',
            title_prefix: row.title + ' · 复用',
            project_id: row.project_id || 0
          }
        });
        toast(`已按该组合创建 ${r.count} 个实验`);
        if (r.ids && r.ids.length) location.href = '/exp/' + r.ids[0];
      } catch (e) { toast(e.message, true); btn.disabled = false; }
    };
  });
}

const btnCmpShare = document.getElementById('cmp-share');
if (btnCmpShare) btnCmpShare.onclick = async () => {
  if (!cmpIds || cmpIds.length < 2) return toast('至少勾选两个实验', true);
  const metric = document.getElementById('cmp-metric').value;
  if (!metric) return toast('这些实验还没有可比对的指标', true);
  btnCmpShare.disabled = true;
  try {
    const r = await api('/api/batch/share', {
      method: 'POST',
      body: { ids: cmpIds, metric, direction: document.getElementById('cmp-dir').value }
    });
    const hint = document.getElementById('cmp-top3-hint');
    if (hint) hint.textContent = r.text || '已播报';
    toast('已播报扫描结论');
  } catch (e) { toast(e.message, true); }
  btnCmpShare.disabled = false;
};

let cmpOpener = null;
if (btnCompare) btnCompare.onclick = async () => {
  cmpIds = Array.from(document.querySelectorAll('.batch-check:checked')).map(x => Number(x.value));
  if (cmpIds.length < 2) return toast('至少勾选两个实验', true);
  cmpOpener = document.activeElement;
  cmpModal.style.display = 'flex';
  // T35：弹窗打开后把焦点移进去，Esc 关闭时再还回触发按钮
  const firstFocus = cmpModal.querySelector('button:not([disabled]), select:not([disabled]), [href]');
  if (firstFocus) firstFocus.focus();
  const body = document.getElementById('cmp-body');
  body.innerHTML = '<div class="empty">加载对比数据…</div>';
  cmpTopOnly = false;
  document.getElementById('cmp-top3').classList.remove('active');
  try {
    const d = await api('/api/batch/compare?ids=' + cmpIds.join(','));
    cmpData = d;
    const names = d.metric_names || [];
    document.getElementById('cmp-metric').innerHTML = names.map(n => `<option>${esc(n)}</option>`).join('');
    const xSel = document.getElementById('cmp-xmetric');
    if (xSel) {
      xSel.innerHTML = names.map(n => `<option>${esc(n)}</option>`).join('');
      if (names.length > 1) xSel.value = names[1];
    }
    cmpTools.style.display = names.length ? 'flex' : 'none';
    renderCompare();
  } catch (e) { body.innerHTML = `<div class="empty" style="color:var(--err)">${esc(e.message)}</div>`; }
};
['cmp-metric', 'cmp-dir', 'cmp-xmetric'].forEach(id => {
  const el = document.getElementById(id);
  if (el) el.addEventListener('change', () => { if (cmpData) renderCompare(); });
});
document.getElementById('cmp-top3').onclick = () => {
  cmpTopOnly = !cmpTopOnly;
  document.getElementById('cmp-top3').classList.toggle('active', cmpTopOnly);
  renderCompare();
};
// U9：对比图导出（不新增模板节点，直接挂到工具栏）
if (cmpTools && !document.getElementById('cmp-export')) {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'btn sm quiet';
  b.id = 'cmp-export';
  b.textContent = '导出图';
  b.title = '把当前对比图存成 PNG';
  b.onclick = () => {
    const cv = document.querySelector('#cmp-body canvas');
    if (cv && typeof exportCanvasPng === 'function') exportCanvasPng(cv, 'compare');
    else toast('当前没有可导出的图', true);
  };
  cmpTools.appendChild(b);
}
function closeCompare() {
  cmpModal.style.display = 'none';
  // 打开它的按钮可能已随勾选状态隐藏，退回焦到仍然可见的那个
  const back = (cmpOpener && cmpOpener.offsetParent) ? cmpOpener : document.getElementById('btn-compare');
  if (back && back.offsetParent && back.focus) back.focus();
}
document.getElementById('cmp-close').onclick = closeCompare;
cmpModal.onclick = e => { if (e.target === cmpModal) closeCompare(); };
document.addEventListener('keydown', e => {
  if (cmpModal.style.display === 'none') return;
  if (e.key === 'Escape') { closeCompare(); return; }
  // T35：Tab 焦点限制在弹窗内，避免跑到背后的列表上
  trapDrawerFocus(cmpModal, e);
});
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

let pendingIdeaId = 0;

/* H1：从项目「想法池」点「转为实验」进来时，只预填标题 / 正文 / 文献，不生成方案或代码 */
(function prefillFromIdea() {
  let prefill = null;
  try { prefill = JSON.parse(sessionStorage.getItem('rekit.ideaPrefill') || 'null'); } catch (_) {}
  if (!prefill) return;
  sessionStorage.removeItem('rekit.ideaPrefill');
  pendingIdeaId = Number(prefill.idea_id) || 0;
  const titleEl = document.getElementById('new-title');
  if (titleEl) titleEl.value = prefill.title || '';
  if (ta) ta.value = prefill.innovation || '';
  if (prefill.project_id && projectSel) {
    projectSel.value = String(prefill.project_id);
    projectSel.dispatchEvent(new Event('change'));
  }
  if (typeof openCreatePanel === 'function') openCreatePanel();
  if (createPanel) {
    const note = document.createElement('div');
    note.className = 'tiny';
    note.id = 'idea-prefill-note';
    note.style.marginTop = '6px';
    note.textContent = `来自研究想法 #${prefill.idea_id}：创建实验后会挂回原想法`
      + ((prefill.refs || []).length ? `并带上 ${prefill.refs.length} 篇关联文献` : '');
    if (titleEl && titleEl.parentElement) titleEl.parentElement.appendChild(note);
  }
})();

document.getElementById('btn-create').onclick = async () => {
  const title = document.getElementById('new-title').value.trim();
  const innovation = ta.value.trim();
  if (typeof validateCreateFields === 'function') validateCreateFields(true);
  if (innovation.length < 10) {
    if (ta && ta.focus) ta.focus();
    return toast('创新点至少写 10 个字', true);
  }
  const btn = document.getElementById('btn-create');
  btn.disabled = true; btn.textContent = '创建中…'; startHint(btn, '创建中…');
  try {
    const r = await api('/api/experiments', {
      method: 'POST',
      body: { title, innovation, template_id: templateSel.value,
              project_id: Number(projectSel.value) || 0,
              template_params: collectTemplateParams(),
              ...execTargetPayload(), ...placementPayload() }
    });
    if (baselineFiles.length) {
      btn.textContent = '上传 baseline…';
      try {
        const ud = await uploadBaseline(r.id);
        toast(`baseline 已上传（${ud.count} 个文件），生成方案时会以它为起点`);
      } catch (e) {
        // 实验已经建好了，不能因为代码没传上去就丢掉它：提示后照常进实验页
        toast('实验已创建，但 baseline 上传失败：' + e.message, true);
        await new Promise(res => setTimeout(res, 1600));
      }
    }
    // H1：想法转实验——回填状态并把文献挂到实验上（失败不阻塞创建结果）
    if (pendingIdeaId) {
      try {
        await api(`/api/ideas/${pendingIdeaId}/promote`, {
          method: 'POST', body: { experiment_id: r.id }
        });
      } catch (e) {
        toast('实验已创建，但没能挂回原想法：' + e.message, true);
        await new Promise(res => setTimeout(res, 1200));
      }
    }
    // 实验已经建成，草稿使命结束：静默清掉，避免下次误以为还没创建
    api('/api/experiment-drafts', { method: 'DELETE' }).catch(() => {});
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

/* ---------------- R1：首页实验列表的筛选 / 分页全部走服务端 ----------------
   服务端首屏已按 URL 筛选并只取 20 条；筛选项变化后重新请求 API 并替换 #exp-list，
   不再遍历 DOM 隐藏卡片。URL 同步 q / status / project_id / archived，可刷新、分享、返回。 */
(function () {
  const list = document.getElementById('exp-list');
  if (!list) return;
  const inp = document.getElementById('exp-search');
  const sel = document.getElementById('exp-status');
  const proj = document.getElementById('exp-project');
  const arch = document.getElementById('exp-archived');
  const moreWrap = document.getElementById('exp-more-wrap');
  const moreBtn = document.getElementById('exp-load-more');
  const emptyBox = document.getElementById('exp-empty-filter');
  if (!inp) return;
  const pageSize = parseInt(list.dataset.pageSize, 10) || 20;
  const FK = 'rekit-exp-filters';
  let seq = 0;
  let loaded = list.querySelectorAll('.home-exp-card').length;
  let total = moreBtn ? (parseInt(moreBtn.dataset.total, 10) || loaded) : loaded;
  let groupCounts = {};
  let lastGroups = {};

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function currentFilters() {
    return {
      q: inp.value.trim(),
      status: sel ? sel.value : '',
      project_id: proj ? proj.value : '',
      // UI 的「归档」勾上 = 连归档一起看（服务端 archived=1 的语义）
      archived: !!(arch && arch.checked)
    };
  }

  function apiQuery(f, offset, withTotal) {
    const p = new URLSearchParams();
    p.set('limit', String(pageSize));
    p.set('offset', String(offset));
    if (f.q) p.set('q', f.q);
    if (f.status) p.set('status', f.status);
    if (f.project_id) p.set('project_id', f.project_id);
    // 未勾「归档」只看未归档；勾上则不传 archived（= 全部）
    if (!f.archived) p.set('archived', '0');
    if (withTotal) p.set('with_total', '1');
    return p.toString();
  }

  function urlQuery(f) {
    const p = new URLSearchParams(location.search);
    ['q', 'status', 'project_id', 'archived'].forEach(k => p.delete(k));
    if (f.q) p.set('q', f.q);
    if (f.status) p.set('status', f.status);
    if (f.project_id) p.set('project_id', f.project_id);
    if (f.archived) p.set('archived', '1');
    const qs = p.toString();
    return qs ? '?' + qs : location.pathname;
  }

  function saveFilters(f) {
    try { sessionStorage.setItem(FK, JSON.stringify(f)); } catch (e) { /* noop */ }
  }

  function setInputs(f) {
    inp.value = f.q || '';
    if (sel) sel.value = f.status || '';
    if (proj) proj.value = f.project_id || '';
    if (arch) arch.checked = !!f.archived;
  }

  function filtersFromUrl() {
    const p = new URLSearchParams(location.search);
    return {
      q: (p.get('q') || '').trim(),
      status: p.get('status') || '',
      project_id: p.get('project_id') || '',
      archived: p.get('archived') === '1'
    };
  }

  function filtersFromSession() {
    try {
      const raw = sessionStorage.getItem(FK);
      if (!raw) return null;
      const f = JSON.parse(raw);
      return { q: f.q || '', status: f.st || '', project_id: f.p || '', archived: !!f.a };
    } catch (e) { return null; }
  }

  function hasUrlFilters() {
    const p = new URLSearchParams(location.search);
    return ['q', 'status', 'project_id', 'archived'].some(k => p.has(k));
  }

  function groupFor(pid, name) {
    let g = list.querySelector('.project-group[data-project-id="' + pid + '"]');
    if (g) return g;
    g = document.createElement('div');
    g.className = 'project-group';
    g.dataset.projectId = pid;
    const head = document.createElement('div');
    head.className = 'exp-group-head';
    head.innerHTML = pid
      ? `<a href="/project/${pid}" data-i18n-raw>${esc(name || '项目')}</a>`
      : '<span data-i18n="home.personalProject">个人项目</span>';
    const count = document.createElement('span');
    count.className = 'exp-group-count';
    count.textContent = '0';
    head.appendChild(count);
    const unit = document.createElement('span');
    unit.setAttribute('data-i18n', 'common.items');
    unit.textContent = '项';
    head.appendChild(unit);
    const grid = document.createElement('div');
    grid.className = 'home-exp-grid';
    g.append(head, grid);
    list.appendChild(g);
    return g;
  }

  function homeRunMeta(e) {
    // F1：与模板同一结构；「加载更多」渲染的新卡片也带最近一次正式运行
    if (!e.last_run_id) {
      return '<div class="home-exp-run" data-last-run=""><span class="home-exp-run-none" data-i18n="home.card.noRun">还没有运行</span></div>';
    }
    const t = e.last_run_at ? fmt.time(e.last_run_at) : '—';
    const st = e.last_run_status || '';
    const stLabel = (typeof statusLabel === 'function') ? statusLabel(st) : st;
    const hasMetric = e.last_metric_name && e.last_metric_value !== null && e.last_metric_value !== undefined;
    return '<div class="home-exp-run" data-last-run="' + esc(String(e.last_run_id)) + '">'
      + '<span class="home-exp-run-time">' + esc(t) + '</span>'
      + '<span class="home-exp-run-sep" aria-hidden="true">·</span>'
      + '<span class="home-exp-run-status st-' + esc(st) + '" data-i18n="status.' + esc(st) + '">' + esc(stLabel) + '</span>'
      + (hasMetric
        ? '<span class="home-exp-run-sep" aria-hidden="true">·</span>'
          + '<span class="home-exp-metric mono" data-i18n-raw>' + esc(e.last_metric_name) + ' '
          + Number(e.last_metric_value).toFixed(3) + '</span>'
        : '')
      + '</div>';
  }

  function cardHtml(e) {
    const tags = e.tags ? `<div class="home-exp-tags">${esc(e.tags)}</div>` : '';
    const del = e.project_role === 'owner'
      ? `<button class="home-exp-delete" type="button" data-del-exp="${e.id}" title="删除实验">×</button>`
      : '';
    return `<div class="home-exp-card" data-id="${e.id}" data-status="${esc(e.status)}"
      data-archived="${e.archived ? 1 : 0}" data-project-id="${e.project_id || 0}"
      data-project-role="${esc(e.project_role || '')}" data-tags="${esc(e.tags || '')}"
      data-title="${esc(e.title)}">
      <input type="checkbox" class="exp-pick" value="${e.id}" aria-label="选择实验 ${esc(e.title)}">
      <a class="home-exp-link" href="/exp/${e.id}">
        <div class="home-exp-top">
          <span class="home-exp-icon" data-i18n-raw>${esc(String(e.title || '·').slice(0, 1))}</span>
          <span class="badge ${esc(e.status_cls || 'idle')}"><i class="dot"></i>${esc(e.status_label || e.status)}</span>
          ${e.exec_target === 'local' ? '<span class="badge" title="跑在部署本应用的这台机器上">本机</span>' : ''}
        </div>
        <b data-i18n-raw>${esc(e.title)}</b>
        <small>No. ${String(e.id).padStart(3, '0')} · ${e.run_count || 0} <span data-i18n="common.runs">次运行</span> · ${esc(e.project_role || '')}</small>
        ${homeRunMeta(e)}
        ${tags}
      </a>${del}</div>`;
  }

  function paintGroupCounts() {
    list.querySelectorAll('.project-group').forEach(g => {
      const pid = g.dataset.projectId;
      const n = groupCounts[pid];
      const el = g.querySelector('.exp-group-count');
      if (el && n != null) el.textContent = String(n);
    });
    // 组头顺序与服务端 groupby 一致：按 project_id 升序（个人项目 0 在最前）
    const groups = Array.from(list.querySelectorAll('.project-group'));
    groups.sort((a, b) => (Number(a.dataset.projectId) || 0) - (Number(b.dataset.projectId) || 0));
    groups.forEach(g => list.appendChild(g));
  }

  function paintMore() {
    if (!moreWrap || !moreBtn) return;
    const remain = Math.max(0, total - loaded);
    moreWrap.hidden = remain <= 0;
    if (remain > 0) {
      moreBtn.dataset.offset = String(loaded);
      moreBtn.dataset.total = String(total);
      moreBtn.textContent = `加载更多（还有 ${remain} 条）`;
    }
    if (emptyBox) emptyBox.hidden = !(loaded === 0 && total === 0);
  }

  function renderReplace(rows, groups, totalCount) {
    list.innerHTML = '';
    groupCounts = groups || {};
    rows.forEach(e => {
      const grid = groupFor(e.project_id || 0, e.project_name).querySelector('.home-exp-grid');
      grid.insertAdjacentHTML('beforeend', cardHtml(e));
    });
    loaded = rows.length;
    total = totalCount == null ? loaded : totalCount;
    if (emptyBox) emptyBox.hidden = loaded !== 0;
    paintGroupCounts();
    paintMore();
    if (window.I18n && window.I18n.lang === 'en') window.I18n.apply();
  }

  function renderAppend(rows) {
    rows.forEach(e => {
      const grid = groupFor(e.project_id || 0, e.project_name).querySelector('.home-exp-grid');
      grid.insertAdjacentHTML('beforeend', cardHtml(e));
    });
    loaded += rows.length;
    paintGroupCounts();
    paintMore();
    if (window.I18n && window.I18n.lang === 'en') window.I18n.apply();
  }

  async function fetchList(offset, append) {
    const f = currentFilters();
    const mine = ++seq;
    saveFilters(f);
    try {
      const data = await api('/api/experiments?' + apiQuery(f, offset, true), { noCache: true });
      if (mine !== seq) return;         // 有更新的筛选请求了，丢弃旧结果
      const rows = (data && data.items) || [];
      lastGroups = (data && data.groups) || {};
      if (append) {
        groupCounts = lastGroups;
        renderAppend(rows);
      } else {
        renderReplace(rows, lastGroups, (data && data.total) || 0);
      }
    } catch (e) {
      toast(e.message || '加载失败', true);
    }
  }

  function refresh(push) {
    const f = currentFilters();
    saveFilters(f);
    const target = urlQuery(f);
    if (location.pathname + location.search !== target) {
      history[push ? 'pushState' : 'replaceState']({}, '', target);
    }
    fetchList(0, false);
  }

  // 初始化：URL 优先；URL 没有筛选参数时才恢复 sessionStorage
  let initial = filtersFromUrl();
  let needsFetch = false;
  if (!hasUrlFilters()) {
    const saved = filtersFromSession();
    if (saved) { setInputs(saved); initial = saved; needsFetch = true; }
  } else {
    setInputs(initial);
  }
  if (needsFetch) refresh(false);

  let timer = null;
  function changed(instant) {
    clearTimeout(timer);
    if (instant) { refresh(true); return; }
    timer = setTimeout(() => refresh(true), 250);
  }
  inp.oninput = () => changed(false);
  if (sel) sel.onchange = () => changed(true);
  if (arch) arch.onchange = () => changed(true);
  if (proj) proj.onchange = () => changed(true);
  window.addEventListener('popstate', () => {
    setInputs(filtersFromUrl());
    fetchList(0, false);
  });

  if (moreBtn) {
    moreBtn.addEventListener('click', async () => {
      if (moreBtn.disabled) return;
      moreBtn.disabled = true;
      const offset = parseInt(moreBtn.dataset.offset, 10) || loaded;
      const moreWrapEl = moreWrap;
      if (moreWrapEl && !document.getElementById('exp-skel')) {
        moreWrapEl.insertAdjacentHTML('beforebegin',
          '<div class="skel-row" id="exp-skel" aria-hidden="true">'
          + '<div class="skel-card"></div>'.repeat(4) + '</div>');
      }
      try {
        await fetchList(offset, true);
      } finally {
        const skel = document.getElementById('exp-skel');
        if (skel) skel.remove();
        moreBtn.disabled = false;
      }
    });
  }
})();

// E8：多选实验 → 跨实验对比（最多 5 个）
(function () {
  const toggle = document.getElementById('exp-pick-toggle');
  const bar = document.getElementById('pick-bar');
  const list = document.getElementById('exp-list');
  if (!toggle || !bar) return;
  const MAX = 5;
  const picked = new Set();
  const countEl = document.getElementById('pick-count');
  const goBtn = document.getElementById('pick-go');

  function paint() {
    countEl.textContent = picked.size;
    goBtn.disabled = picked.size < 2;
    document.querySelectorAll('.exp-pick').forEach(box => {
      const on = picked.has(Number(box.value));
      box.checked = on;
      box.disabled = !on && picked.size >= MAX;
    });
  }
  function enter() {
    document.body.classList.add('pick-mode');
    toggle.setAttribute('aria-pressed', 'true');
    bar.hidden = false;
    picked.clear();
    paint();
  }
  function exit() {
    document.body.classList.remove('pick-mode');
    toggle.setAttribute('aria-pressed', 'false');
    bar.hidden = true;
    picked.clear();
    document.querySelectorAll('.exp-pick').forEach(box => {
      box.checked = false; box.disabled = false;
    });
  }
  toggle.addEventListener('click', () => {
    if (document.body.classList.contains('pick-mode')) exit(); else enter();
  });
  document.getElementById('pick-cancel').addEventListener('click', exit);

  if (list) {
    list.addEventListener('change', e => {
      const box = e.target.closest('.exp-pick');
      if (!box) return;
      const id = Number(box.value);
      if (box.checked) {
        if (picked.size >= MAX) { box.checked = false; toast('最多同时比较 5 个实验', true); return; }
        picked.add(id);
      } else {
        picked.delete(id);
      }
      paint();
    });
    // 多选模式下点卡片本身也算勾选，避免误跳走
    list.addEventListener('click', e => {
      if (!document.body.classList.contains('pick-mode')) return;
      const box = e.target.closest('.exp-pick');
      if (box || e.target.closest('.home-exp-delete')) return;
      const card = e.target.closest('.home-exp-card');
      const link = e.target.closest('.home-exp-link');
      if (!card || !link) return;
      e.preventDefault();
      const cb = card.querySelector('.exp-pick');
      if (!cb || cb.disabled) { toast('最多同时比较 5 个实验', true); return; }
      cb.checked = !cb.checked;
      cb.dispatchEvent(new Event('change', { bubbles: true }));
    });
  }
  goBtn.addEventListener('click', () => {
    if (picked.size < 2) return;
    location.href = '/compare?ids=' + Array.from(picked).join(',');
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && document.body.classList.contains('pick-mode')) exit();
  });
})();

/* ---------- 创建实验：选「跑在哪」（本机 / 服务器） ---------- */
function execTargetPayload() {
  const local = document.getElementById('exec-local');
  const hostSel = document.getElementById('exec-host');
  if (local && local.checked) return { exec_target: 'local' };
  return { exec_target: 'ssh',
           default_host_id: (hostSel && hostSel.value) ? Number(hostSel.value) : 0 };
}

(function initExecTarget() {
  const local = document.getElementById('exec-local');
  const ssh = document.getElementById('exec-ssh');
  const hostSel = document.getElementById('exec-host');
  const tip = document.getElementById('exec-tip');
  if (!local || !ssh || !hostSel) return;
  const hasSsh = hostSel.options.length > 0;
  if (!hasSsh) {
    // 一台服务器都没配：默认本机，别让新用户卡在选择上
    local.checked = true;
    ssh.disabled = true;
  } else {
    ssh.checked = true;
  }
  const sync = () => {
    const isLocal = local.checked;
    hostSel.disabled = isLocal || !hasSsh;
    tip.textContent = isLocal
      ? '在本机直接运行，不用配 SSH；适合调代码和小规模实验，之后可在实验页临时切到服务器。'
      : (hasSsh ? '点运行时默认落到这台服务器，实验页可临时切换。'
                : '还没有服务器，先选「本机」跑起来；需要 GPU 时再去「主机」页添加。');
  };
  local.addEventListener('change', sync);
  ssh.addEventListener('change', sync);
  hostSel.addEventListener('change', sync);
  sync();
})();

/* ---------- 创建流程：下载源检测、服务器目录、草稿续填 ---------- */
function placementPayload() {
  const sub = document.getElementById('remote-subdir');
  const dl = document.getElementById('download-source');
  return {
    remote_subdir: sub ? sub.value.trim() : '',
    download_source: dl ? dl.value : ''
  };
}

function openCreatePanel() {
  if (!createPanel) return;
  if (createPanel.style.display === 'none') {
    createPanel.style.display = '';
    if (toggleCreate) toggleCreate.textContent = '收起创建面板';
  }
  createPanel.scrollIntoView({ behavior: scrollAnim(), block: 'start' });
}

/* 「检测下载能力 / 检测 GPU / 选择文件夹」共用：把执行目标收敛成能发请求的形态 */
function resolveCheckTarget() {
  const target = execTargetPayload();
  if (target.exec_target === 'ssh' && !target.default_host_id) {
    const sel = document.getElementById('exec-host');
    if (sel && sel.options.length) target.default_host_id = Number(sel.options[0].value);
  }
  if (target.exec_target === 'ssh' && !target.default_host_id) {
    toast('还没有可用的服务器：先在「服务器」页添加，或改选本机', true);
    return null;
  }
  return target;
}

function draftPayload() {
  return {
    project_id: Number(projectSel && projectSel.value) || 0,
    title: (document.getElementById('new-title').value || '').trim(),
    innovation: (ta && ta.value || '').trim(),
    template_id: templateSel ? templateSel.value : '',
    template_params: collectTemplateParams(),
    ...execTargetPayload(),
    ...placementPayload()
  };
}

async function saveDraft() {
  const btn = document.getElementById('btn-save-draft');
  const hint = document.getElementById('draft-hint');
  const payload = draftPayload();
  if (!payload.title && !payload.innovation) {
    return toast('先写一点实验标题或想法再存草稿', true);
  }
  btn.disabled = true;
  hint.textContent = '正在保存草稿…';
  try {
    await api('/api/experiment-drafts', { method: 'POST', body: payload });
    hint.textContent = '草稿已保存，下次回来可继续填写';
    toast({ message: '草稿已保存', type: 'success' });
    const banner = document.getElementById('draft-banner');
    if (banner) banner.hidden = true;
  } catch (e) {
    hint.textContent = '';
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
}

function fillDraft(d) {
  if (!d) return;
  if (projectSel) {
    if (d.project_id) projectSel.value = String(d.project_id);
    // 项目变了模板列表也要重拉，再按草稿恢复模板与参数
    Promise.resolve(loadTemplates()).then(() => {
      if (templateSel && d.template_id) templateSel.value = d.template_id;
      renderTemplateParams(TEMPLATES.find(t => t.id === (templateSel && templateSel.value)));
      const params = d.template_params || {};
      if (tplParamBox) {
        tplParamBox.querySelectorAll('[data-tpl-param]').forEach(el => {
          if (params[el.dataset.tplParam] != null) el.value = params[el.dataset.tplParam];
        });
      }
    }).catch(() => {});
  }
  document.getElementById('new-title').value = d.title || '';
  if (ta) ta.value = d.innovation || '';
  const local = document.getElementById('exec-local');
  const ssh = document.getElementById('exec-ssh');
  const hostSel = document.getElementById('exec-host');
  if (d.exec_target === 'local' && local) {
    local.checked = true;
  } else if (ssh && !ssh.disabled) {
    ssh.checked = true;
  }
  if (hostSel && d.default_host_id) hostSel.value = String(d.default_host_id);
  if (hostSel) hostSel.dispatchEvent(new Event('change'));
  document.getElementById('remote-subdir').value = d.remote_subdir || '';
  document.getElementById('remote-subdir').title = d.remote_subdir || '';
  document.getElementById('download-source').value = d.download_source || '';
  if (typeof updateCreateSummary === 'function') updateCreateSummary();
  if (typeof validateCreateFields === 'function') validateCreateFields(false);
  openCreatePanel();
  toast('已恢复上次草稿，可接着填写');
}

let pendingDraft = null;
function renderDraftBanner() {
  const banner = document.getElementById('draft-banner');
  const text = document.getElementById('draft-banner-text');
  if (!banner || !pendingDraft) return;
  const t = (pendingDraft.title || '').trim();
  const idea = (pendingDraft.innovation || '').trim();
  let label = t || idea.replace(/\s+/g, ' ').slice(0, 28);
  if (!label) label = '未命名草稿';
  if (idea.length > 28 && !t) label += '…';
  text.textContent = `有一份没写完的实验草稿：${label}`;
  banner.hidden = false;
}

(async function initDraft() {
  const banner = document.getElementById('draft-banner');
  if (!banner) return;
  try {
    const r = await api('/api/experiment-drafts');
    if (r && r.draft) { pendingDraft = r.draft; renderDraftBanner(); }
  } catch (e) { /* 草稿只是锦上添花，取不到不打扰 */ }
  document.getElementById('btn-save-draft').onclick = saveDraft;
  document.getElementById('btn-resume-draft').onclick = () => fillDraft(pendingDraft);
  document.getElementById('btn-discard-draft').onclick = async () => {
    try {
      await api('/api/experiment-drafts', { method: 'DELETE' });
      pendingDraft = null;
      banner.hidden = true;
      toast('草稿已丢弃');
    } catch (e) { toast(e.message, true); }
  };
})();

(function setupRemoteDirPicker() {
  const btn = document.getElementById('btn-pick-remote-dir');
  const clear = document.getElementById('btn-clear-remote-dir');
  const input = document.getElementById('remote-subdir');
  if (!btn || !input) return;
  btn.onclick = async () => {
    const target = resolveCheckTarget();
    if (!target) return;
    const path = await openFolderPicker({
      hostId: target.default_host_id || 0,
      local: target.exec_target === 'local',
      startPath: input.value.trim(),
      title: '选择实验代码在服务器上的父文件夹',
      previewSuffix: 'exp<实验号>_r<运行号>'
    });
    if (path) {
      input.value = path;
      input.title = path;
    }
  };
  if (clear) clear.onclick = () => { input.value = ''; input.title = ''; };
  input.onclick = () => btn.click();
  // 切机器后旧目录未必存在：清掉选择，避免把本机路径带到服务器上
  const hint = document.getElementById('remote-subdir-hint');
  const defaultHint = hint ? hint.textContent : '';
  ['exec-local', 'exec-ssh', 'exec-host'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('change', () => {
      if (!input.value) return;
      input.value = '';
      input.title = '';
      if (hint) {
        hint.textContent = '已切换执行机器，请重新点「选择文件夹」选择目标目录。';
        setTimeout(() => { if (hint) hint.textContent = defaultHint; }, 3000);
      }
    });
  });
})();

(function setupDownloadCheck() {
  const btn = document.getElementById('btn-check-download');
  const hint = document.getElementById('download-check-hint');
  if (!btn || !hint) return;
  btn.onclick = async () => {
    const target = resolveCheckTarget();
    if (!target) return;
    btn.disabled = true;
    hint.textContent = '正在目标机器上探测 HF / 镜像 / 魔搭（约 10–20 秒）…';
    try {
      const r = await api('/api/download-check', { method: 'POST', body: target });
      hint.textContent = r.summary || '检测完成';
      if (r.recommended) {
        const sel = document.getElementById('download-source');
        sel.value = r.recommended;
        const label = sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].text : r.recommended;
        hint.textContent += ` 已预选「${label}」。`;
      }
    } catch (e) {
      hint.textContent = e.message;
      toast(e.message, true);
    } finally {
      btn.disabled = false;
    }
  };
})();

(function setupGpuCheck() {
  const btn = document.getElementById('btn-check-gpu');
  const hint = document.getElementById('gpu-check-hint');
  if (!btn || !hint) return;
  const defaultHint = hint.textContent;
  btn.onclick = async () => {
    const target = resolveCheckTarget();
    if (!target) return;
    btn.disabled = true;
    hint.classList.remove('ok-text', 'warn-text');
    hint.textContent = '正在目标机器上查询 nvidia-smi…';
    try {
      const r = await api('/api/gpu-check', { method: 'POST', body: target });
      hint.textContent = r.summary || '检测完成';
      hint.classList.add(r.available ? 'ok-text' : 'warn-text');
      if (r.available) toast('GPU 可用：' + r.count + ' 张');
      else toast('未检测到可用 GPU', true);
    } catch (e) {
      hint.classList.add('warn-text');
      hint.textContent = e.message;
      toast(e.message, true);
    } finally {
      btn.disabled = false;
    }
  };
  // 重进页面/没点过时不改动默认提示
  if (!hint.textContent.trim()) hint.textContent = defaultHint;
})();


/* ---------- F3：新建实验分层表单（高级项摘要 / 就地校验 / 底部主操作） ---------- */
function updateCreateSummary() {
  const el = document.getElementById('create-advanced-state');
  if (!el) return;
  const local = document.getElementById('exec-local');
  const hostSel = document.getElementById('exec-host');
  let exec = '本机';
  if (local && !local.checked) {
    const opt = hostSel && hostSel.selectedOptions && hostSel.selectedOptions[0];
    exec = opt ? ('服务器 · ' + opt.textContent.trim()) : '服务器';
  }
  const base = (typeof baselineFiles !== 'undefined' && baselineFiles.length)
    ? ('baseline ' + baselineFiles.length + ' 个文件') : '无 baseline';
  const dl = document.getElementById('download-source');
  const dlOpt = dl && dl.value && dl.selectedOptions && dl.selectedOptions[0];
  const dlText = dlOpt ? dlOpt.textContent.trim() : '默认下载源';
  el.textContent = exec + ' · ' + base + ' · ' + dlText;
}

function validateCreateFields(showErrors) {
  const titleEl = document.getElementById('new-title');
  const titleHint = document.getElementById('title-hint');
  const innEl = document.getElementById('new-innovation');
  const innHint = document.getElementById('innovation-hint');
  const title = (titleEl && titleEl.value || '').trim();
  const inn = (innEl && innEl.value || '').trim();
  if (titleHint) {
    if (!title) {
      titleHint.textContent = showErrors ? '不填则记为「未命名实验」' : '';
      titleHint.className = 'create-field-hint' + (showErrors ? ' err' : '');
    } else if (title.length > 120) {
      titleHint.textContent = '标题较长，建议控制在 120 字以内（当前 ' + title.length + ' 字）';
      titleHint.className = 'create-field-hint err';
    } else {
      titleHint.textContent = '标题 ' + title.length + ' 字';
      titleHint.className = 'create-field-hint ok';
    }
  }
  if (innHint) {
    if (!inn) {
      innHint.textContent = showErrors ? '创新点描述至少写 10 个字' : '';
      innHint.className = 'create-field-hint' + (showErrors ? ' err' : '');
    } else if (inn.length < 10) {
      innHint.textContent = '还差 ' + (10 - inn.length) + ' 个字（至少 10 个字）';
      innHint.className = 'create-field-hint err';
    } else {
      innHint.textContent = '已写 ' + inn.length + ' 字';
      innHint.className = 'create-field-hint ok';
    }
  }
  // 批量参数矩阵就地校验（只在面板可见时提示，避免占用创建状态文案）
  const batchPanel = document.getElementById('batch-panel');
  const batchParams = document.getElementById('batch-params');
  const batchHint = document.getElementById('batch-hint');
  if (batchPanel && batchParams && batchHint && batchPanel.style.display !== 'none'
      && !batchHint.dataset.busy) {
    const raw = batchParams.value.trim();
    if (!raw) {
      batchHint.textContent = '';
      batchHint.style.color = '';
    } else {
      try {
        const obj = JSON.parse(raw);
        if (!obj || typeof obj !== 'object' || Array.isArray(obj)) throw new Error('need object');
        let combos = 1;
        Object.keys(obj).forEach(k => {
          const v = obj[k];
          combos *= Array.isArray(v) ? Math.max(1, v.length) : 1;
        });
        if (combos > 50) {
          batchHint.textContent = '共 ' + combos + ' 组，超过 50 组上限';
          batchHint.style.color = 'var(--err)';
        } else {
          batchHint.textContent = '将生成 ' + combos + ' 个实验';
          batchHint.style.color = 'var(--faint)';
        }
      } catch (e) {
        batchHint.textContent = '参数矩阵不是合法 JSON（例如 {"lr":[0.01,0.001]}）';
        batchHint.style.color = 'var(--err)';
      }
    }
  }
  return inn.length >= 10;
}

(function setupCreateLayering() {
  if (!createPanel) return;
  const refresh = () => { updateCreateSummary(); validateCreateFields(false); };
  createPanel.addEventListener('input', refresh);
  createPanel.addEventListener('change', refresh);
  const dl = document.getElementById('download-source');
  if (dl) dl.addEventListener('change', updateCreateSummary);
  updateCreateSummary();
  validateCreateFields(false);
})();
