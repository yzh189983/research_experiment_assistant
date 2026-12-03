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
        // F21：模板占位符先填空表单；参数矩阵里同名键逐组覆盖
        template_params: collectTemplateParams(),
        ...execTargetPayload(),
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

document.getElementById('btn-create').onclick = async () => {
  const title = document.getElementById('new-title').value.trim();
  const innovation = ta.value.trim();
  if (innovation.length < 10) return toast('创新点至少写 10 个字', true);
  const btn = document.getElementById('btn-create');
  btn.disabled = true; btn.textContent = '创建中…'; startHint(btn, '创建中…');
  try {
    const r = await api('/api/experiments', {
      method: 'POST',
      body: { title, innovation, template_id: templateSel.value,
              project_id: Number(projectSel.value) || 0,
              template_params: collectTemplateParams(),
              ...execTargetPayload() }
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
  if (!inp) return;
  function apply() {
    // T34：卡片会被「加载更多」动态追加，每次筛选都重新取，避免闭包持有旧列表
    const items = Array.from(document.querySelectorAll('#exp-list .home-exp-card'));
    const groups = Array.from(document.querySelectorAll('#exp-list .project-group'));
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

/* ---------------- T34：首页实验列表「加载更多」 ---------------- */
(function () {
  const btn = document.getElementById('exp-load-more');
  if (!btn) return;
  const list = document.getElementById('exp-list');
  if (!list) return;
  let loading = false;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function groupFor(pid, name) {
    let g = list.querySelector(`.project-group[data-project-id="${pid}"]`);
    if (g) return g;
    g = document.createElement('div');
    g.className = 'project-group';
    g.dataset.projectId = pid;
    const head = document.createElement('div');
    head.className = 'exp-group-head';
    head.innerHTML = pid
      ? `<a href="/project/${pid}" data-i18n-raw>${esc(name || '项目')}</a>`
      : '<span data-i18n="home.personalProject">个人项目</span>';
    const grid = document.createElement('div');
    grid.className = 'home-exp-grid';
    g.append(head, grid);
    list.appendChild(g);
    return g;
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
        ${tags}
      </a>${del}</div>`;
  }

  btn.addEventListener('click', async () => {
    if (loading) return;
    loading = true;
    btn.disabled = true;
    const offset = parseInt(btn.dataset.offset, 10) || 0;
    const limit = parseInt(btn.dataset.limit, 10) || 20;
    const total = parseInt(btn.dataset.total, 10) || 0;
    // T34：先摆一排固定高度的骨架卡，数据回来替换掉，避免列表高度跳动
    const moreWrap = document.getElementById('exp-more-wrap');
    if (moreWrap && !document.getElementById('exp-skel')) {
      moreWrap.insertAdjacentHTML('beforebegin',
        '<div class="skel-row" id="exp-skel" aria-hidden="true">'
        + '<div class="skel-card"></div>'.repeat(4) + '</div>');
    }
    try {
      const rows = await api(`/api/experiments?limit=${limit}&offset=${offset}`);
      rows.forEach(e => {
        const grid = groupFor(e.project_id || 0, e.project_name).querySelector('.home-exp-grid');
        grid.insertAdjacentHTML('beforeend', cardHtml(e));
      });
      const loaded = offset + rows.length;
      btn.dataset.offset = loaded;
      // 新卡片也要服从当前筛选条件（搜索/状态/项目/归档）
      const search = document.getElementById('exp-search');
      if (search) search.dispatchEvent(new Event('input'));
      if (!rows.length || rows.length < limit || (total && loaded >= total)) {
        const wrap = document.getElementById('exp-more-wrap');
        if (wrap) wrap.remove();
      } else {
        btn.textContent = `加载更多（还有 ${total ? total - loaded : '更多'} 条）`;
      }
    } catch (e) {
      toast(e.message || '加载失败', true);
    } finally {
      const skel = document.getElementById('exp-skel');
      if (skel) skel.remove();
      loading = false;
      btn.disabled = false;
    }
  });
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
