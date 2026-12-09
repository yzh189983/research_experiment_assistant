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

function resetHostForm() {
  fId.value = '';
  formTitle.textContent = '添加服务器';
  btnAdd.textContent = '添加服务器';
  btnEditCancel.hidden = true;
  fHint.textContent = '添加后点「测试连接」确认能通';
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
  const form = btnAdd.closest('.card');
  if (form) form.scrollIntoView({ behavior: 'smooth', block: 'center' });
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
