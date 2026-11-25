(function () {
  const modal = document.getElementById('share-modal');
  const eid = window.__EXP__ && window.__EXP__.id;
  function close() { modal.style.display = 'none'; document.getElementById('btn-share-settings').focus(); }
  document.getElementById('btn-share-settings').onclick = () => {
    modal.style.display = 'flex';
    const first = modal.querySelector('button:not([disabled]), input:not([disabled]), select:not([disabled])');
    if (first) first.focus();
    loadShares();
  };
  document.getElementById('share-close').onclick = close;
  modal.onclick = e => { if (e.target === modal) close(); };
  document.addEventListener('keydown', e => {
    if (modal.style.display === 'none') return;
    if (e.key === 'Escape') { close(); return; }
    trapDrawerFocus(modal, e);   // T35：焦点不跑到背后的页面上
  });

  async function loadShares() {
    const box = document.getElementById('share-list');
    if (!box) return;
    try {
      const list = await api('/api/experiments/' + eid + '/shares');
      if (!list.length) { box.innerHTML = '<div class="tiny faint">还没有分享链接。</div>'; return; }
      box.innerHTML = '<table class="grid-table" style="width:100%"><thead><tr><th>链接</th><th>密码</th><th>到期</th><th>访问</th><th></th></tr></thead><tbody>' +
        list.map(s => `<tr>
          <td class="mono tiny"><a href="${esc(s.url)}" target="_blank" rel="noopener" style="color:var(--accent)">打开 ↗</a></td>
          <td class="tiny">${s.has_password ? '有' : '无'}${s.redact ? ' · 脱敏' : ''}</td>
          <td class="tiny mono">${s.expires_at ? fmtTime(s.expires_at) : '永不'}</td>
          <td class="tiny mono">${s.views}${s.max_views ? '/' + s.max_views : ''}</td>
          <td>${s.revoked ? '<span class="tiny faint">已撤销</span>' : `<button class="btn ghost sm" data-revoke="${s.id}">撤销</button>`}</td>
        </tr>`).join('') + '</tbody></table>';
      box.querySelectorAll('[data-revoke]').forEach(b => b.onclick = async () => {
        if (!await confirmDanger({ title: '撤销分享链接', level: 'warn', message: '撤销后立即失效，访客将无法再访问。', confirmText: '撤销' })) return;
        try { await api('/api/shares/' + b.dataset.revoke, { method: 'DELETE' }); toast('已撤销'); loadShares(); }
        catch (e) { toast(e.message, true); }
      });
    } catch (e) { box.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
  }

  const pwdToggle = document.getElementById('sh-pwd-toggle');
  if (pwdToggle) pwdToggle.onclick = () => {
    const pwd = document.getElementById('sh-pwd');
    const show = pwd.type === 'password';
    pwd.type = show ? 'text' : 'password';
    pwdToggle.textContent = show ? '隐藏' : '显示';
  };
  const createBtn = document.getElementById('sh-create');
  if (createBtn) createBtn.onclick = async () => {
    const body = {
      ttl_hours: Number(document.getElementById('sh-ttl').value),
      max_views: Number(document.getElementById('sh-views').value),
      password: document.getElementById('sh-pwd').value.trim(),
      redact: document.getElementById('sh-redact').checked
    };
    try {
      const r = await api('/api/experiments/' + eid + '/shares', { method: 'POST', body });
      const url = location.origin + r.share.url;
      document.getElementById('share-result').innerHTML =
        '<div class="hint share-link-box" style="margin:0 0 14px;word-break:break-all">链接已创建：<a href="' + esc(url) + '" target="_blank" rel="noopener" style="color:var(--accent)">' + esc(url) + '</a><button type="button" class="btn sm" id="sh-copy">复制</button></div>';
      const copyBtn = document.getElementById('sh-copy');
      if (copyBtn) copyBtn.onclick = async () => {
        try {
          await navigator.clipboard.writeText(url);
          toast({ message: '链接已复制', type: 'success' });
        } catch (e) { toast('复制失败，请手动选中链接', true); }
      };
      toast({ message: '分享链接已创建', type: 'success' });
      loadShares();
    } catch (e) { toast(e.message, true); }
  };
})();

// 标签编辑 / 归档
(function () {
  const eid = window.__EXP__ && window.__EXP__.id;
  const btnTags = document.getElementById('btn-tags');
  if (btnTags) btnTags.onclick = async () => {
    const cur = (window.__EXP__ && window.__EXP__.tags) || '';
    const val = await askInput({
      title: '编辑标签', label: '标签（逗号分隔，最多 20 个）',
      value: cur, placeholder: '例：医学VQA, 幻觉检测, 基线复现',
      confirmText: '保存'
    });
    if (val === null) return;
    try {
      const r = await api('/api/experiments/' + eid + '/tags', { method: 'POST', body: { tags: val } });
      window.__EXP__.tags = r.tags.join(',');
      toast(r.tags.length ? '标签已更新：' + r.tags.join(', ') : '标签已清空');
    } catch (e) { toast(e.message, true); }
  };
  const btnArch = document.getElementById('btn-archive');
  if (btnArch) btnArch.onclick = async () => {
    const archived = !!(window.__EXP__ && window.__EXP__.archived);
    if (!await confirmDanger({
      title: archived ? '取消归档实验' : '归档实验', level: 'warn',
      message: archived ? '取消归档后实验会重新出现在首页。' : '归档后实验默认不在首页显示，随时可以取消归档。',
      confirmText: archived ? '取消归档' : '归档'
    })) return;
    try {
      const r = await api('/api/experiments/' + eid + '/archive', { method: 'POST', body: { archived: !archived } });
      window.__EXP__.archived = r.archived ? 1 : 0;
      btnArch.textContent = r.archived ? '取消归档' : '归档';
      const backTo = !r.archived;
      toast({
        message: r.archived ? '已归档，可在 6 秒内撤销' : '已取消归档，可在 6 秒内撤销',
        type: 'warn', duration: 6000,
        action: {
          label: '撤销',
          onClick: async () => {
            try {
              const rr = await api('/api/experiments/' + eid + '/archive', { method: 'POST', body: { archived: backTo } });
              window.__EXP__.archived = rr.archived ? 1 : 0;
              btnArch.textContent = rr.archived ? '取消归档' : '归档';
              api('/api/audit', { method: 'POST', body: { action: 'ui_undo', detail: { target: 'archive', experiment_id: eid } } })
                .catch(e => console.debug('[audit] 上报失败', e && e.message));
              toast({ message: '已撤销归档操作', type: 'success' });
            } catch (e) { toast(e.message, true); }
          }
        }
      });
    } catch (e) { toast(e.message, true); }
  };
  if (btnArch && window.__EXP__ && window.__EXP__.archived) btnArch.textContent = '取消归档';
})();

// 删除实验
(function () {
  const eid = window.__EXP__ && window.__EXP__.id;
  const btn = document.getElementById('btn-delete-exp');
  if (!btn || !eid) return;
  btn.onclick = async () => {
    const title = (window.__EXP__ && window.__EXP__.title) || ('实验 #' + eid);
    const ok = await confirmDanger({
      title: '删除实验',
      message: '即将删除实验「' + title + '」，此操作不可恢复。',
      consequences: ['运行记录、指标与日志', '审计轨迹、分享链接与访客批注'],
      requireText: title,
      confirmText: '删除实验'
    });
    if (!ok) return;
    btn.disabled = true;
    btn.textContent = '待删除…';
    runUndoable(
      `实验「${title}」将在 6 秒后删除`,
      async () => {
        try {
          await api('/api/experiments/' + eid, { method: 'DELETE' });
          toast({ message: '实验已删除，正在返回首页…', type: 'success' });
          setTimeout(() => { location.href = '/'; }, 400);
        } catch (e) {
          btn.disabled = false;
          btn.textContent = '删除实验';
          toast(e.message, true);
        }
      },
      {
        duration: 6000, undoLabel: '撤销删除', cancelMessage: '已取消删除',
        onCancel: () => { btn.disabled = false; btn.textContent = '删除实验'; },
        auditAction: 'ui_undo_delete_exp'
      }
    );
  };
})();
