const $ = id => document.getElementById(id);
const authSel = $('f-auth');
authSel.onchange = () => {
  const isKey = authSel.value === 'key';
  $('wrap-key').style.display = isKey ? '' : 'none';
  $('wrap-pass').style.display = isKey ? 'none' : '';
  $('f-pass').placeholder = isKey ? '私钥口令（无则留空）' : '留空表示不修改';
};

const schedulerSel = $('f-scheduler');
if (schedulerSel) schedulerSel.onchange = () => {
  $('wrap-slurm').style.display = schedulerSel.value === 'slurm' ? '' : 'none';
};

const btnAdd = $('btn-add');
const btnEditCancel = $('btn-edit-cancel');
const formTitle = $('host-form-title');
const fHint = $('f-hint');
const fId = $('f-id');

/* 工作目录下拉框：点开时自动测试连接，列出目标服务器上的目录供选择；也可直接手输路径。
 * 连接信息（地址 / 端口 / 用户名 / 认证 / 密码或私钥）任一改动都会让上次结果失效，
 * 下次打开自动重新测试。编辑已有主机时密码留空由后端沿用已保存的凭据。 */
const wdInput = $('f-workdir');
const wdToggle = $('f-workdir-toggle');
const wdMenu = $('f-workdir-menu');
const wdStatus = $('f-workdir-status');
const wdPicker = $('f-workdir-picker');
const wdState = { open: false, busy: false, data: null, info: null, error: '', fingerprint: '', seq: 0 };
let wdTypeTimer = null;

function wdConnFields() {
  return {
    host_id: fId.value ? Number(fId.value) : 0,
    name: $('f-name').value.trim(),
    host: $('f-host').value.trim(),
    port: Number($('f-port').value || 22),
    username: $('f-user').value.trim(),
    auth_type: authSel.value,
    password: $('f-pass').value,
    key_path: $('f-key').value.trim(),
    python_bin: $('f-py').value.trim() || 'python3',
    workdir: wdInput.value.trim() || '~/research-runs',
  };
}

function wdFingerprint() {
  const c = wdConnFields();
  return JSON.stringify([c.host_id, c.host, c.port, c.username, c.auth_type,
                         c.password, c.key_path, c.python_bin, c.workdir]);
}

function paintWdStatus() {
  if (!wdStatus) return;
  if (wdState.busy) {
    wdStatus.textContent = '正在测试连接并读取目录…';
    wdStatus.className = 'workdir-status tiny faint';
    wdStatus.title = '';
  } else if (wdState.error) {
    wdStatus.textContent = '✕ ' + wdState.error;
    wdStatus.className = 'workdir-status tiny workdir-status-err';
    wdStatus.title = wdState.error;
  } else if (wdState.info) {
    const info = wdState.info;
    const os = String(info.os || '').trim();
    wdStatus.textContent = '✓ 连接正常' + (os ? ' · ' + os : '');
    wdStatus.className = 'workdir-status tiny workdir-status-ok';
    wdStatus.title = [info.cpu ? 'CPU ' + info.cpu : '', info.mem ? info.mem : '',
                      info.python ? String(info.python).trim() : ''].filter(Boolean).join(' · ');
  } else {
    wdStatus.textContent = '';
    wdStatus.className = 'workdir-status tiny';
    wdStatus.title = '';
  }
}

function renderWdMenu() {
  if (!wdMenu) return;
  if (!wdState.open) { wdMenu.hidden = true; return; }
  wdMenu.hidden = false;
  if (wdState.busy) {
    wdMenu.innerHTML = '<div class="wd-head"><span class="wd-conn">正在测试连接并读取目录…</span></div>'
      + '<div class="wd-empty">会用上面填写的地址、用户名和认证信息新开一条连接，通常几秒内完成。</div>';
    return;
  }
  if (wdState.error) {
    wdMenu.innerHTML = `<div class="wd-head">
        <span class="wd-conn err">✕ ${esc(wdState.error)}</span>
        <button type="button" class="btn ghost sm" data-wd-retry>重试</button>
      </div>
      <div class="wd-empty">补全或修正连接信息后点「重试」，会自动重新测试连接。</div>`;
    return;
  }
  const d = wdState.data;
  if (!d) { wdMenu.innerHTML = ''; return; }
  const info = wdState.info || {};
  const os = String(info.os || '').trim();
  const note = d.fallback_from
    ? `<div class="wd-note">${esc(d.fallback_from)} 还不存在，已显示用户主目录；也可以直接选下方「默认 ~/research-runs」。</div>`
    : '';
  const parentBtn = d.parent
    ? `<button type="button" class="btn ghost sm" data-wd-enter="${esc(d.parent)}">↑ 上一级</button>` : '';
  const rows = (d.dirs || []).length
    ? d.dirs.map(dir => `<div class="wd-row">
          <button type="button" class="wd-name" data-wd-enter="${esc(dir.path)}" title="进入 ${esc(dir.path)}">
            <span class="wd-ico">▸</span><span class="wd-nm">${esc(dir.name)}</span>
          </button>
          <button type="button" class="wd-pick" data-wd-pick="${esc(dir.path)}" title="选择 ${esc(dir.path)} 作为工作目录">选择</button>
        </div>`).join('')
    : '<div class="wd-empty">这个目录下没有子文件夹，可直接点「选择当前目录」。</div>';
  wdMenu.innerHTML = `
    <div class="wd-head">
      <span class="wd-conn ok">✓ 连接正常${os ? ' · ' + esc(os) : ''}</span>
      <button type="button" class="btn ghost sm" data-wd-retry title="重新测试连接并刷新目录">重新测试</button>
    </div>
    ${note}
    <div class="wd-pathrow">
      <span class="wd-path mono" title="${esc(d.path || '')}">${esc(d.path || '—')}</span>
      ${parentBtn}
    </div>
    <div class="wd-list">${rows}</div>
    <div class="wd-foot">
      <button type="button" class="btn sm primary" data-wd-pick-cur>选择当前目录</button>
      <div class="wd-quick">
        <span class="tiny faint">常用：</span>
        <button type="button" class="wd-chip" data-wd-pick="${esc(d.home || '')}" title="${esc(d.home || '')}">用户主目录</button>
        <button type="button" class="wd-chip" data-wd-pick="${esc(d.default_path || '')}" title="${esc(d.default_path || '')}">默认 ~/research-runs</button>
      </div>
    </div>`;
}

async function wdProbe(path) {
  const seq = ++wdState.seq;
  const reqFp = wdFingerprint();
  const payload = Object.assign(wdConnFields(), { path: path || '' });
  wdState.busy = true;
  wdState.error = '';
  paintWdStatus();
  renderWdMenu();
  try {
    const data = await api('/api/hosts/probe', { method: 'POST', body: payload });
    if (seq !== wdState.seq) return;
    wdState.busy = false;
    wdState.data = data;
    wdState.info = data.info || {};
    wdState.error = '';
    wdState.fingerprint = reqFp;
  } catch (e) {
    if (seq !== wdState.seq) return;
    wdState.busy = false;
    wdState.data = null;
    wdState.info = null;
    wdState.error = (e && e.message) || '连接失败';
    wdState.fingerprint = '';
  }
  paintWdStatus();
  renderWdMenu();
}

function openWorkdirMenu(force) {
  if (!wdMenu) return;
  wdState.open = true;
  wdToggle.setAttribute('aria-expanded', 'true');
  wdInput.setAttribute('aria-expanded', 'true');
  wdMenu.hidden = false;
  if (wdState.busy) { renderWdMenu(); return; }
  if (!force && wdState.data && wdState.fingerprint === wdFingerprint()) {
    paintWdStatus();
    renderWdMenu();
    return;
  }
  wdProbe('');
}

function closeWorkdirMenu() {
  if (!wdMenu) return;
  clearTimeout(wdTypeTimer);
  wdState.open = false;
  wdToggle.setAttribute('aria-expanded', 'false');
  wdInput.setAttribute('aria-expanded', 'false');
  wdMenu.hidden = true;
}

function wdInvalidate() {
  wdState.seq++;
  wdState.busy = false;
  wdState.data = null;
  wdState.info = null;
  wdState.error = '';
  wdState.fingerprint = '';
  closeWorkdirMenu();
  paintWdStatus();
}

function wdPick(path) {
  if (!path) return;
  wdInput.value = path;
  wdState.data = null;
  wdState.fingerprint = '';
  closeWorkdirMenu();
  paintWdStatus();
}

if (wdInput && wdMenu && wdToggle) {
  wdInput.addEventListener('click', () => openWorkdirMenu(false));
  // 菜单打开时改路径：停手 450ms 后按新路径自动重新测连并刷新目录
  wdInput.addEventListener('input', () => {
    if (!wdState.open) return;
    clearTimeout(wdTypeTimer);
    wdTypeTimer = setTimeout(() => { if (wdState.open) wdProbe(''); }, 450);
  });
  wdInput.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown') { e.preventDefault(); openWorkdirMenu(false); }
    else if (e.key === 'Escape') { if (wdState.open) { e.preventDefault(); closeWorkdirMenu(); } }
    else if (e.key === 'Enter') { e.preventDefault(); if (wdState.open) openWorkdirMenu(true); else openWorkdirMenu(false); }
  });
  wdToggle.addEventListener('click', e => {
    e.preventDefault();
    e.stopPropagation();
    if (wdState.open) closeWorkdirMenu();
    else openWorkdirMenu(false);
  });
  wdMenu.addEventListener('click', e => {
    // 菜单里的按钮会触发重绘（进入目录 / 重试），被点的节点会脱离 DOM；
    // 阻止冒泡，避免外层「点空白关闭」把它当成外部点击把菜单关掉。
    e.stopPropagation();
    const btn = e.target.closest('button');
    if (!btn) return;
    if (btn.hasAttribute('data-wd-retry')) { wdProbe(''); return; }
    if (btn.hasAttribute('data-wd-pick-cur')) { wdPick(wdState.data && wdState.data.path); return; }
    if (btn.hasAttribute('data-wd-pick')) { wdPick(btn.getAttribute('data-wd-pick')); return; }
    if (btn.hasAttribute('data-wd-enter')) {
      if (wdState.busy) return;
      wdProbe(btn.getAttribute('data-wd-enter'));
    }
  });
  document.addEventListener('click', e => {
    if (!wdState.open || !wdPicker) return;
    const path = e.composedPath ? e.composedPath() : [];
    if (!path.includes(wdPicker) && !wdPicker.contains(e.target)) closeWorkdirMenu();
  });
  document.addEventListener('focusin', e => {
    if (wdState.open && wdPicker && !wdPicker.contains(e.target)) closeWorkdirMenu();
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && wdState.open) {
      e.preventDefault();
      closeWorkdirMenu();
    }
  });
  ['f-host', 'f-port', 'f-user', 'f-auth', 'f-pass', 'f-key'].forEach(id => {
    const el = $(id);
    if (!el) return;
    const invalidate = () => {
      if (wdState.data || wdState.info || wdState.error || wdState.busy) wdInvalidate();
      else closeWorkdirMenu();
    };
    el.addEventListener('input', invalidate);
    el.addEventListener('change', invalidate);
  });
}

function resetHostForm() {
  fId.value = '';
  formTitle.textContent = '添加服务器';
  btnAdd.textContent = '添加服务器';
  btnEditCancel.hidden = true;
  fHint.textContent = '点「工作目录」右侧 ▾ 自动测试连接并选目录；添加后也可点「测试连接」';
  $('f-name').value = '';
  $('f-host').value = '';
  $('f-port').value = '22';
  $('f-user').value = '';
  $('f-pass').value = '';
  $('f-key').value = '';
  $('f-py').value = 'python3';
  $('f-workdir').value = '~/research-runs';
  $('f-gpu').value = '0';
  $('f-price').value = '0';
  if (schedulerSel) schedulerSel.value = 'none';
  $('f-partition').value = '';
  $('f-time').value = '24:00:00';
  $('f-gres').value = '';
  $('f-extra').value = '';
  if (schedulerSel) schedulerSel.onchange();
  authSel.value = 'password';
  authSel.onchange();
  wdInvalidate();
}

btnEditCancel.onclick = resetHostForm;

/* R6：把行内已有的配置预填回表单，保存走更新接口；密码 / 私钥留空表示不修改 */
function editHost(id) {
  const card = document.querySelector('.host-card[data-id="' + id + '"]');
  if (!card) return;
  const d = card.dataset;
  fId.value = String(id);
  $('f-name').value = d.name || '';
  $('f-host').value = d.host || '';
  $('f-port').value = d.port || '22';
  $('f-user').value = d.user || '';
  $('f-pass').value = '';
  $('f-key').value = '';
  authSel.value = d.auth === 'key' ? 'key' : 'password';
  authSel.onchange();
  $('f-py').value = d.py || 'python3';
  $('f-workdir').value = d.workdir || '~/research-runs';
  $('f-gpu').value = String(d.gpu || 0);
  $('f-price').value = String(d.price || 0);
  if (schedulerSel) schedulerSel.value = d.scheduler === 'slurm' ? 'slurm' : 'none';
  let slurm = {};
  try { slurm = JSON.parse(d.slurm || '{}') || {}; } catch (e) { slurm = {}; }
  $('f-partition').value = slurm.partition || '';
  $('f-time').value = slurm.time || '24:00:00';
  $('f-gres').value = slurm.gres || '';
  $('f-extra').value = slurm.extra || '';
  if (schedulerSel) schedulerSel.onchange();
  formTitle.textContent = '编辑服务器';
  btnAdd.textContent = '保存修改';
  btnEditCancel.hidden = false;
  fHint.textContent = '密码 / 私钥路径留空表示不修改；保存后建议点「测试连接」';
  wdInvalidate();
  const form = btnAdd.closest('.card');
  if (form) form.scrollIntoView({ behavior: scrollAnim(), block: 'center' });
  $('f-name').focus();
}

btnAdd.onclick = async () => {
  const editing = fId.value;
  const d = {
    name: $('f-name').value.trim(),
    host: $('f-host').value.trim(),
    port: Number($('f-port').value || 22),
    username: $('f-user').value.trim(),
    auth_type: authSel.value,
    password: $('f-pass').value,
    key_path: $('f-key').value.trim(),
    python_bin: $('f-py').value.trim() || 'python3',
    workdir: $('f-workdir').value.trim() || '~/research-runs',
    gpu: Number($('f-gpu').value),
    gpu_price_per_hour: Number($('f-price').value || 0),
    scheduler: schedulerSel ? schedulerSel.value : 'none',
    slurm: {
      partition: $('f-partition').value.trim(),
      time: $('f-time').value.trim() || '24:00:00',
      gres: $('f-gres').value.trim(),
      extra: $('f-extra').value.trim(),
    },
  };
  btnAdd.disabled = true;
  try {
    if (editing) {
      await api('/api/hosts/' + editing, { method: 'POST', body: d });
      toast('已保存，建议点「测试连接」确认新配置');
    } else {
      await api('/api/hosts', { method: 'POST', body: d });
      toast('已添加，建议点「测试连接」确认能通');
    }
    reloadPreservingScroll();
  } catch (e) {
    btnAdd.disabled = false;
    toast(e.message, true);
  }
};

async function testHost(id) {
  const el = document.getElementById('test-' + id);
  el.textContent = '连接中…';
  try {
    const r = await api(`/api/hosts/${id}/test`, { method: 'POST' });
    if (r.ok) {
      el.innerHTML = `<span style="color:var(--accent)">✓ ${esc(r.info.os || '已连通')}</span> ${r.info.has_gpu ? '· GPU ' + esc((r.info.gpu || '').split('\n')[0].slice(0, 24)) : '· 无 GPU'}`;
    } else {
      el.innerHTML = `<span style="color:var(--err)">✕ ${esc(r.error)}</span>`;
    }
  } catch (e) { el.innerHTML = `<span style="color:var(--err)">✕ ${esc(e.message)}</span>`; }
}

/* F14：成本核算用的单卡单价，0 表示不计费 */
async function setHostPrice(id, current) {
  const v = await askInput({
    title: '设置 GPU 单价', label: '元 / 卡·小时（0 表示不计费）',
    value: String(current || 0), confirmText: '保存'
  });
  if (v === null) return;
  const price = Number(v);
  if (!(price >= 0)) return toast('单价需为不小于 0 的数字', true);
  try {
    await api(`/api/hosts/${id}/price`, { method: 'POST', body: { price } });
    const el = document.getElementById('price-' + id);
    if (el) el.textContent = price.toFixed(2) + ' 元/卡·时';
    toast('单价已保存，之后的成本统计按新价计算');
  } catch (e) { toast(e.message, true); }
}

async function delHost(id) {
  const card = document.querySelector('.host-card[data-id="' + id + '"]');
  const name = card ? card.querySelector('b').textContent.trim() : ('#' + id);
  if (!await confirmDanger({
    title: '删除服务器', level: 'warn', confirmText: '删除',
    message: '将删除服务器「' + name + '」的连接配置。',
    consequences: ['该服务器的连接凭据会被移除', '已有的实验与运行记录不会删除']
  })) return;
  try {
    await api(`/api/hosts/${id}`, { method: 'DELETE' });
    if (card) card.remove();
    toast({ message: '服务器已删除', type: 'success' });
  } catch (e) { toast(e.message, true); }
}

function renderHostRuns(runs) {
  if (!runs || !runs.length) return '<div class="host-run-empty">当前无本项目启动的运行任务</div>';
  return runs.map(r => {
    const p = r.progress || {};
    const pid = r.pid ? `<span class="tiny faint mono">PID ${esc(r.pid)}</span>` : '';
    const progress = (p.percent === null || p.percent === undefined)
      ? `<div class="tiny faint">${esc(p.text || '等待脚本输出 step 信息')}（来源：${esc(p.source || '阶段')}）</div>`
      : `<div class="progress-line"><div class="progress-track"><div class="progress-fill" style="width:${Number(p.percent)}%"></div></div><span class="tiny mono">${esc(p.text)} · ${p.percent}%</span><span class="tiny faint">来源：${esc(p.source || '日志')}</span></div>`;
    const log = r.last_line
      ? `<div class="host-run-log mono" title="${esc(r.last_line)}">${esc(r.last_line)}</div>` : '';
    return `<div class="host-run"><div class="host-run-top">${statusBadge(r.status)}<a href="/exp/${r.exp_id}">#${r.run_id} ${esc(r.exp_title)}</a><span class="mono faint">${esc(r.script)}</span><span class="tiny faint">已运行 ${esc(r.elapsed)}</span>${pid}</div>${progress}${log}</div>`;
  }).join('');
}

let pollFailures = 0, pollBanner = null;
function pollFailed() {
  pollFailures++;
  if (pollFailures < 3 || pollBanner) return;
  pollBanner = document.createElement('div');
  pollBanner.className = 'poll-alert';
  pollBanner.setAttribute('role', 'status');
  pollBanner.innerHTML = '<span>服务器状态刷新失败，显示的数据可能不是最新的。</span><button type="button" class="btn sm">立即重试</button>';
  pollBanner.querySelector('button').onclick = () => {
    pollFailures = 0;
    if (pollBanner) { pollBanner.remove(); pollBanner = null; }
    refreshHostActivity(); refreshHostProcesses();
  };
  const root = document.querySelector('.page-narrow');
  if (root) root.insertBefore(pollBanner, root.firstChild);
}
function pollSucceeded() {
  if (pollFailures && --pollFailures === 0 && pollBanner) { pollBanner.remove(); pollBanner = null; }
}

async function refreshHostActivity() {
  try {
    const data = await api('/api/hosts/activity', { fresh: true });
    const hosts = data.hosts || {};
    document.querySelectorAll('.host-runs').forEach(el => {
      el.innerHTML = renderHostRuns(hosts[el.dataset.host] || []);
    });
    pollSucceeded();
  } catch (e) { pollFailed(); }
}

function pollLabel(ms) {
  return ms % 1000 === 0 ? `${ms / 1000} 秒` : `${(ms / 1000).toFixed(1)} 秒`;
}

function renderHostProcesses(procs, error) {
  const head = `<div class="proc-head">手动运行的 Python 脚本 <span class="tiny faint">SSH ps 扫描 · 每 ${pollLabel(HOST_POLL.process)}</span></div>`;
  if (error) return head + `<div class="tiny" style="color:var(--err)">扫描失败：${esc(error)}</div>`;
  if (!procs || !procs.length) return head + '<div class="host-run-empty">未发现手动运行的 Python 脚本</div>';
  return head + procs.map(p => `
    <div class="proc-run">
      <div class="host-run-top">
        <span class="badge warn"><i class="dot"></i>手动</span>
        <span class="tiny faint mono">PID ${esc(p.pid)}${p.ppid ? ' · 父进程 ' + esc(p.ppid) : ''}</span>
        <span class="mono accent-text">${esc(p.script)}</span>
        <span class="tiny faint">已运行 ${esc(p.elapsed)}</span>
        <span class="tiny faint">CPU ${esc(p.cpu)} · 内存 ${esc(p.mem)}</span>
      </div>
      <div class="host-run-log mono" title="${esc(p.command)}">${esc(p.command)}</div>
      <div class="tiny faint" style="margin-top:3px">进度：${esc((p.progress || {}).text || '未知')}（手动任务未登记到项目，无法读取 step）</div>
    </div>`).join('');
}

let procRefreshing = false;
async function refreshHostProcesses() {
  if (procRefreshing) return;
  procRefreshing = true;
  const els = Array.from(document.querySelectorAll('.host-processes'));
  await Promise.all(els.map(async el => {
    try {
      const r = await api(`/api/hosts/${el.dataset.host}/processes`, { fresh: true });
      el.innerHTML = renderHostProcesses(r.processes, r.error);
      if (r.error) pollFailed(); else pollSucceeded();
    } catch (e) {
      el.innerHTML = renderHostProcesses([], e.message);
      pollFailed();
    }
  }));
  procRefreshing = false;
}

// I-12：轮询间隔跟随设置页的「监控刷新间隔」，不再写死 5s/10s。
// 默认 5s；SSH ps 扫描更重，按设置的 2 倍跑（最低 10s，避免把跳板机扫挂）。
const HOST_POLL = { activity: 5000, process: 10000, loaded: false };
async function loadPollSettings() {
  if (HOST_POLL.loaded) return;
  HOST_POLL.loaded = true;
  try {
    const cfg = await api('/api/settings');
    const m = (cfg && cfg.monitor) || {};
    const sec = Number(m.interval_sec || 0);
    if (sec >= 2) {
      HOST_POLL.activity = Math.min(60, sec) * 1000;
      HOST_POLL.process = Math.max(10000, HOST_POLL.activity * 2);
    }
  } catch (e) { /* 设置读不到就沿用默认值 */ }
}

let activityTimer = null, processTimer = null, pollGen = 0;
async function startPolling() {
  if (activityTimer || processTimer) return;
  const gen = ++pollGen;
  await loadPollSettings();
  if (gen !== pollGen || document.hidden) return;
  refreshHostActivity();
  activityTimer = setInterval(refreshHostActivity, HOST_POLL.activity);
  refreshHostProcesses();
  processTimer = setInterval(refreshHostProcesses, HOST_POLL.process);
}
function stopPolling() {
  pollGen++;
  clearInterval(activityTimer); clearInterval(processTimer);
  activityTimer = null; processTimer = null;
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) stopPolling(); else startPolling();
});
if (!document.hidden) startPolling();
