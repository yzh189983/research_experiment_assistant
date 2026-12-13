const PID = window.__PAGE__.pid;
const CAN_WRITE = window.__PAGE__.canWrite;
const CHAT_MEMBERS = window.__PAGE__.chatMembers;

document.querySelectorAll('[data-detail-tab]').forEach(tab => tab.onclick = () => {
  document.querySelectorAll('[data-detail-tab]').forEach(b => b.classList.remove('on'));
  tab.classList.add('on');
  document.querySelectorAll('[data-detail-panel]').forEach(panel => {
    panel.style.display = panel.dataset.detailPanel === tab.dataset.detailTab ? '' : 'none';
  });
  const t = tab.dataset.detailTab;
  if (t === 'experiments') loadPortfolio();
  // N7 合并面板在「结论库」页签，也要先拿到实验清单
  if (t === 'conclusions' && !PF_DATA) loadPortfolio();
  if (t === 'shares') loadShares();
  if (t === 'tasks') loadTasks();
  if (t === 'discuss') loadChat();
  if (t === 'datasets') loadDatasets();
  if (t === 'refs') loadRefs();
  if (t === 'gpu') loadGpu();
  if (t === 'members') { loadInvites(); loadFriendPicks(); }
  // 支持直接分享某个 tab 的链接
  try { history.replaceState(null, '', '?tab=' + encodeURIComponent(t)); } catch (e) {}
});

// 打开 ?tab=conclusions / #conclusions 这类链接时直接切到对应 tab
(function () {
  let want = '';
  try { want = new URLSearchParams(location.search).get('tab') || ''; } catch (e) {}
  if (!want) want = (location.hash || '').replace(/^#/, '');
  if (!want) return;
  const tab = document.querySelector('[data-detail-tab="' + want + '"]');
  if (tab) {
    tab.click();
    tab.scrollIntoView({ block: 'start' });
  }
})();

const viewExpBtn = document.getElementById('btn-view-experiments');
if (viewExpBtn) viewExpBtn.onclick = () => {
  const tab = document.querySelector('[data-detail-tab="experiments"]');
  if (!tab) return;
  tab.click();
  tab.scrollIntoView({ behavior: 'smooth', block: 'start' });
};

const btnSave = document.getElementById('btn-project-save');
if (btnSave) btnSave.onclick = async () => {
  const budgetEl = document.getElementById('edit-project-budget');
  const body = {
    name: document.getElementById('edit-project-name').value.trim(),
    description: document.getElementById('edit-project-desc').value.trim()
  };
  if (budgetEl) body.monthly_budget = Number(budgetEl.value || 0);
  try {
    await api('/api/projects/' + PID, { method: 'PUT', body });
    toast('项目已更新'); reloadPreservingScroll();
  } catch (e) { toast(e.message, true); }
};

const btnDelete = document.getElementById('btn-project-delete');
if (btnDelete) btnDelete.onclick = async () => {
  if (!await confirmDanger({
    title: '删除项目',
    message: '实验本身不会被删除。',
    consequences: ['项目内的实验会回到各自的个人工作区', '项目成员、群聊、数据集与排程记录会删除'],
    requireText: '删除项目',
    confirmText: '删除项目'
  })) return;
  try {
    await api('/api/projects/' + PID, { method: 'DELETE' });
    toast('项目已删除'); location.href = '/projects';
  } catch (e) { toast(e.message, true); }
};

const btnArchive = document.getElementById('btn-project-archive');
if (btnArchive) btnArchive.onclick = async () => {
  const archived = btnArchive.dataset.archived === '1';
  if (!await confirmDanger({
    title: archived ? '取消归档项目' : '归档项目', level: 'warn',
    message: archived ? '取消归档后项目会重新出现在列表中。' : '归档后项目默认不在列表中显示。',
    confirmText: archived ? '取消归档' : '归档'
  })) return;
  try {
    await api('/api/projects/' + PID + '/archive', { method: 'POST', body: { archived: !archived } });
    reloadPreservingScroll();
  } catch (e) { toast(e.message, true); }
};

const btnMember = document.getElementById('btn-member-add');
if (btnMember) btnMember.onclick = async () => {
  const username = document.getElementById('member-username').value.trim();
  const role = document.getElementById('member-role').value;
  if (!username) return toast('请填写用户名', true);
  try {
    await api('/api/projects/' + PID + '/members', { method: 'POST', body: { username, role } });
    toast('成员已更新'); reloadPreservingScroll();
  } catch (e) { toast(e.message, true); }
};

document.querySelectorAll('[data-member-remove]').forEach(btn => btn.onclick = async () => {
  const uid = btn.dataset.memberRemove;
  let impacts = null;
  try {
    impacts = await api('/api/projects/' + PID + '/members/' + uid + '/impacts');
  } catch (e) { /* 无权限查看影响时按普通移除处理 */ }
  const running = (impacts && impacts.runs) || [];
  const queued = (impacts && impacts.reservations) || [];
  const checks = (impacts && impacts.checkpoints) || [];
  const pending = running.length + queued.length + checks.length > 0;
  const consequences = ['该成员无法再查看本项目实验与群聊'];
  if (running.length) consequences.push('还有 ' + running.length + ' 个运行中的实验会以该成员身份继续跑');
  if (queued.length) consequences.push('还有 ' + queued.length + ' 条 GPU 排队日程，强制移除时会自动释放');
  if (checks.length) consequences.push('还有 ' + checks.length + ' 个实验卡在待确认的检查点');
  if (!await confirmDanger({
    title: '移除成员', level: 'warn', confirmText: pending ? '仍然移除' : '移除',
    message: pending ? '该成员还有未完成的工作，移除后需要你接手处理。' : '移除后该成员将失去本项目的访问权限。',
    consequences
  })) return;
  try {
    const res = await api('/api/projects/' + PID + '/members/' + uid + (pending ? '?force=1' : ''),
      { method: 'DELETE' });
    const freed = (res && res.freed) || {};
    toast((freed.reservations || freed.runs)
      ? `成员已移除，释放 ${freed.reservations || 0} 条预约、取消 ${freed.runs || 0} 个排队运行`
      : '成员已移除');
    reloadPreservingScroll();
  } catch (e) { toast(e.message, true); }
});

// ---------------- 62 项目本月用量 ----------------
async function loadUsage() {
  const box = document.getElementById('ov-usage');
  if (!box) return;
  try {
    const u = await api('/api/projects/' + PID + '/usage');
    const cost = Number(u.cost || 0).toFixed(2);
    const budget = Number(u.budget || 0);
    const stages = (u.by_stage || []).slice(0, 3)
      .map(s => `${esc(s.stage)} ${Number(s.cost || 0).toFixed(2)}`).join(' · ');
    const top = (u.top_experiments || []).slice(0, 3)
      .map(e => `${esc(e.title || ('#' + e.experiment_id))}（${Number(e.cost || 0).toFixed(2)}）`).join('、');
    const people = (u.by_user || []).slice(0, 4)
      .map(p => `${esc(p.username || '成员')} ${Number(p.cost || 0).toFixed(2)}`).join(' · ');
    const warn = u.over_budget
      ? `<div class="tiny" style="color:var(--danger);margin-top:6px">本月已超预算 ${Math.round((u.ratio - 1) * 100)}%：新任务会被挂起排队，已在跑的不受影响。</div>`
      : (budget > 0
        ? `<div class="tiny faint" style="margin-top:6px">月度阈值 ${budget.toFixed(2)}，已用 ${Math.round(u.ratio * 100)}%；超出后新任务会挂起。</div>` : '');
    box.innerHTML = `<div class="plan-label">本月用量（${esc(u.month || '')}）</div>
      <div class="tiny" style="margin-top:4px">调用 <b>${u.calls || 0}</b> 次 · token <b>${u.total_tokens || 0}</b> · 费用 <b>${cost}</b>${budget > 0 ? ' / ' + budget.toFixed(2) : ''}</div>
      ${stages ? `<div class="tiny faint" style="margin-top:4px">按阶段：${stages}</div>` : ''}
      ${top ? `<div class="tiny faint" style="margin-top:2px">最烧实验：${top}</div>` : ''}
      ${people ? `<div class="tiny faint" style="margin-top:2px">按人：${people}</div>` : ''}
      ${warn}`;
  } catch (e) {
    box.innerHTML = '<div class="tiny faint">本月用量暂时取不到：' + esc(e.message) + '</div>';
  }
}

// ---------------- 63 邀请链接与加入申请 ----------------
async function loadFriendPicks() {
  const sel = document.getElementById('friend-pick');
  if (!sel) return;
  try {
    const r = await api('/api/projects/' + PID + '/friends-candidates');
    const items = r.items || [];
    sel.innerHTML = items.length
      ? items.map(f => '<option value="' + f.id + '">'
          + esc(f.alias ? f.alias + '（' + f.username + '）' : f.username)
          + '</option>').join('')
      : '<option value="">没有可邀请的好友</option>';
  } catch (e) {
    sel.innerHTML = '<option value="">' + esc(e.message) + '</option>';
  }
}

async function loadInvites() {
  const listBox = document.getElementById('invite-list');
  const reqBox = document.getElementById('join-requests');
  if (!listBox) return;
  try {
    const r = await api('/api/projects/' + PID + '/invites');
    const items = r.items || [];
    listBox.innerHTML = items.length
      ? '<table class="grid-table" style="width:100%"><thead><tr><th>角色</th><th>有效期</th><th>已用</th><th>状态</th><th>链接</th><th></th></tr></thead><tbody>' +
        items.map(it => `<tr>
          <td class="tiny mono">${esc(it.role)}</td>
          <td class="tiny">${it.expires_at ? gpuStamp(it.expires_at) : '不限'}</td>
          <td class="tiny">${it.used_count || 0}${Number(it.max_uses) ? ' / ' + it.max_uses : ''}</td>
          <td class="tiny"><span class="badge ${it.alive ? 'ok' : 'idle'}">${it.alive ? '有效' : '已失效'}</span></td>
          <td class="tiny"><a href="${esc(it.url)}" target="_blank" rel="noopener">${esc(it.url)}</a></td>
          <td class="tiny">${it.alive ? `<button class="btn ghost sm" data-invite-revoke="${it.id}">撤销</button>` : '—'}</td>
        </tr>`).join('') + '</tbody></table>'
      : '<div class="tiny faint">还没有生成过邀请链接。</div>';
    listBox.querySelectorAll('[data-invite-revoke]').forEach(b => b.onclick = async () => {
      try {
        await api('/api/projects/' + PID + '/invites/' + b.dataset.inviteRevoke, { method: 'DELETE' });
        toast('链接已撤销'); loadInvites();
      } catch (e) { toast(e.message, true); }
    });

    const reqs = r.requests || [];
    reqBox.innerHTML = reqs.length
      ? '<div class="plan-label">待审批（' + reqs.length + '）</div><table class="grid-table" style="width:100%"><thead><tr><th>用户</th><th>申请角色</th><th>说明</th><th></th></tr></thead><tbody>' +
        reqs.map(q => `<tr>
          <td class="tiny">${esc(q.username)}</td>
          <td class="tiny mono">${esc(q.role)}</td>
          <td class="tiny faint">${esc(q.message || '—')}</td>
          <td class="tiny"><button class="btn sm" data-join-ok="${q.id}">通过</button>
            <button class="btn ghost sm" data-join-no="${q.id}">拒绝</button></td>
        </tr>`).join('') + '</tbody></table>'
      : '';
    reqBox.querySelectorAll('[data-join-ok],[data-join-no]').forEach(b => b.onclick = async () => {
      const approve = b.hasAttribute('data-join-ok');
      const rid = b.dataset.joinOk || b.dataset.joinNo;
      try {
        await api('/api/projects/' + PID + '/join-requests/' + rid,
          { method: 'POST', body: { approve } });
        toast(approve ? '已通过申请' : '已拒绝申请');
        loadInvites();
        if (approve) setTimeout(reloadPreservingScroll, 600);
      } catch (e) { toast(e.message, true); }
    });
  } catch (e) {
    listBox.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>';
  }
}

const btnFriendRefresh = document.getElementById('btn-friend-refresh');
if (btnFriendRefresh) btnFriendRefresh.onclick = () => loadFriendPicks();

const btnFriendInvite = document.getElementById('btn-friend-invite');
if (btnFriendInvite) btnFriendInvite.onclick = async () => {
  const sel = document.getElementById('friend-pick');
  const roleEl = document.getElementById('friend-role');
  const out = document.getElementById('friend-invite-result');
  const uid = sel && Number(sel.value);
  if (!uid) { toast('先选一位好友', true); return; }
  btnFriendInvite.disabled = true;
  try {
    const r = await api('/api/projects/' + PID + '/invites/friends', {
      method: 'POST',
      body: { friend_ids: [uid], role: (roleEl && roleEl.value) || 'viewer' },
    });
    const names = (r.invited || []).map(x => x.username).join('、');
    if (out) out.textContent = names ? '已邀请：' + names : '没有发出邀请（可能已是成员）';
    toast(names ? '邀请已发出' : '没有发出邀请');
    loadInvites();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btnFriendInvite.disabled = false;
  }
};

const btnInvite = document.getElementById('btn-invite-create');
if (btnInvite) btnInvite.onclick = async () => {
  const role = document.getElementById('invite-role').value;
  const hours = Number(document.getElementById('invite-hours').value || 72);
  const maxUses = Number(document.getElementById('invite-uses').value || 0);
  btnInvite.disabled = true;
  try {
    const r = await api('/api/projects/' + PID + '/invites',
      { method: 'POST', body: { role, hours, max_uses: maxUses } });
    const url = location.origin + r.url;
    try { await navigator.clipboard.writeText(url); toast('邀请链接已复制：' + url); }
    catch (_) { toast('邀请链接：' + url); }
    loadInvites();
  } catch (e) { toast(e.message, true); }
  finally { btnInvite.disabled = false; }
};

loadUsage();

// ---------------- F14 GPU 成本 ----------------
async function loadGpuCost() {
  const box = document.getElementById('ov-cost');
  if (!box) return;
  try {
    const c = await api('/api/projects/' + PID + '/cost?days=30');
    const total = Number(c.total || 0).toFixed(2);
    const budget = Number(c.monthly_budget || 0);
    const month = Number(c.this_month || 0).toFixed(2);
    const exps = (c.by_experiment || []).slice(0, 4)
      .map(x => `${esc(x.title)} ${Number(x.cost || 0).toFixed(2)}`).join('、');
    const people = (c.by_member || []).slice(0, 4)
      .map(x => `${esc(x.username)} ${Number(x.cost || 0).toFixed(2)}`).join(' · ');
    const unbilled = c.unpriced_runs
      ? `<div class="tiny faint" style="margin-top:4px">${c.unpriced_runs} 次运行的主机还没设单价，金额未计入（去「服务器」页补）。</div>` : '';
    const ratio = budget > 0 ? Number(c.this_month || 0) / budget : 0;
    const over = c.over_budget
      ? `<div class="tiny" style="color:var(--danger);margin-top:6px">本月 GPU 花费已超预算 ${Math.round((ratio - 1) * 100)}%：新任务会被挂起排队，已在跑的不受影响。</div>`
      : (budget > 0 ? `<div class="tiny faint" style="margin-top:6px">月度预算 ${budget.toFixed(2)}，本月已用 ${Math.round(ratio * 100)}%；超出后新任务会挂起。</div>` : '');
    box.innerHTML = `<div class="plan-label">GPU 花费（近 30 天）</div>
      <div class="tiny" style="margin-top:4px">共 <b>${c.runs || 0}</b> 次运行 · <b>${c.gpu_hours || 0}</b> GPU·小时 · 花费 <b>${total}</b>${budget > 0 ? ` · 本月 ${month} / 预算 ${budget.toFixed(2)}` : ''}</div>
      ${exps ? `<div class="tiny faint" style="margin-top:4px">按实验：${exps}</div>` : ''}
      ${people ? `<div class="tiny faint" style="margin-top:2px">按人：${people}</div>` : ''}
      ${over}${unbilled}`;
  } catch (e) {
    box.innerHTML = '<div class="tiny faint">成本统计暂时取不到：' + esc(e.message) + '</div>';
  }
}
loadGpuCost();

document.querySelectorAll('[data-move-exp]').forEach(btn => btn.onclick = async () => {
  const eid = btn.dataset.moveExp;
  const pid = Number(document.querySelector('[data-move-target="' + eid + '"]').value);
  try {
    await api('/api/experiments/' + eid + '/project', { method: 'POST', body: { project_id: pid } });
    toast('实验已移动'); reloadPreservingScroll();
  } catch (e) { toast(e.message, true); }
});

async function loadShares() {
  const box = document.getElementById('share-list');
  if (!box) return;
  try {
    const list = await api('/api/projects/' + PID + '/shares');
    if (!list.length) { box.innerHTML = '<div class="tiny faint">还没有项目分享链接。</div>'; return; }
    box.innerHTML = '<table class="grid-table" style="width:100%"><thead><tr><th>链接</th><th>密码</th><th>到期</th><th>访问</th><th></th></tr></thead><tbody>' +
      list.map(s => `<tr>
        <td class="mono tiny"><a href="${esc(location.origin + s.url)}" target="_blank" rel="noopener" style="color:var(--accent)">打开 ↗</a></td>
        <td class="tiny">${s.has_password ? '有' : '无'}${s.redact ? ' · 脱敏' : ''}</td>
        <td class="tiny mono">${s.expires_at ? fmtTime(s.expires_at) : '永不'}</td>
        <td class="tiny mono">${s.views}${s.max_views ? '/' + s.max_views : ''}</td>
        <td>${s.revoked ? '<span class="tiny faint">已撤销</span>' : `<button class="btn ghost sm" data-revoke-share="${s.id}">撤销</button>`}</td>
      </tr>`).join('') + '</tbody></table>';
    box.querySelectorAll('[data-revoke-share]').forEach(b => b.onclick = async () => {
      if (!await confirmDanger({
        title: '撤销分享链接', level: 'warn', confirmText: '撤销',
        message: '撤销后该链接立即失效，访客将无法继续访问。'
      })) return;
      try {
        await api('/api/shares/' + b.dataset.revokeShare, { method: 'DELETE' });
        toast('已撤销'); loadShares();
      } catch (e) { toast(e.message, true); }
    });
  } catch (e) { box.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
}

const btnShare = document.getElementById('btn-share-create');
if (btnShare) btnShare.onclick = async () => {
  const body = {
    ttl_hours: Number(document.getElementById('share-ttl').value),
    max_views: Number(document.getElementById('share-views').value),
    password: document.getElementById('share-pwd').value.trim(),
    redact: document.getElementById('share-redact').checked
  };
  const out = document.getElementById('share-result');
  btnShare.disabled = true; out.textContent = '创建中…';
  try {
    const r = await api('/api/projects/' + PID + '/shares', { method: 'POST', body });
    const url = location.origin + r.share.url;
    out.innerHTML = '链接已创建：<a href="' + esc(url) + '" target="_blank" rel="noopener" style="color:var(--accent)">' + esc(url) + '</a>';
    toast('项目分享链接已创建');
    loadShares();
  } catch (e) { out.textContent = ''; toast(e.message, true); }
  finally { btnShare.disabled = false; }
};

let dsCandidates = [];

async function loadChat() {
  const box = document.getElementById('chat-list');
  if (!box) return;
  try {
    const r = await api(`/api/projects/${PID}/messages`);
    const items = r.items || [];
    if (!items.length) {
      box.innerHTML = '<div class="tiny faint">还没有消息。卡卡会在实验创建、运行完成、总结生成等事件发生时自动播报。</div>';
      return;
    }
    box.innerHTML = items.map(m => `
      <div class="chat-msg ${m.kind === 'kaka' ? 'kaka' : ''}">
        <div class="chat-who">${m.kind === 'kaka' ? '卡卡' : esc((m.username || '?').slice(0, 2))}</div>
        <div class="chat-body">
          <div class="chat-meta">${esc(m.username || '系统')} · ${fmtTime(m.created_at)}${m.kind === 'kaka' ? ' · 播报' : ''}</div>
          <div class="chat-text" data-i18n-raw>${esc(m.content)}</div>
        </div>
      </div>`).join('');
    box.scrollTop = box.scrollHeight;
  } catch (e) { box.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
}

/* ---- 任务清单：实验 / 负责人 / 预计完成 / 实际完成 ---- */
const PAGE = window.__PAGE__ || {};
const TASK_MEMBERS = PAGE.members || [];
const MY_UID = Number(PAGE.uid || 0);
let TASK_ITEMS = [];

function toLocalInput(ts) {
  const n = Number(ts || 0);
  if (!n) return '';
  const d = new Date(n * 1000);
  const p = v => ('0' + v).slice(-2);
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fromLocalInput(v) {
  if (!v) return 0;
  const t = new Date(v).getTime();
  return isFinite(t) ? Math.round(t / 1000) : 0;
}

function taskMemberOptions(selected) {
  return TASK_MEMBERS.map(m => '<option value="' + Number(m.id) + '"' +
    (Number(m.id) === Number(selected) ? ' selected' : '') + '>' +
    esc(m.username) + '（' + esc(m.role) + '）</option>').join('');
}

function renderTasks() {
  const box = document.getElementById('task-list');
  const summary = document.getElementById('task-summary');
  if (!box) return;
  const now = Date.now() / 1000;
  const open = TASK_ITEMS.filter(t => t.status !== 'done');
  const overdue = open.filter(t => Number(t.due_at || 0) && Number(t.due_at) < now);
  if (summary) {
    summary.textContent = TASK_ITEMS.length
      ? `共 ${TASK_ITEMS.length} 条 · 未完成 ${open.length} 条` + (overdue.length ? ` · 已逾期 ${overdue.length} 条` : '')
      : '';
  }
  if (!TASK_ITEMS.length) {
    box.innerHTML = '<div class="tiny faint">还没有任务。选实验、负责人和预计完成时间，添加第一条。</div>';
    return;
  }
  const statusText = { todo: '待开始', doing: '进行中', done: '已完成' };
  const rows = TASK_ITEMS.map(t => {
    const isAssignee = Number(t.assignee_id) === MY_UID;
    const canEdit = CAN_WRITE || isAssignee;
    const canAssign = CAN_WRITE;
    const late = t.status !== 'done' && Number(t.due_at || 0) && Number(t.due_at) < now;
    const exp = t.experiment_id
      ? `<a href="/exp/${Number(t.experiment_id)}">${esc(t.experiment_title || ('实验 #' + t.experiment_id))}</a>`
      : '<span class="faint">未关联实验</span>';
    const assignee = canAssign
      ? `<select class="log-tool task-assignee" data-tid="${Number(t.id)}" aria-label="负责人">${taskMemberOptions(t.assignee_id)}</select>`
      : esc(t.assignee_name || '未指定');
    const due = canAssign
      ? `<input type="datetime-local" class="log-tool task-due" data-tid="${Number(t.id)}" value="${toLocalInput(t.due_at)}" aria-label="预计完成时间">`
      : (Number(t.due_at || 0) ? fmt.date(t.due_at) : '<span class="faint">未定</span>');
    const actual = canEdit
      ? `<input type="datetime-local" class="log-tool task-actual" data-tid="${Number(t.id)}" value="${toLocalInput(t.completed_at)}" aria-label="实际完成时间">`
      : (Number(t.completed_at || 0) ? fmt.date(t.completed_at) : '<span class="faint">—</span>');
    const status = canEdit
      ? `<select class="log-tool task-status" data-tid="${Number(t.id)}" aria-label="任务状态">` +
        ['todo', 'doing', 'done'].map(s => `<option value="${s}"${t.status === s ? ' selected' : ''}>${statusText[s]}</option>`).join('') +
        '</select>'
      : `<span class="badge ${t.status === 'done' ? 'ok' : t.status === 'doing' ? 'run' : 'idle'}">${statusText[t.status] || t.status}</span>`;
    return `<tr class="${late ? 'task-late' : ''}${t.status === 'done' ? ' task-done' : ''}">
      <td>${exp}${t.title ? `<div class="tiny faint">${esc(t.title)}</div>` : ''}</td>
      <td>${assignee}</td>
      <td>${due}${late ? '<div class="tiny err">已逾期</div>' : ''}</td>
      <td>${actual}</td>
      <td>${status}</td>
      <td class="task-ops">${canAssign ? `<button type="button" class="btn ghost sm" data-task-del="${Number(t.id)}" title="删除任务">删除</button>` : ''}</td>
    </tr>`;
  }).join('');
  box.innerHTML = `<div class="task-table-wrap"><table class="ds-table task-table">
    <thead><tr><th>实验</th><th>负责人</th><th>预计完成</th><th>实际完成</th><th>状态</th><th></th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
}

function updateTaskBadge() {
  const tab = document.querySelector('[data-detail-tab="tasks"] .tab-badge');
  if (tab) tab.textContent = String((TASK_ITEMS || []).filter(t => t.status !== 'done').length);
}

async function loadTasks() {
  const box = document.getElementById('task-list');
  if (!box) return;
  try {
    const r = await api(`/api/projects/${PID}/tasks`, { fresh: true });
    TASK_ITEMS = r.items || [];
    renderTasks();
    updateTaskBadge();
  } catch (e) {
    box.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>';
  }
}

const btnTaskAdd = document.getElementById('btn-task-add');
if (btnTaskAdd) btnTaskAdd.onclick = async () => {
  const expEl = document.getElementById('task-exp');
  const assigneeEl = document.getElementById('task-assignee');
  if (!expEl || !assigneeEl) return;
  btnTaskAdd.disabled = true;
  try {
    await api(`/api/projects/${PID}/tasks`, {
      method: 'POST',
      body: {
        experiment_id: Number(expEl.value || 0),
        assignee_id: Number(assigneeEl.value || 0),
        due_at: fromLocalInput((document.getElementById('task-due') || {}).value)
      }
    });
    const due = document.getElementById('task-due');
    if (due) due.value = '';
    toast('任务已添加');
    await loadTasks();
  } catch (e) { toast(e.message, true); }
  finally { btnTaskAdd.disabled = false; }
};

const taskList = document.getElementById('task-list');
if (taskList) {
  taskList.addEventListener('change', async ev => {
    const el = ev.target;
    const tid = Number(el.dataset.tid || 0);
    if (!tid) return;
    const body = {};
    if (el.classList.contains('task-status')) body.status = el.value;
    else if (el.classList.contains('task-due')) body.due_at = fromLocalInput(el.value);
    else if (el.classList.contains('task-actual')) body.completed_at = fromLocalInput(el.value);
    else if (el.classList.contains('task-assignee')) body.assignee_id = Number(el.value || 0);
    else return;
    try {
      const r = await api(`/api/projects/${PID}/tasks/${tid}`, { method: 'PUT', body });
      TASK_ITEMS = r.items || TASK_ITEMS;
      renderTasks();
      updateTaskBadge();
      toast('任务已更新');
    } catch (e) { toast(e.message, true); await loadTasks(); }
  });
  taskList.addEventListener('click', async ev => {
    const del = ev.target.closest('[data-task-del]');
    if (!del) return;
    if (!window.confirm('删除这条任务？')) return;
    try {
      const r = await api(`/api/projects/${PID}/tasks/${del.dataset.taskDel}`, { method: 'DELETE' });
      TASK_ITEMS = r.items || [];
      renderTasks();
      updateTaskBadge();
      toast('任务已删除');
    } catch (e) { toast(e.message, true); }
  });
}

/* ---- @ 提及补全：卡卡 + 项目成员 ---- */
const chatInput = document.getElementById('chat-input');
const mentionMenu = document.getElementById('mention-menu');
const MENTION_TARGETS = (() => {
  const out = [{ name: '卡卡', role: 'AI 助手', bot: true }];
  (CHAT_MEMBERS || []).forEach(n => {
    if (!n) return;
    if (!out.some(x => x.name === n)) out.push({ name: n, role: '项目成员', bot: false });
  });
  return out;
})();
let mentionItems = [];
let mentionActive = 0;
let mentionFrom = -1;   // @ 在输入框中的起始下标
let mentionTo = -1;     // 当前光标位置

function currentMention() {
  if (!chatInput) return null;
  const v = chatInput.value;
  const pos = chatInput.selectionStart;
  const left = v.slice(0, pos);
  const at = left.lastIndexOf('@');
  if (at < 0) return null;
  // @ 前必须是开头或空白；查询串里不含空白
  if (at > 0 && !/\s/.test(left[at - 1])) return null;
  const q = left.slice(at + 1);
  if (/\s/.test(q)) return null;
  return { at, pos, q };
}

function openMention(m) {
  const q = m.q.toLowerCase();
  mentionItems = MENTION_TARGETS.filter(t => t.name.toLowerCase().includes(q));
  if (!mentionItems.length) { closeMention(); return; }
  mentionFrom = m.at;
  mentionTo = m.pos;
  mentionActive = 0;
  renderMention();
}

function renderMention() {
  if (!mentionMenu) return;
  mentionMenu.innerHTML = '<div class="mention-head">选择要 @ 的对象</div>' +
    mentionItems.map((t, i) => `
      <button type="button" class="mention-item ${i === mentionActive ? 'on' : ''}" data-mention-index="${i}">
        <span class="mention-avatar ${t.bot ? 'bot' : ''}">${t.bot ? '卡' : esc(t.name.slice(0, 1))}</span>
        <span class="mention-name">${esc(t.name)}</span>
        <span class="mention-role">${esc(t.role)}</span>
      </button>`).join('');
  mentionMenu.style.display = '';
  mentionMenu.querySelectorAll('[data-mention-index]').forEach(b => {
    b.onclick = () => applyMention(Number(b.dataset.mentionIndex));
  });
}

function closeMention() {
  if (mentionMenu) mentionMenu.style.display = 'none';
  mentionItems = [];
  mentionFrom = mentionTo = -1;
}

function applyMention(idx) {
  const t = mentionItems[idx];
  if (!t || !chatInput || mentionFrom < 0) return;
  const v = chatInput.value;
  const after = v.slice(mentionTo);
  const insert = '@' + t.name + ' ';
  chatInput.value = v.slice(0, mentionFrom) + insert + after;
  const caret = mentionFrom + insert.length;
  closeMention();
  chatInput.focus();
  chatInput.setSelectionRange(caret, caret);
}

if (chatInput) {
  chatInput.addEventListener('input', () => {
    const m = currentMention();
    if (m) openMention(m); else closeMention();
  });
  chatInput.addEventListener('keydown', e => {
    if (!mentionItems.length) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      mentionActive = (mentionActive + 1) % mentionItems.length;
      renderMention();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      mentionActive = (mentionActive - 1 + mentionItems.length) % mentionItems.length;
      renderMention();
    } else if (e.key === 'Enter' || e.key === 'Tab') {
      e.preventDefault();
      applyMention(mentionActive);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      closeMention();
    }
  });
  chatInput.addEventListener('blur', () => setTimeout(closeMention, 120));
}

const btnChat = document.getElementById('btn-chat-send');
if (btnChat) btnChat.onclick = async () => {
  const input = document.getElementById('chat-input');
  const text = input.value.trim();
  if (!text) return;
  btnChat.disabled = true;
  try {
    if (text.startsWith('@卡卡')) {
      await api(`/api/projects/${PID}/kaka/ask`, {
        method: 'POST', body: { question: text.slice(3).trim() }
      });
      toast('卡卡已回复，可在播报中查看');
    } else {
      await api(`/api/projects/${PID}/messages`, { method: 'POST', body: { content: text } });
    }
    input.value = '';
    closeMention();
    await loadChat();
  } catch (e) { toast(e.message, true); }
  finally { btnChat.disabled = false; }
};

async function loadDatasets() {
  const box = document.getElementById('ds-list');
  if (!box) return;
  try {
    const r = await api(`/api/projects/${PID}/datasets`);
    const items = r.items || [];
    if (!items.length) {
      box.innerHTML = '<div class="tiny faint">还没有数据集资产。可以用上面的输入框让卡卡从研究方向里找一批。</div>';
      return;
    }
    box.innerHTML = '<table class="ds-table"><thead><tr><th>数据集</th><th>版本 / 来源论文</th><th>链接</th><th>许可</th><th>状态</th><th></th></tr></thead><tbody>' +
      items.map(d => `<tr>
        <td><b>${esc(d.name)}</b><div class="tiny faint">${esc((d.evidence || '').slice(0, 90))}</div></td>
        <td class="tiny">${esc(d.version || '—')}<div class="faint">${esc((d.paper || '').slice(0, 60))}</div></td>
        <td class="tiny">${d.url ? `<a href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.url_type || 'link')} ↗</a>` : '—'}</td>
        <td class="tiny">${esc(d.license || '未知')}</td>
        <td class="tiny"><span class="badge ${d.status === 'confirmed' ? 'ok' : 'idle'}">${esc(d.status)}</span></td>
        <td class="tiny">${CAN_WRITE ? `<button class="btn ghost sm" data-ds-confirm="${d.id}">确认</button> <button class="btn ghost sm" data-ds-stats="${d.id}" title="登记行数/字段缺失率/类别分布，用于版本对比">画像</button> <button class="btn ghost sm" data-ds-manifest="${d.id}" title="在数据所在机器上生成文件清单，并检查跨 split 重复">清单</button> <button class="btn ghost sm" data-ds-leak="${d.id}" title="查看已生成清单的跨 split 重复">泄漏</button> <button class="btn ghost sm" data-ds-del="${d.id}">删除</button>` : '—'}</td>
      </tr>`).join('') + '</tbody></table>';
    fillDiffSelects(items);
    box.querySelectorAll('[data-ds-stats]').forEach(b => b.onclick = () => editDatasetStats(b.dataset.dsStats));
    box.querySelectorAll('[data-ds-manifest]').forEach(b => b.onclick = () => buildDatasetManifest(b.dataset.dsManifest));
    box.querySelectorAll('[data-ds-leak]').forEach(b => b.onclick = () => showDatasetLeak(b.dataset.dsLeak));
    box.querySelectorAll('[data-ds-confirm]').forEach(b => b.onclick = async () => {
      try {
        await api(`/api/projects/${PID}/datasets/${b.dataset.dsConfirm}`, {
          method: 'PUT', body: { status: 'confirmed' }
        });
        toast('数据集已确认'); loadDatasets();
      } catch (e) { toast(e.message, true); }
    });
    box.querySelectorAll('[data-ds-del]').forEach(b => b.onclick = async () => {
      if (!await confirmDanger({
        title: '删除数据集资产', level: 'warn', confirmText: '删除',
        message: '只删除项目内的资产登记，不影响服务器上的实际数据文件。'
      })) return;
      try {
        await api(`/api/projects/${PID}/datasets/${b.dataset.dsDel}`, { method: 'DELETE' });
        toast('已删除'); loadDatasets();
      } catch (e) { toast(e.message, true); }
    });
    const strict = document.getElementById('ds-strict');
    if (strict) strict.onchange = async () => {
      try {
        await api(`/api/projects/${PID}/datasets/check-settings`, {
          method: 'PUT', body: { strict: strict.checked }
        });
        toast(strict.checked ? '已开启严格模式：跨 split 重复将阻塞启动' : '已关闭严格模式：重复只提醒');
      } catch (e) { toast(e.message, true); strict.checked = !strict.checked; }
    };
  } catch (e) { box.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
}

/* G2：文件清单 / 泄漏 / 重叠 */
async function buildDatasetManifest(dsid) {
  const hostEl = document.getElementById('ds-host');
  const hostId = hostEl ? Number(hostEl.value || 0) : 0;
  const out = document.getElementById('ds-check-out');
  if (out) out.innerHTML = '<div class="tiny faint">正在扫描文件并计算指纹…</div>';
  try {
    const r = await api(`/api/projects/${PID}/datasets/${dsid}/manifest`, {
      method: 'POST', body: { host_id: hostId }
    });
    toast(`已生成清单：${r.files} 个文件`);
    if (out) out.innerHTML = datasetLeakHtml(r.leak || {}, true);
    loadDatasets();
  } catch (e) {
    if (out) out.innerHTML = `<div class="tiny err">${esc(e.message)}</div>`;
    toast(e.message, true);
  }
}

async function showDatasetLeak(dsid) {
  const out = document.getElementById('ds-check-out');
  try {
    const d = await api(`/api/projects/${PID}/datasets/${dsid}/leak`);
    if (out) out.innerHTML = datasetLeakHtml(d, false);
  } catch (e) { toast(e.message, true); }
}

function datasetLeakHtml(d, fresh) {
  if (!d || !d.checked) {
    return `<div class="tiny faint">${esc((d && d.note) || '还没有文件清单，先点「清单」生成。')}</div>`;
  }
  const ratio = Number(d.cross_split_ratio || 0) * 100;
  const cls = ratio > 0 ? 'warn' : 'ok';
  const splits = Object.entries(d.split_counts || {})
    .map(([k, v]) => `${esc(k)} ${v}`).join(' · ');
  let lines = `<div class="tiny" style="margin-top:8px">
    <span class="badge ${cls}">跨 split 重复 ${ratio.toFixed(1)}%</span>
    文件 ${d.file_count || 0} 个 · ${splits}
    ${d.sampled ? ` · 采样指纹 ${d.sampled}` : ''}</div>`;
  (d.cross_split_groups || []).slice(0, 10).forEach(g => {
    lines += `<div class="tiny faint">${esc((g.paths || []).join('  ⇄  '))}（${esc((g.splits || []).join('/'))}${g.sampled ? '，含采样' : ''}）</div>`;
  });
  if (fresh) lines += '<div class="tiny faint">已刷新清单。体检会按这个结果判断是否提醒 / 阻塞。</div>';
  return lines;
}

async function loadDatasetOverlap() {
  const out = document.getElementById('ds-overlap-out');
  const a = document.getElementById('ds-diff-a');
  const b = document.getElementById('ds-diff-b');
  if (!out || !a || !b) return;
  if (!a.value || !b.value || a.value === b.value) { toast('先选两个不同的版本', true); return; }
  out.innerHTML = '<div class="tiny faint">对比文件中…</div>';
  try {
    const d = await api(`/api/projects/${PID}/datasets/overlap?a=${a.value}&b=${b.value}`);
    const c = d.counts || {};
    let html = `<div class="tiny" style="margin-top:8px">
      <span class="badge ${c.changed || c.added || c.removed ? 'warn' : 'ok'}">文件重叠 ${(Number(d.overlap_ratio || 0) * 100).toFixed(1)}%</span>
      相同 ${c.same || 0} · 变化 ${c.changed || 0} · 新增 ${c.added || 0} · 删除 ${c.removed || 0}</div>`;
    if (d.note) html += `<div class="tiny faint">${esc(d.note)}</div>`;
    (d.changed || []).slice(0, 8).forEach(x => {
      html += `<div class="tiny faint">变化：${esc(x.rel_path)}${x.sampled ? '（采样）' : ''}</div>`;
    });
    (d.duplicates_a || []).slice(0, 5).forEach(g => {
      html += `<div class="tiny faint">A 内重复：${esc((g.paths || []).join(' = '))}</div>`;
    });
    out.innerHTML = html;
  } catch (e) { out.innerHTML = `<div class="tiny err">${esc(e.message)}</div>`; }
}


/* G3：文献卡片 */
async function loadRefs() {
  const box = document.getElementById('ref-list');
  if (!box) return;
  try {
    const r = await api(`/api/projects/${PID}/refs`);
    const items = r.items || [];
    if (!items.length) {
      box.innerHTML = '<div class="tiny faint">还没有文献。可以检索后收藏，或手动粘贴 BibTeX。</div>';
      return;
    }
    box.innerHTML = '<table class="ds-table"><thead><tr><th>标题</th><th>作者 / 年份</th><th>Venue</th><th>DOI</th><th></th></tr></thead><tbody>' +
      items.map(x => `<tr>
        <td><b>${esc(x.title)}</b><div class="tiny faint">${esc((x.abstract || '').slice(0, 120))}</div></td>
        <td class="tiny">${esc((x.authors || '').slice(0, 80))}<div class="faint">${x.year || '—'}</div></td>
        <td class="tiny">${esc(x.venue || '—')}${x.venue_tier ? `<div class="faint">${esc(x.venue_tier)}</div>` : ''}</td>
        <td class="tiny">${x.doi ? `<a href="https://doi.org/${esc(x.doi)}" target="_blank" rel="noopener">${esc(x.doi)}</a>` : (x.url ? `<a href="${esc(x.url)}" target="_blank" rel="noopener">链接</a>` : '—')}</td>
        <td class="tiny">${CAN_WRITE ? `<button class="btn ghost sm" data-ref-del="${x.id}">删除</button>` : '—'}</td>
      </tr>`).join('') + '</tbody></table>';
    box.querySelectorAll('[data-ref-del]').forEach(b => b.onclick = async () => {
      if (!await confirmDanger({ title: '删除文献', level: 'warn', confirmText: '删除',
        message: '只删除项目内文献卡片，已关联的实验会解除关联。' })) return;
      try {
        await api(`/api/projects/${PID}/refs/${b.dataset.refDel}`, { method: 'DELETE' });
        toast('已删除'); loadRefs();
      } catch (e) { toast(e.message, true); }
    });
  } catch (e) { box.innerHTML = `<div class="tiny err">${esc(e.message)}</div>`; }
}

async function searchRefs() {
  const q = (document.getElementById('ref-query') || {}).value || '';
  if (!q.trim()) return toast('先填检索关键词', true);
  const box = document.getElementById('ref-candidates');
  if (!box) return;
  box.innerHTML = '<div class="tiny faint">检索中…</div>';
  try {
    const r = await api(`/api/projects/${PID}/refs/search`, {
      method: 'POST', body: {
        query: q.trim(),
        year_from: Number((document.getElementById('ref-year-from') || {}).value || 0),
        year_to: Number((document.getElementById('ref-year-to') || {}).value || 0),
        limit: 8,
      }
    });
    const items = r.items || [];
    if (!items.length) {
      box.innerHTML = `<div class="tiny faint">${r.enabled === false ? '外部检索已关闭，可手动粘贴 BibTeX。' : '没找到匹配文献，换个关键词试试。'}</div>`;
      return;
    }
    window.__REF_CANDIDATES__ = items;
    box.innerHTML = '<div class="tiny" style="margin-top:8px"><b>找到 ' + items.length + ' 篇：</b></div>' +
      items.map((x, i) => `<label class="ds-candidate" style="display:block">
        <input type="checkbox" data-ref-pick="${i}" checked> <b>${esc(x.title)}</b>
        <span class="tiny faint">${esc(x.authors || '')} · ${x.year || '—'} · ${esc(x.venue || '')}${x.venue_tier ? ' · ' + esc(x.venue_tier) : ''}</span>
      </label>`).join('') +
      '<div style="margin-top:8px"><button class="btn sm" id="btn-ref-adopt">收藏勾选项</button></div>';
    document.getElementById('btn-ref-adopt').onclick = async () => {
      const picks = Array.from(box.querySelectorAll('[data-ref-pick]:checked'))
        .map(el => window.__REF_CANDIDATES__[Number(el.dataset.refPick)]);
      if (!picks.length) return toast('先勾选要收藏的文献', true);
      try {
        const r2 = await api(`/api/projects/${PID}/refs`, { method: 'POST', body: { items: picks } });
        toast(`已收藏 ${(r2.created || []).length} 篇，合并 ${(r2.merged || []).length} 篇`);
        box.innerHTML = ''; loadRefs();
      } catch (e) { toast(e.message, true); }
    };
  } catch (e) { box.innerHTML = `<div class="tiny err">${esc(e.message)}</div>`; }
}

async function addRefsBibtex() {
  const el = document.getElementById('ref-bibtex');
  const text = (el && el.value || '').trim();
  if (!text) return toast('先粘贴 BibTeX', true);
  try {
    const r = await api(`/api/projects/${PID}/refs/bibtex`, { method: 'POST', body: { bibtex: text } });
    toast(`已添加 ${(r.items || []).length} 篇文献`);
    if (el) el.value = '';
    loadRefs();
  } catch (e) { toast(e.message, true); }
}

const btnRefSearch = document.getElementById('btn-ref-search');
if (btnRefSearch) btnRefSearch.onclick = searchRefs;
const btnRefBib = document.getElementById('btn-ref-bibtex-add');
if (btnRefBib) btnRefBib.onclick = addRefsBibtex;

/* F18：数据版本对比 */
function fillDiffSelects(items) {
  const sa = document.getElementById('ds-diff-a');
  const sb = document.getElementById('ds-diff-b');
  if (!sa || !sb) return;
  const opts = items.map(d =>
    `<option value="${d.id}">${esc(d.name)} · ${esc(d.version || 'v1')}</option>`).join('');
  sa.innerHTML = '<option value="">版本 A</option>' + opts;
  sb.innerHTML = '<option value="">版本 B</option>' + opts;
  if (items.length > 1) { sb.value = items[1].id; sa.value = items[0].id; }
}

function datasetDiffHtml(d) {
  const badge = (ok, text) => `<span class="badge ${ok ? 'ok' : 'warn'}">${esc(text)}</span>`;
  const rows = d.rows || {};
  const fields = d.fields || {};
  const classes = d.classes || {};
  const lines = [];
  lines.push(`<div class="kn-item-head" style="margin-top:10px">
    <b>${esc(d.a.name)} · ${esc(d.a.version)}</b> → <b>${esc(d.b.name)} · ${esc(d.b.version)}</b>
    ${badge(d.comparable, d.comparable ? '分布基本一致' : '条件已变化')}
    ${d.hash_same ? badge(true, '内容指纹相同') : ''}
  </div>`);
  lines.push(`<div class="tiny">行数：${rows.a} → ${rows.b}（${rows.delta >= 0 ? '+' : ''}${rows.delta}${rows.pct ? '，' + (rows.pct * 100).toFixed(1) + '%' : ''}）</div>`);
  if ((fields.added || []).length) lines.push(`<div class="tiny">新增字段：${fields.added.map(esc).join('、')}</div>`);
  if ((fields.removed || []).length) lines.push(`<div class="tiny">删除字段：${fields.removed.map(esc).join('、')}</div>`);
  (fields.missing_changed || []).forEach(f => lines.push(
    `<div class="tiny">字段 ${esc(f.name)} 缺失率：${(f.a * 100).toFixed(1)}% → ${(f.b * 100).toFixed(1)}%</div>`));
  if (classes.tvd !== undefined && classes.total_a)
    lines.push(`<div class="tiny">类别分布差异：${(classes.tvd * 100).toFixed(0)}%（总变差距离）${classes.added.length ? '；新增 ' + classes.added.map(esc).join('、') : ''}${classes.removed.length ? '；删除 ' + classes.removed.map(esc).join('、') : ''}</div>`);
  const ra = d.runs || {};
  if (ra.a_count || ra.b_count) {
    const link = (x) => `<a href="/experiments/${x.experiment_id}" title="${esc(x.exp_title)}">#${x.run_id}</a>`;
    lines.push(`<div class="tiny faint">用过版本 A 的 run：${ra.a_count} 个 ${(ra.a || []).slice(0, 4).map(link).join(' ')}</div>`);
    lines.push(`<div class="tiny faint">用过版本 B 的 run：${ra.b_count} 个 ${(ra.b || []).slice(0, 4).map(link).join(' ')}</div>`);
  }
  if ((d.warnings || []).length) {
    lines.push('<div class="tiny" style="margin-top:8px">' +
      d.warnings.map(w => `<div class="badge warn" style="display:block;margin:3px 0">${esc(w)}</div>`).join('') +
      '</div>');
  }
  if ((d.notes || []).length) {
    lines.push(`<div class="tiny faint" style="margin-top:6px">${d.notes.map(esc).join(' ')}</div>`);
  }
  return lines.join('');
}

async function loadDatasetDiff() {
  const out = document.getElementById('ds-diff-out');
  const a = document.getElementById('ds-diff-a');
  const b = document.getElementById('ds-diff-b');
  if (!out || !a || !b) return;
  if (!a.value || !b.value) { toast('先选两个版本', true); return; }
  if (a.value === b.value) { toast('请选择两个不同的版本', true); return; }
  out.innerHTML = '<div class="tiny faint">对比中…</div>';
  try {
    const d = await api(`/api/projects/${PID}/datasets/diff?a=${a.value}&b=${b.value}`);
    out.innerHTML = datasetDiffHtml(d);
  } catch (e) { out.innerHTML = `<div class="tiny err">${esc(e.message)}</div>`; }
}

async function editDatasetStats(dsid) {
  // 单行 JSON 登记画像，避免为一次性输入再造一个表单页
  const text = await askInput({
    title: '登记数据画像', label: 'JSON',
    message: '示例：{"rows":12000,"fields":{"img":0.01,"label":0},"classes":{"cat":120,"dog":80}}',
    placeholder: '{"rows":12000,"fields":{},"classes":{}}',
    confirmText: '保存'
  });
  if (!text) return;
  let obj;
  try { obj = JSON.parse(text); } catch (e) { toast('不是合法 JSON', true); return; }
  try {
    await api(`/api/projects/${PID}/datasets/${dsid}/stats`, {
      method: 'POST', body: {
        rows: obj.rows || 0, fields: obj.fields || [], classes: obj.classes || {},
      }
    });
    toast('画像已登记');
    await loadDatasets();
  } catch (e) { toast(e.message, true); }
}

function gpuTime(ts) {
  return fmt.time(ts);
}
function gpuStamp(v) {
  if (!v) return 0;
  const t = new Date(v).getTime();
  return isNaN(t) ? 0 : Math.floor(t / 1000);
}

async function loadGpu() {
  const rBox = document.getElementById('gpu-resources');
  const sBox = document.getElementById('gpu-schedule');
  if (!rBox || !sBox) return;
  try {
    const [rr, sr] = await Promise.all([
      api(`/api/projects/${PID}/gpu/resources`),
      api(`/api/projects/${PID}/gpu/schedule`)
    ]);
    const items = rr.items || [];
    const sched = sr.items || [];
    const idle = rr.idle || [];

    const idleBox = document.getElementById('gpu-idle');
    if (idleBox) {
      idleBox.innerHTML = idle.length
        ? '空闲 GPU：' + idle.map(x => esc(x.name || ('GPU ' + x.gpu_index))).join('、') +
          (CAN_WRITE ? ' <button type="button" class="btn ghost sm" id="btn-gpu-remind">提醒到群</button>' : '')
        : '当前没有空闲 GPU。';
      const remind = document.getElementById('btn-gpu-remind');
      if (remind) remind.onclick = async () => {
        try {
          const r = await api(`/api/projects/${PID}/gpu/remind`, { method: 'POST' });
          toast(r.sent ? ('已提醒 ' + r.sent + ' 条到项目群') : '当前没有需要提醒的空闲 GPU');
        } catch (e) { toast(e.message, true); }
      };
    }

    const hostSel = document.getElementById('gpu-host');
    if (hostSel) {
      const cur = hostSel.value;
      hostSel.innerHTML = '<option value="">选择服务器</option>' +
        (rr.hosts || []).map(h => `<option value="${h.id}">${esc(h.name)} (${esc(h.host)})</option>`).join('');
      hostSel.value = cur;
    }
    const resSel = document.getElementById('gpu-resource');
    if (resSel) {
      const cur = resSel.value;
      resSel.innerHTML = '<option value="">选择 GPU</option>' +
        items.map(x => `<option value="${x.id}">${esc(x.host_name || '服务器')} / ${esc(x.name || ('GPU ' + x.gpu_index))}</option>`).join('');
      resSel.value = cur;
    }

    rBox.innerHTML = items.length
      ? '<table class="ds-table"><thead><tr><th>服务器 / GPU</th><th>显存</th><th>状态</th><th>负责人</th><th>备注</th><th></th></tr></thead><tbody>' +
        items.map(x => `<tr>
          <td class="tiny"><b>${esc(x.host_name || '—')}</b> / ${esc(x.name || ('GPU ' + x.gpu_index))}</td>
          <td class="tiny">${x.memory_mb ? esc(x.memory_mb) + ' MB' : '—'}</td>
          <td class="tiny"><span class="badge ${x.status === 'active' ? 'ok' : 'idle'}">${esc(x.status)}</span></td>
          <td class="tiny">${esc(x.owner_name || '—')}</td>
          <td class="tiny">${esc(x.note || '—')}</td>
          <td class="tiny">${CAN_WRITE ? `<button class="btn ghost sm" data-gpu-status="${x.id}" data-v="${x.status === 'active' ? 'maintenance' : 'active'}">${x.status === 'active' ? '置维护' : '恢复'}</button> <button class="btn ghost sm" data-gpu-del="${x.id}">删除</button>` : '—'}</td>
        </tr>`).join('') + '</tbody></table>'
      : '<div class="tiny faint">还没有登记 GPU 资源。登记前请先在「服务器」页面添加你名下的服务器。</div>';

    sBox.innerHTML = sched.length
      ? '<table class="ds-table"><thead><tr><th>GPU</th><th>使用者</th><th>时间段</th><th>实验</th><th>状态</th><th></th></tr></thead><tbody>' +
        sched.map(v => `<tr>
          <td class="tiny">${esc(v.host_name || '—')} / ${esc(v.resource_name || ('GPU ' + v.gpu_index))}</td>
          <td class="tiny">${esc(v.user_name || '—')}</td>
          <td class="tiny gpu-time">${gpuTime(v.start_at)} — ${gpuTime(v.end_at)}</td>
          <td class="tiny">${esc(v.experiment_title || '—')}</td>
          <td class="tiny"><span class="badge ${v.status === 'active' ? 'ok' : 'idle'}">${esc(v.status)}</span></td>
          <td class="tiny">${CAN_WRITE && v.status === 'queued' ? `<button class="btn ghost sm" data-gpu-cancel="${v.id}">取消</button>` : '—'}</td>
        </tr>`).join('') + '</tbody></table>'
      : '<div class="tiny faint">还没有排队日程。</div>';

    rBox.querySelectorAll('[data-gpu-status]').forEach(b => b.onclick = async () => {
      try {
        await api(`/api/projects/${PID}/gpu/resources/${b.dataset.gpuStatus}`, {
          method: 'PUT', body: { status: b.dataset.v }
        });
        toast('资源状态已更新'); loadGpu();
      } catch (e) { toast(e.message, true); }
    });
    rBox.querySelectorAll('[data-gpu-del]').forEach(b => b.onclick = async () => {
      if (!await confirmDanger({
        title: '删除 GPU 资源', level: 'warn', confirmText: '删除',
        message: '删除后该项目将无法再对这张卡排队。',
        consequences: ['相关排队记录会被一并移除']
      })) return;
      try {
        await api(`/api/projects/${PID}/gpu/resources/${b.dataset.gpuDel}`, { method: 'DELETE' });
        toast('已删除'); loadGpu();
      } catch (e) { toast(e.message, true); }
    });
    sBox.querySelectorAll('[data-gpu-cancel]').forEach(b => b.onclick = async () => {
      if (!await confirmDanger({
        title: '取消 GPU 排队', level: 'warn', confirmText: '取消排队',
        message: '取消后该时间段会重新变为可申请状态。'
      })) return;
      try {
        await api(`/api/projects/${PID}/gpu/schedule/${b.dataset.gpuCancel}`, { method: 'DELETE' });
        toast('已取消排队'); loadGpu();
      } catch (e) { toast(e.message, true); }
    });
  } catch (e) {
    rBox.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>';
  }
}

const btnGpuAdd = document.getElementById('btn-gpu-add');
if (btnGpuAdd) btnGpuAdd.onclick = async () => {
  const body = {
    host_id: Number(document.getElementById('gpu-host').value || 0),
    gpu_index: Number(document.getElementById('gpu-index').value || 0),
    name: document.getElementById('gpu-name').value.trim(),
    memory_mb: Number(document.getElementById('gpu-mem').value || 0),
    note: document.getElementById('gpu-note').value.trim()
  };
  if (!body.host_id) return toast('先选择服务器', true);
  try {
    await api(`/api/projects/${PID}/gpu/resources`, { method: 'POST', body });
    toast('GPU 已登记'); loadGpu();
  } catch (e) { toast(e.message, true); }
};

const btnGpuBook = document.getElementById('btn-gpu-book');
if (btnGpuBook) btnGpuBook.onclick = async () => {
  const body = {
    resource_id: Number(document.getElementById('gpu-resource').value || 0),
    start_at: gpuStamp(document.getElementById('gpu-start').value),
    end_at: gpuStamp(document.getElementById('gpu-end').value),
    experiment_id: Number(document.getElementById('gpu-exp').value || 0),
    note: document.getElementById('gpu-res-note').value.trim(),
    command: (document.getElementById('gpu-res-cmd') || {}).value
      ? document.getElementById('gpu-res-cmd').value.trim() : ''
  };
  if (!body.resource_id || !body.start_at || !body.end_at) return toast('选择 GPU 并填写起止时间', true);
  try {
    await api(`/api/projects/${PID}/gpu/schedule`, { method: 'POST', body });
    toast('排队申请已提交'); loadGpu();
  } catch (e) { toast(e.message, true); }
};

/* F13：项目级「到点自动启动」开关，改了立刻存 */
const gpuAuto = document.getElementById('gpu-auto-start');
if (gpuAuto) gpuAuto.onchange = async () => {
  try {
    await api(`/api/projects/${PID}/reservation-settings`, {
      method: 'POST', body: { auto_start: gpuAuto.checked }
    });
    toast(gpuAuto.checked ? '已开启：预约到点且填了命令时会自动启动' : '已关闭自动启动，到点只提醒');
  } catch (e) {
    gpuAuto.checked = !gpuAuto.checked;
    toast(e.message, true);
  }
};

const btnOverlap = document.getElementById('btn-ds-overlap');
if (btnOverlap) btnOverlap.onclick = loadDatasetOverlap;
const btnDiff = document.getElementById('btn-ds-diff');
if (btnDiff) btnDiff.onclick = loadDatasetDiff;

const btnDS = document.getElementById('btn-ds-collect');
if (btnDS) btnDS.onclick = async () => {
  const q = document.getElementById('ds-query').value.trim();
  if (!q) return toast('先写一个研究任务方向', true);
  const box = document.getElementById('ds-candidates');
  btnDS.disabled = true;
  box.innerHTML = '<div class="tiny faint">卡卡正在查内置数据集目录…</div>';
  try {
    const r = await api(`/api/projects/${PID}/datasets/collect`, {
      method: 'POST', body: {
        query: q,
        year_from: Number(document.getElementById('dsq-year-from').value) || 0,
        year_to: Number(document.getElementById('dsq-year-to').value) || 0,
      }
    });
    dsCandidates = r.candidates || [];
    if (!dsCandidates.length) {
      box.innerHTML = '<div class="ds-candidate">没找到匹配的数据集，试试更具体的任务描述。</div>';
      return;
    }
    const papers = r.papers || [];
    const papersHtml = papers.length
      ? '<div class="tiny faint" style="margin-top:9px;padding-bottom:8px;border-bottom:1px dashed var(--rule)">' +
        '<b>检索到的论文：</b>' + papers.map(p =>
          `<div style="margin-top:4px">${esc(p.title)}${p.url ? ` <a href="${esc(p.url)}" target="_blank" rel="noopener">↗</a>` : ''}` +
          `<span class="faint"> · ${esc(p.source || '')} ${p.year || ''}${p.venue ? ' · ' + esc(p.venue) : ''}</span>` +
          (p.venue_tier ? `<span class="badge ok" style="margin-left:6px">${esc(p.venue_tier)}</span>` : '') +
          '</div>').join('') + '</div>'
      : '';
    box.innerHTML = '<div class="ds-candidate"><b>找到 ' + dsCandidates.length + ' 条候选：</b>' +
      papersHtml +
      dsCandidates.map((c, i) => `<div style="margin-top:7px">
        <label><input type="checkbox" data-ds-pick="${i}" checked> <b>${esc(c.name)}</b></label>
        <span class="tiny faint">${esc(c.source || c.url_type)} · ${esc(c.license)}</span>
        <div class="tiny faint">${esc(c.evidence)}</div>
        ${(c.downloads || []).length ? '<div class="tiny" style="margin-top:3px">下载：' +
          c.downloads.map(d => `<a href="${esc(d.url)}" target="_blank" rel="noopener">${esc(d.label)}</a>`).join(' · ') + '</div>' : ''}
      </div>`).join('') +
      '<div style="margin-top:10px"><button class="btn sm" id="btn-ds-adopt">收录勾选项</button> ' +
      '<span class="tiny faint">' + esc(r.notice) + '</span></div></div>';
    document.getElementById('btn-ds-adopt').onclick = async () => {
      const picks = Array.from(box.querySelectorAll('[data-ds-pick]:checked'))
        .map(el => dsCandidates[Number(el.dataset.dsPick)]);
      if (!picks.length) return toast('至少勾选一条', true);
      try {
        await api(`/api/projects/${PID}/datasets/adopt`, {
          method: 'POST', body: { candidates: picks }
        });
        toast('已收录到数据集资产');
        box.innerHTML = '';
        await loadDatasets();
      } catch (e) { toast(e.message, true); }
    };
  } catch (e) { box.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
  finally { btnDS.disabled = false; }
};

/* ---------------- F7 结论知识库 ---------------- */
const conclBox = document.getElementById('concl-list');
const ROLE_WRITE = window.__PAGE__ ? !!window.__PAGE__.canWrite : false;

function conclHtml(c) {
  return `<div class="concl-card" data-cid="${c.id}">
    <div class="concl-head"><b>${esc(c.title)}</b>
      <span class="tiny faint">引用 ${(c.evidence || []).length} 个 run</span>
      <button class="btn ghost sm concl-send" data-cid="${c.id}" title="发给好友，请他们附议或提异议">发给好友</button>
      ${ROLE_WRITE ? `<button class="concl-del" data-cid="${c.id}" title="删除">×</button>` : ''}
    </div>
    ${c.body ? `<div class="concl-body">${esc(c.body)}</div>` : ''}
    ${c.conditions ? `<div class="tiny faint">适用：${esc(c.conditions)}</div>` : ''}
    ${c.counterexamples ? `<div class="tiny faint">反例：${esc(c.counterexamples)}</div>` : ''}
    ${c.tags ? `<div class="concl-tags">${String(c.tags).split(',').filter(Boolean)
      .map(t => `<span class="pill sm">${esc(t)}</span>`).join('')}</div>` : ''}
  </div>`;
}

function bindConclActions() {
  if (!conclBox) return;
  conclBox.querySelectorAll('.concl-del').forEach(btn => btn.onclick = async () => {
    if (!confirm('删除这条结论卡？')) return;
    try {
      await api(`/api/projects/${PID}/conclusions/${btn.dataset.cid}`, { method: 'DELETE' });
      btn.closest('.concl-card').remove();
      toast('已删除');
    } catch (e) { toast(e.message, true); }
  });
  conclBox.querySelectorAll('.concl-send').forEach(btn => btn.onclick = () => sendConclusionCard(btn.dataset.cid, btn));
}

/* R6：把结论卡发给好友，请他们附议 / 提异议 */
async function sendConclusionCard(cid, trigger) {
  let fr;
  try { fr = await api('/api/friends'); } catch (e) { return toast(e.message, true); }
  const friends = fr.friends || [];
  if (!friends.length) return toast('还没有好友，先去好友页加一个', true);

  const mask = document.createElement('div');
  mask.className = 'cn-mask';
  mask.innerHTML = `<div class="cn-box" role="dialog" aria-modal="true" aria-label="发给好友">
    <div class="cn-head"><b>把这张结论卡发给…</b>
      <button type="button" class="cn-x" aria-label="关闭">×</button></div>
    <div class="cn-list">${friends.map(f => `<label class="fz-pick">
      <input type="checkbox" value="${Number(f.id)}">
      <b>${esc(f.alias || f.username)}</b>
      <span class="tiny">${esc(f.username || '')}</span></label>`).join('')}</div>
    <div class="cn-foot"><span class="tiny" id="cn-hint">已选 0 / 10 · 对方收到后可附议</span>
      <button type="button" class="btn primary sm" id="cn-go" disabled>发送</button></div>
  </div>`;
  document.body.appendChild(mask);
  const close = () => mask.remove();
  mask.querySelector('.cn-x').onclick = close;
  mask.addEventListener('click', ev => { if (ev.target === mask) close(); });

  const boxes = Array.from(mask.querySelectorAll('input[type=checkbox]'));
  const sync = () => {
    const n = boxes.filter(b => b.checked).length;
    mask.querySelector('#cn-hint').textContent = '已选 ' + n + ' / 10 · 对方收到后可附议';
    mask.querySelector('#cn-go').disabled = n === 0 || n > 10;
  };
  boxes.forEach(b => b.addEventListener('change', sync));

  mask.querySelector('#cn-go').onclick = async () => {
    const ids = boxes.filter(b => b.checked).map(b => Number(b.value));
    if (!ids.length || ids.length > 10) return;
    const go = mask.querySelector('#cn-go');
    go.disabled = true;
    go.textContent = '发送中…';
    try {
      const r = await api(`/api/conclusions/${cid}/cards`, { method: 'POST', body: { friend_ids: ids } });
      close();
      toast(r.message || ('已发给 ' + (r.count || ids.length) + ' 位好友'));
      if (trigger) trigger.blur();
    } catch (e) {
      toast(e.message, true);
      go.disabled = false;
      go.textContent = '发送';
    }
  };
}

async function loadConclusions(q = '') {
  if (!conclBox) return;
  try {
    const r = await api(`/api/projects/${PID}/conclusions?q=${encodeURIComponent(q)}`);
    conclBox.innerHTML = (r.items || []).map(conclHtml).join('') ||
      '<div class="side-empty">没有匹配的结论</div>';
    bindConclActions();
  } catch (e) { toast(e.message, true); }
}

const btnConclSearch = document.getElementById('btn-concl-search');
if (btnConclSearch) btnConclSearch.onclick = () => {
  loadConclusions((document.getElementById('concl-q') || {}).value || '');
};
const conclQ = document.getElementById('concl-q');
if (conclQ) conclQ.onkeydown = ev => { if (ev.key === 'Enter') btnConclSearch.click(); };
bindConclActions();

const btnConclNew = document.getElementById('btn-concl-new');
if (btnConclNew) btnConclNew.onclick = () => {
  if (document.getElementById('concl-form')) return;
  const form = document.createElement('div');
  form.id = 'concl-form';
  form.className = 'concl-form';
  form.innerHTML = `
    <input type="text" id="cf-title" placeholder="结论标题（一句话，如「学习率 0.1 收敛更稳」）">
    <textarea id="cf-body" rows="2" placeholder="结论正文：在什么数据/设置下得到了什么结果"></textarea>
    <input type="text" id="cf-cond" placeholder="适用条件（可选）">
    <input type="text" id="cf-counter" placeholder="反例 / 失效场景（可选）">
    <input type="text" id="cf-tags" placeholder="标签，逗号分隔（可选）">
    <div style="margin-top:6px">
      <button class="btn sm" id="cf-save">保存</button>
      <button class="btn ghost sm" id="cf-cancel">取消</button>
    </div>`;
  conclBox.parentNode.insertBefore(form, conclBox);
  document.getElementById('cf-cancel').onclick = () => form.remove();
  document.getElementById('cf-save').onclick = async () => {
    const title = document.getElementById('cf-title').value.trim();
    if (title.length < 4) return toast('标题至少 4 个字', true);
    try {
      await api(`/api/projects/${PID}/conclusions`, {
        method: 'POST',
        body: {
          title,
          body: document.getElementById('cf-body').value.trim(),
          conditions: document.getElementById('cf-cond').value.trim(),
          counterexamples: document.getElementById('cf-counter').value.trim(),
          tags: document.getElementById('cf-tags').value.trim(),
        },
      });
      form.remove();
      toast('结论卡已保存');
      loadConclusions();
    } catch (e) { toast(e.message, true); }
  };
};

/* ---------------- F11 团队模板 ---------------- */
const btnTplSave = document.getElementById('btn-tpl-save');
if (btnTplSave) btnTplSave.onclick = async () => {
  const eid = (document.getElementById('tpl-exp') || {}).value || '';
  const name = (document.getElementById('tpl-name') || {}).value.trim();
  if (!eid) return toast('先选择要另存的实验', true);
  if (!name) return toast('填写模板名', true);
  btnTplSave.disabled = true;
  try {
    await api(`/api/projects/${PID}/templates`, {
      method: 'POST', body: { experiment_id: Number(eid), name },
    });
    toast('模板已保存，新建实验时可选用');
    location.reload();
  } catch (e) { toast(e.message, true); }
  finally { btnTplSave.disabled = false; }
};

const tplList = document.getElementById('tpl-list');
if (tplList) tplList.querySelectorAll('.concl-del').forEach(btn => btn.onclick = async () => {
  if (!confirm('删除这个模板？')) return;
  try {
    await api(`/api/projects/${PID}/templates/${btn.dataset.tid}`, { method: 'DELETE' });
    btn.closest('.tpl-card').remove();
    toast('已删除');
  } catch (e) { toast(e.message, true); }
});

/* ---------------- F12 预约对账 ---------------- */
const btnReconcile = document.getElementById('btn-gpu-reconcile');
if (btnReconcile) btnReconcile.onclick = async () => {
  btnReconcile.disabled = true;
  try {
    const r = await api(`/api/projects/${PID}/gpu/reconcile?days=14`);
    const sum = document.getElementById('gpu-reconcile-summary');
    if (sum) sum.textContent = `平均使用率 ${(r.avg_utilization * 100).toFixed(1)}%，爽约 ${(r.noshow || []).length} 次`;
    const box = document.getElementById('gpu-reconcile');
    const rows = r.windows || [];
    box.innerHTML = rows.length ? `<table class="grid-table">
      <thead><tr><th>成员</th><th>卡</th><th>窗口</th><th>使用率</th><th>状态</th></tr></thead><tbody>` +
      rows.map(w => `<tr>
        <td>${esc(w.username || ('用户 ' + w.user_id))}</td>
        <td>${esc(w.resource_name || '—')}${w.gpu_index != null ? ' #' + w.gpu_index : ''}</td>
        <td class="tiny">${fmtTs(w.start_at)} → ${fmtTs(w.end_at)}</td>
        <td>${(w.utilization * 100).toFixed(1)}%</td>
        <td>${w.noshow ? '<span class="pill sm bad">爽约</span>' : ''}
            ${w.overrun ? '<span class="pill sm warn">超时占用</span>' : ''}
            ${!w.noshow && !w.overrun ? '<span class="pill sm ok">正常</span>' : ''}</td>
      </tr>`).join('') + '</tbody></table>'
      : '<div class="side-empty">近 14 天没有预约记录</div>';
  } catch (e) { toast(e.message, true); }
  finally { btnReconcile.disabled = false; }
};

function fmtTs(ts) {
  return fmt.date(ts);
}

/* ---------------- U6 待审批命令收件箱 ---------------- */
const approvalsBox = document.getElementById('command-approvals');

function dangerMark(cmd) {
  const re = /(rm\s+-rf\b[^\s]*|\/dev\/sd[a-z]\d?|drop\s+table\s+\w+|mkfs\.\w+|shutdown|reboot)/gi;
  return esc(cmd || '').replace(re, m => `<mark class="danger-mark">${m}</mark>`);
}

async function loadApprovals() {
  if (!approvalsBox) return;
  const list = document.getElementById('approvals-list');
  if (!list) return;
  try {
    const d = await api(`/api/projects/${PID}/command-approvals?status=pending`);
    const rows = d.approvals || [];
    const cnt = document.getElementById('approvals-count');
    if (cnt) cnt.textContent = rows.length ? `（${rows.length}）` : '';
    approvalsBox.hidden = !rows.length;
    if (!rows.length) { list.innerHTML = ''; return; }
    list.innerHTML = rows.map(a => {
      const left = Math.max(0, Math.round(Number(a.expires_at || 0) - Date.now() / 1000));
      return `<div class="approval-item" data-id="${a.id}" data-exp="${a.expires_at || 0}">
        <div class="approval-cmd mono">${dangerMark(a.command)}</div>
        <div class="tiny faint">申请人 #${a.requested_by}${a.requester_role ? ' · ' + esc(a.requester_role) : ''}${a.matched_rule ? ' · 规则：' + esc(a.matched_rule) : ''} · <span class="approval-left">${left ? left + ' 秒后过期' : '已过期'}</span></div>
        <div class="approval-actions">
          <button type="button" class="btn sm" data-approve="1">允许一次</button>
          <button type="button" class="btn sm danger" data-deny="1">拒绝</button>
        </div>
      </div>`;
    }).join('');
    list.querySelectorAll('.approval-item').forEach(el => {
      const id = Number(el.dataset.id);
      const ok = el.querySelector('[data-approve]');
      const no = el.querySelector('[data-deny]');
      if (ok) ok.onclick = () => decideApproval(id, true);
      if (no) no.onclick = () => decideApproval(id, false);
    });
  } catch (e) { /* 无权限或接口异常：不渲染，不影响页面其他部分 */ }
}

async function decideApproval(id, approve) {
  let note = '';
  if (approve && !window.confirm('允许执行这条命令？批准后终端会立即执行。')) return;
  if (!approve) note = window.prompt('拒绝原因（可选，会回显给申请人）：', '') || '';
  try {
    await api(`/api/command-approvals/${id}/decide`, { method: 'POST', body: { approve, note } });
    toast(approve ? '已批准，终端将执行该命令' : '已拒绝');
    loadApprovals();
  } catch (e) { toast(e.message, true); }
}

function tickApprovals() {
  if (!approvalsBox) return;
  document.querySelectorAll('#approvals-list .approval-item').forEach(el => {
    const left = Math.max(0, Math.round(Number(el.dataset.exp || 0) - Date.now() / 1000));
    const span = el.querySelector('.approval-left');
    if (span) span.textContent = left ? `${left} 秒后过期` : '已过期';
    if (!left) el.querySelectorAll('button[data-approve]').forEach(b => { b.disabled = true; });
  });
}

if (approvalsBox) {
  loadApprovals();
  setInterval(tickApprovals, 1000);
  setInterval(loadApprovals, 20000);
}

/* ---------------- N2 组合矩阵 + N8 性价比（第十三版） ---------------- */
var PF_DATA = null;
var PF_ROI = null;
var PF_SORT = { key: "last_run_at", dir: -1 };

function pfNum(v, d = 4) { return v == null ? '—' : Number(v).toFixed(d); }

function pfDelta(v) {
  if (v == null) return '<span class="tiny faint">—</span>';
  const cls = v > 0 ? 'ok' : (v < 0 ? 'err' : 'idle');
  return `<span class="badge ${cls}">${v > 0 ? '+' : ''}${Number(v).toFixed(4)}</span>`;
}

function pfTime(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  return `${d.getMonth() + 1}-${String(d.getDate()).padStart(2, '0')} `
    + `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function pfRows() {
  if (!PF_DATA) return [];
  const sel = document.getElementById('portfolio-filter');
  const filter = (sel && sel.value) || 'all';
  const now = Date.now() / 1000;
  let rows = PF_DATA.experiments.slice();
  if (filter === 'unmet') rows = rows.filter(r => r.criteria_total > 0 && r.criteria_hit < r.criteria_total);
  else if (filter === 'failed') rows = rows.filter(r => r.runs_failed > 0);
  else if (filter === 'week') rows = rows.filter(r => Number(r.last_run_at || r.updated_at || 0) > now - 7 * 86400);
  const { key, dir } = PF_SORT;
  rows.sort((a, b) => {
    const va = a[key], vb = b[key];
    if (va == null && vb == null) return 0;
    if (va == null) return 1;                 // 缺值永远排最后，不假装是 0
    if (vb == null) return -1;
    return (va > vb ? 1 : va < vb ? -1 : 0) * dir;
  });
  return rows;
}

function renderPortfolio() {
  const tbody = document.querySelector('#portfolio-table tbody');
  if (!tbody || !PF_DATA) return;
  const rows = pfRows();
  const t = PF_DATA.totals || {};
  const sum = document.getElementById('portfolio-summary');
  if (sum) {
    sum.textContent = `${t.experiments || 0} 个实验 · ${t.runs || 0} 次运行 · 失败 ${t.failed || 0}`
      + ` · 判据 ${t.criteria_hit || 0}/${t.criteria_total || 0} · 花费 ¥${Number(t.cost || 0).toFixed(2)}`;
  }
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="11" class="tiny faint">这个筛选下没有实验。</td></tr>';
    return;
  }
  tbody.innerHTML = rows.map(r => `
    <tr data-eid="${r.id}" style="cursor:pointer">
      <td><b>${esc(r.title)}</b>${r.archived ? ' <span class="badge idle">已归档</span>' : ''}</td>
      <td>${esc(r.status || '')}</td>
      <td class="mono">${r.primary_metric ? esc(r.primary_metric) + ' ' + pfNum(r.primary_value)
        : '<span class="tiny faint">未运行</span>'}</td>
      <td>${pfDelta(r.delta)}</td>
      <td class="mono">${r.runs_finished}/${r.runs_total}${r.runs_failed
        ? ` <span class="badge err">败 ${r.runs_failed}</span>` : ''}</td>
      <td>${r.criteria_total ? `${r.criteria_hit}/${r.criteria_total}${r.criteria_locked ? '' : ' <span class="tiny faint">未锁</span>'}`
        : '<span class="tiny faint">未设判据</span>'}</td>
      <td>${r.hyp_total ? `${r.hyp_supported}/${r.hyp_total}` : '<span class="tiny faint">—</span>'}</td>
      <td>${r.conclusions || '<span class="tiny faint">—</span>'}</td>
      <td class="mono">${r.cost ? '¥' + Number(r.cost).toFixed(2) : '<span class="tiny faint">—</span>'}</td>
      <td class="mono">${r.cost_per_point == null ? '<span class="tiny faint">—</span>'
        : '¥' + Number(r.cost_per_point).toFixed(2)}</td>
      <td class="tiny faint">${pfTime(r.last_run_at || r.updated_at)}</td>
    </tr>`).join('');
  tbody.querySelectorAll('tr[data-eid]').forEach(tr => {
    tr.onclick = () => { location.href = '/exp/' + tr.dataset.eid; };
  });
  renderRoiTip();
}

function renderRoiTip() {
  const box = document.getElementById('roi-box');
  if (!box || !PF_DATA) return;
  const cand = PF_DATA.experiments.filter(r => r.cost_per_point != null)
    .sort((a, b) => a.cost_per_point - b.cost_per_point).slice(0, 3);
  let text = cand.length
    ? '性价比前三：' + cand.map(r => `${r.title}（¥${Number(r.cost_per_point).toFixed(2)}/点）`).join('、')
    : '还没有可计算的性价比：需要有对照 run、正收益与计价花费。';
  if (PF_ROI && PF_ROI.tight) {
    const adv = PF_ROI.advice || [];
    text += ' · ' + (PF_ROI.advice_note || '预算吃紧，可按性价比优先放行');
    if (adv.length) text += '：' + adv.map(x => x.title).join(' → ');
    else text += '（暂时没有可排序的实验）';
  }
  box.textContent = text;
}

async function loadPortfolio(force) {
  const box = document.getElementById('portfolio-box');
  if (!box) return;
  if (PF_DATA && !force) { renderPortfolio(); renderRoiTip(); return; }
  box.hidden = false;
  try {
    const [pf, roi] = await Promise.all([
      api(`/api/projects/${PID}/portfolio`, { fresh: true }),
      api(`/api/projects/${PID}/roi`, { fresh: true }).catch(() => null),
    ]);
    PF_DATA = pf;
    PF_ROI = roi;
    renderPortfolio();
    renderRoiTip();
    renderMetaGroups();
  } catch (e) {
    const sum = document.getElementById('portfolio-summary');
    if (sum) sum.textContent = '矩阵加载失败：' + e.message;
  }
}

const pfFilter = document.getElementById('portfolio-filter');
if (pfFilter) pfFilter.onchange = renderPortfolio;
const pfReload = document.getElementById('btn-portfolio-reload');
if (pfReload) pfReload.onclick = () => loadPortfolio(true);
document.querySelectorAll('#portfolio-table th[data-sort]').forEach(th => {
  th.style.cursor = 'pointer';
  th.onclick = () => {
    const key = th.dataset.sort;
    PF_SORT = { key, dir: PF_SORT.key === key ? -PF_SORT.dir : -1 };
    renderPortfolio();
  };
});

/* ---------------- N3 失败聚类（第十三版） ---------------- */
var FC_DATA = null;
var FC_OPEN = {};

function fcTime(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  return `${d.getMonth() + 1}-${String(d.getDate()).padStart(2, '0')} `
    + `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function fcCluster(c) {
  const opened = !!FC_OPEN[c.signature];
  const runs = c.runs || [];
  const rows = runs.map(r => `
    <div class="tiny" style="padding:2px 0">
      <a href="/exp/${r.experiment_id}" class="link">#${r.id}</a>
      ${esc(r.experiment_title || '')}
      · ${esc(r.status || '')}
      ${r.exit_code ? `· exit ${esc(r.exit_code)}` : ''}
      · <span class="faint">${fcTime(r.at)}</span>
    </div>`).join('');
  const expList = (c.experiments || []).map(e => esc(e.title || ('#' + e.id))).join('、');
  return `<div class="fc-cluster" data-sig="${esc(c.signature)}"
       style="border:1px solid var(--line,#e5e5e5);border-radius:8px;padding:8px;margin:8px 0">
    <div style="display:flex;gap:8px;align-items:flex-start;flex-wrap:wrap">
      <div style="flex:1;min-width:220px">
        <b>${esc(c.label || '未识别')}</b>
        ${c.ignored ? `<span class="badge idle">已忽略${c.ignored_by ? ' · ' + esc(c.ignored_by) : ''}</span>` : ''}
        ${c.severity === 'high' ? '<span class="badge err">高</span>' : ''}
        <div class="tiny faint" style="margin:2px 0">${esc(c.sample || '')}</div>
        <div class="tiny faint">
          ${c.run_count} 次运行 · ${c.experiment_count} 个实验 · 首现 ${fcTime(c.first_at)}
          · 最近 ${fcTime(c.last_at)}${c.exit_codes && c.exit_codes.length
            ? ' · exit ' + c.exit_codes.map(esc).join('/') : ''}
        </div>
        ${c.cause ? `<div class="tiny" style="margin-top:2px">判断：${esc(c.cause)}${c.heal && c.heal.note ? '（' + esc(c.heal.note) + '）' : ''}</div>` : ''}
        ${c.fixes && c.fixes.length ? `<div class="tiny faint">建议：${c.fixes.map(esc).join('；')}</div>` : ''}
        ${expList ? `<div class="tiny faint">涉及实验：${expList}</div>` : ''}
      </div>
      <div style="display:flex;gap:4px;flex-wrap:wrap">
        <button class="btn ghost sm" data-fc-toggle="${esc(c.signature)}">${opened ? '收起' : '看 run'}</button>
        ${CAN_WRITE ? `<button class="btn ghost sm" data-fc-requeue="${esc(c.signature)}">重排</button>` : ''}
        ${CAN_WRITE ? `<button class="btn ghost sm" data-fc-ignore="${esc(c.signature)}">${c.ignored ? '取消忽略' : '标记忽略'}</button>` : ''}
      </div>
    </div>
    ${opened ? `<div style="margin-top:6px;max-height:220px;overflow:auto">${rows || '<div class="tiny faint">没有 run 明细</div>'}</div>` : ''}
  </div>`;
}

function renderFailures() {
  const box = document.getElementById('fc-list');
  if (!box || !FC_DATA) return;
  const sum = document.getElementById('fc-summary');
  const clusters = FC_DATA.clusters || [];
  const t = FC_DATA.totals || {};
  if (sum) {
    sum.textContent = clusters.length
      ? ` · ${t.clusters || 0} 类 / ${t.runs || 0} 个失败 run${t.ignored ? ` · 已忽略 ${t.ignored}` : ''}`
      : ' · 没有失败记录';
  }
  if (!clusters.length) {
    box.innerHTML = '<div class="tiny faint">这段时间没有失败的 run。'
      + '换更长的范围试试，或去实验页看失败诊断。</div>';
    return;
  }
  box.innerHTML = clusters.map(fcCluster).join('');
  box.querySelectorAll('[data-fc-toggle]').forEach(b => {
    b.onclick = () => {
      const sig = b.dataset.fcToggle;
      FC_OPEN[sig] = !FC_OPEN[sig];
      renderFailures();
    };
  });
  box.querySelectorAll('[data-fc-ignore]').forEach(b => {
    b.onclick = async () => {
      const sig = b.dataset.fcIgnore;
      const c = (FC_DATA.clusters || []).find(x => x.signature === sig) || {};
      try {
        await api(`/api/projects/${PID}/failures/` + (c.ignored ? 'unignore' : 'ignore'),
          { method: 'POST', body: { signature: sig } });
        toast(c.ignored ? '已取消忽略' : '已标记忽略（数据仍在，下次聚类还会出现）');
        loadFailures(true);
      } catch (e) { toast(e.message, 'err'); }
    };
  });
  box.querySelectorAll('[data-fc-requeue]').forEach(b => {
    b.onclick = async () => {
      const sig = b.dataset.fcRequeue;
      const c = (FC_DATA.clusters || []).find(x => x.signature === sig) || {};
      const ids = (c.runs || []).map(r => r.id);
      if (!ids.length) return toast('这一类没有可重排的 run', 'err');
      if (!confirm(`把这一类 ${ids.length} 个 run 按原主机重新排队？\n（只入队，不会立刻启动）`)) return;
      try {
        const r = await api(`/api/projects/${PID}/failures/requeue`,
          { method: 'POST', body: { run_ids: ids } });
        toast(`已入队 ${r.queued.length} 个，跳过 ${r.skipped.length} 个`);
      } catch (e) { toast(e.message, 'err'); }
    };
  });
}

async function loadFailures(force) {
  const box = document.getElementById('failure-clusters-box');
  if (!box) return;
  if (FC_DATA && !force) { renderFailures(); return; }
  box.open = true;
  const sel = document.getElementById('fc-days');
  const days = (sel && sel.value) || '30';
  try {
    FC_DATA = await api(`/api/projects/${PID}/failures/clusters?days=${days}`, { fresh: true });
    renderFailures();
  } catch (e) {
    const list = document.getElementById('fc-list');
    if (list) list.innerHTML = `<div class="tiny faint">失败聚类加载失败：${esc(e.message)}</div>`;
  }
}

/* ---------------- N7 跨实验合并（meta） ---------------- */
function renderMetaGroups() {
  const box = document.getElementById('meta-groups');
  if (!box) return;
  const exps = (PF_DATA && PF_DATA.experiments) || [];
  if (!exps.length) {
    box.innerHTML = '<div class="tiny faint">还没有实验，先跑起来再说合并。</div>';
    return;
  }
  // 每个实验都可以同时贡献 A/B：前一半 finished run 作 A 组、后一半作 B 组
  box.innerHTML = exps.map(e => {
    const n = (e.finished_run_ids || []).length;
    return `<div class="meta-row">
      <span class="tiny">${esc(e.title || ('#' + e.id))}
        <span class="faint">（${n} 个完成的 run）</span></span>
      <label class="tiny"><input type="checkbox" class="meta-ab" data-id="${e.id}"
        data-g="A" ${n >= 2 ? 'checked' : ''}> A 组</label>
      <label class="tiny"><input type="checkbox" class="meta-ab" data-id="${e.id}"
        data-g="B" ${n >= 2 ? 'checked' : ''}> B 组</label>
    </div>`;
  }).join('');
}

function metaSkipped(list) {
  if (!list || !list.length) return '';
  return `<div class="tiny faint" style="margin-top:6px">未纳入：`
    + list.map(x => `${esc(x.title)}（${esc(x.reason)}）`).join('；') + '</div>';
}

function renderMetaResult(r) {
  const box = document.getElementById('meta-result');
  if (!box) return;
  if (!r || !r.available) {
    box.innerHTML = `<div class="tiny faint" style="margin-top:8px">${esc((r && r.reason) || '还不能合并')}</div>`
      + metaSkipped(r && r.skipped);
    return;
  }
  const rows = (r.experiments || []).map(x => `<tr>
      <td>${esc(x.title)}</td>
      <td>${x.n_a}/${x.n_b}</td>
      <td>${Number(x.d).toFixed(2)}</td>
      <td>${(Number(x.weight_pct || 0) * 100).toFixed(0)}%</td>
    </tr>`).join('');
  box.innerHTML = `<div class="meta-out">
      <div style="margin-top:8px"><b>${esc(r.summary)}</b>
        <span class="tiny faint">· ${esc(r.interpretation)}效应 · I²=${(Number(r.i2) * 100).toFixed(0)}%
        · 固定效应 · k=${r.k}</span></div>
      <table class="lineage-table" style="margin-top:6px">
        <thead><tr><th>实验</th><th>n（A/B）</th><th>d</th><th>权重</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      <div class="tiny faint">${esc(r.note || '')}</div>
      ${metaSkipped(r.skipped)}
      ${CAN_WRITE ? '<button class="btn ghost sm" id="btn-meta-save" style="margin-top:8px">写入结论</button>' : ''}
    </div>`;
  const save = document.getElementById('btn-meta-save');
  if (save) save.onclick = () => saveMetaConclusion(r);
}

async function saveMetaConclusion(r) {
  const expText = (r.experiments || []).map(x =>
    `${x.title}（n=${x.n_a}/${x.n_b}，d=${Number(x.d).toFixed(2)}）`).join('；');
  const body = `${r.summary}。\n合并方法：固定效应，k=${r.k}，I²=${(Number(r.i2) * 100).toFixed(0)}%。\n`
    + `逐实验：${expText}。\n（只合并做过这组对比的实验，不外推。）`;
  const skipped = (r.skipped || []).map(x => `${x.title}：${x.reason}`).join('；');
  try {
    await api(`/api/projects/${PID}/conclusions`, {
      method: 'POST',
      body: {
        title: `跨实验合并（k=${r.k}）：${r.metric}`,
        body,
        conditions: `仅适用于已纳入的 ${r.k} 个实验；指标 ${r.metric}`,
        counterexamples: skipped,
        tags: 'meta,跨实验合并',
      },
    });
    toast('已写入结论库');
    if (typeof loadConclusions === 'function') loadConclusions();
  } catch (e) { toast(e.message, true); }
}

async function runMeta() {
  const picks = { A: [], B: [] };
  const picked = {};
  document.querySelectorAll('.meta-ab:checked').forEach(cb => {
    const id = Number(cb.dataset.id);
    (picked[id] = picked[id] || new Set()).add(cb.dataset.g);
  });
  (PF_DATA && PF_DATA.experiments || []).forEach(e => {
    const g = picked[e.id];
    if (!g) return;
    const ids = e.finished_run_ids || [];
    if (g.has('A') && g.has('B')) {
      const half = Math.floor(ids.length / 2);
      picks.A.push({ experiment_id: e.id, run_ids: ids.slice(0, half) });
      picks.B.push({ experiment_id: e.id, run_ids: ids.slice(half) });
    } else if (g.has('A')) {
      picks.A.push({ experiment_id: e.id, run_ids: [] });
    } else {
      picks.B.push({ experiment_id: e.id, run_ids: [] });
    }
  });
  if (!picks.A.length || !picks.B.length) {
    return toast('A 组和 B 组都至少要选 1 个实验', true);
  }
  const metric = (document.getElementById('meta-metric').value || '').trim();
  const direction = document.getElementById('meta-direction').value;
  const box = document.getElementById('meta-result');
  try {
    const r = await api(`/api/projects/${PID}/meta`,
      { method: 'POST', body: { metric, direction, groups: picks } });
    renderMetaResult(r);
  } catch (e) {
    const comp = e && e.data && e.data.comparability;
    if (comp) {
      const facs = (comp.factors || []).filter(f => !f.ok)
        .map(f => `<li><b>${esc(f.label)}</b>：${esc(f.why || '')} → ${esc(f.suggestion || '')}</li>`)
        .join('');
      box.innerHTML = `<div class="meta-block">
        <b>${esc(e.message)}</b>
        <div class="tiny faint">${esc(comp.summary || '')}</div>
        <ul class="diff-list">${facs || '<li>未给出具体因素</li>'}</ul>
      </div>`;
    } else {
      box.innerHTML = `<div class="tiny faint">${esc(e.message)}</div>`;
    }
  }
}

const metaBtn = document.getElementById('btn-meta-run');
if (metaBtn) metaBtn.onclick = runMeta;

const fcBox = document.getElementById('failure-clusters-box');
if (fcBox) fcBox.addEventListener('toggle', () => { if (fcBox.open) loadFailures(); });
const fcDays = document.getElementById('fc-days');
if (fcDays) fcDays.onchange = () => loadFailures(true);
const fcReload = document.getElementById('btn-fc-reload');
if (fcReload) fcReload.onclick = () => loadFailures(true);
