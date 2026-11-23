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
  if (t === 'shares') loadShares();
  if (t === 'discuss') loadChat();
  if (t === 'datasets') loadDatasets();
  if (t === 'gpu') loadGpu();
});

const viewExpBtn = document.getElementById('btn-view-experiments');
if (viewExpBtn) viewExpBtn.onclick = () => {
  const tab = document.querySelector('[data-detail-tab="experiments"]');
  if (!tab) return;
  tab.click();
  tab.scrollIntoView({ behavior: 'smooth', block: 'start' });
};

const btnSave = document.getElementById('btn-project-save');
if (btnSave) btnSave.onclick = async () => {
  const body = {
    name: document.getElementById('edit-project-name').value.trim(),
    description: document.getElementById('edit-project-desc').value.trim()
  };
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
  if (!await confirmDanger({
    title: '移除成员', level: 'warn', confirmText: '移除',
    message: '移除后该成员将失去本项目的访问权限。',
    consequences: ['该成员无法再查看本项目实验与群聊']
  })) return;
  try {
    await api('/api/projects/' + PID + '/members/' + btn.dataset.memberRemove, { method: 'DELETE' });
    toast('成员已移除'); reloadPreservingScroll();
  } catch (e) { toast(e.message, true); }
});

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
        <td class="tiny">${CAN_WRITE ? `<button class="btn ghost sm" data-ds-confirm="${d.id}">确认</button> <button class="btn ghost sm" data-ds-del="${d.id}">删除</button>` : '—'}</td>
      </tr>`).join('') + '</tbody></table>';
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
  } catch (e) { box.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
}

function gpuTime(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  return (d.getMonth() + 1) + '/' + d.getDate() + ' ' +
    String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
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
    note: document.getElementById('gpu-res-note').value.trim()
  };
  if (!body.resource_id || !body.start_at || !body.end_at) return toast('选择 GPU 并填写起止时间', true);
  try {
    await api(`/api/projects/${PID}/gpu/schedule`, { method: 'POST', body });
    toast('排队申请已提交'); loadGpu();
  } catch (e) { toast(e.message, true); }
};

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
