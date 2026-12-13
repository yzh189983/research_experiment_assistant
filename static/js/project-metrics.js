/* E4：项目级指标字典 */
(function () {
  const PAGE = window.__PAGE__ || {};
  const pid = PAGE.pid;
  const list = document.getElementById('metric-def-list');
  if (!pid || !list) return;
  const canWrite = !!PAGE.canWrite;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  async function load() {
    try {
      const d = await api('/api/projects/' + pid + '/metric-defs', { fresh: true });
      const rows = (d.items || []).map(m => `
        <tr><td>${esc(m.name)}</td><td class="tiny">${esc((m.aliases || []).join(', '))}</td>
        <td class="tiny">${esc(m.unit || '—')}</td><td class="tiny">${esc(m.direction || '—')}</td>
        <td class="tiny">${esc(m.agg || '—')}</td><td class="tiny">${m.decimals || 0}</td>
        <td class="tiny">${m.experiment_id ? '实验 #' + m.experiment_id + ' 覆盖' : '项目级'}</td>
        <td>${canWrite ? `<button class="btn ghost sm danger" data-md-del="${m.id}">删除</button>` : ''}</td></tr>`).join('');
      list.innerHTML = '<table class="grid-table" style="width:100%"><thead><tr><th>指标</th><th>别名</th><th>单位</th><th>方向</th><th>聚合</th><th>小数位</th><th>作用域</th><th></th></tr></thead><tbody>' +
        (rows || '<tr><td colspan="8" class="tiny faint">项目还没有登记指标；未登记时行为与升级前一致。</td></tr>') + '</tbody></table>';
      list.querySelectorAll('[data-md-del]').forEach(btn => btn.onclick = async () => {
        try { await api('/api/projects/' + pid + '/metric-defs/' + btn.dataset.mdDel, { method: 'DELETE' }); load(); }
        catch (e) { toast(e.message, true); }
      });
    } catch (e) {
      list.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>';
    }
  }

  const save = document.getElementById('pm-save');
  if (save) save.onclick = async () => {
    try {
      await api('/api/projects/' + pid + '/metric-defs', { method: 'POST', body: {
        name: document.getElementById('pm-name').value.trim(),
        aliases: document.getElementById('pm-aliases').value,
        unit: document.getElementById('pm-unit').value.trim(),
        direction: document.getElementById('pm-direction').value,
        agg: document.getElementById('pm-agg').value,
        decimals: Number(document.getElementById('pm-decimals').value || 0),
        description: document.getElementById('pm-desc').value.trim() } });
      toast('已保存');
      load();
    } catch (e) { toast(e.message, true); }
  };
  load();
})();
