const authSel = document.getElementById('f-auth');
authSel.onchange = () => {
  const isKey = authSel.value === 'key';
  document.getElementById('wrap-key').style.display = isKey ? '' : 'none';
  document.getElementById('wrap-pass').style.display = isKey ? 'none' : '';
  document.getElementById('f-pass').placeholder = isKey ? '私钥口令（无则留空）' : '只存在本地数据库';
};

document.getElementById('btn-add').onclick = async () => {
  const d = {
    name: document.getElementById('f-name').value.trim(),
    host: document.getElementById('f-host').value.trim(),
    port: Number(document.getElementById('f-port').value || 22),
    username: document.getElementById('f-user').value.trim(),
    auth_type: authSel.value,
    password: document.getElementById('f-pass').value,
    key_path: document.getElementById('f-key').value.trim(),
    python_bin: document.getElementById('f-py').value.trim() || 'python3',
    workdir: document.getElementById('f-workdir').value.trim() || '~/research-runs',
    gpu: Number(document.getElementById('f-gpu').value),
    gpu_price_per_hour: Number(document.getElementById('f-price').value || 0),
  };
  try {
    await api('/api/hosts', { method: 'POST', body: d });
    toast('已添加');
    reloadPreservingScroll();
  } catch (e) { toast(e.message, true); }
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

function renderHostProcesses(procs, error) {
  const head = '<div class="proc-head">手动运行的 Python 脚本 <span class="tiny faint">SSH ps 扫描 · 每 10 秒</span></div>';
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

let activityTimer = null, processTimer = null;
function startPolling() {
  if (!activityTimer) { refreshHostActivity(); activityTimer = setInterval(refreshHostActivity, 5000); }
  if (!processTimer) { refreshHostProcesses(); processTimer = setInterval(refreshHostProcesses, 10000); }
}
function stopPolling() {
  clearInterval(activityTimer); clearInterval(processTimer);
  activityTimer = null; processTimer = null;
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) stopPolling(); else startPolling();
});
if (!document.hidden) startPolling();
