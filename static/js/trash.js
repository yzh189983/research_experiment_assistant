/* R3：回收站危险操作统一走全站 confirmDanger（与首页删除实验同一套键盘 / 焦点 / 文案） */
(function () {
  'use strict';
  const list = document.getElementById('trash-list');
  function refresh() { location.reload(); }

  async function purgeOne(item, eid, title) {
    const ok = await confirmDanger({
      title: '彻底删除实验',
      message: '即将永久删除实验「' + title + '」，这一步不可恢复。',
      consequences: ['run、日志与指标', '复现包与运行产物', '审计轨迹、分享链接与访客批注'],
      requireText: title,
      confirmText: '彻底删除'
    });
    if (!ok) return false;
    await api('/api/trash/' + eid, { method: 'DELETE' });
    toast('已彻底删除');
    refresh();
    return true;
  }

  if (list) {
    list.addEventListener('click', async e => {
      const btn = e.target.closest('[data-act]');
      if (!btn) return;
      const item = btn.closest('.trash-item');
      const eid = item && item.dataset.eid;
      if (!eid) return;
      const title = (item.querySelector('b') || {}).textContent || ('实验 #' + eid);
      if (btn.dataset.act === 'restore') {
        btn.disabled = true;
        try {
          await api('/api/trash/' + eid + '/restore', { method: 'POST', body: {} });
          toast('已恢复「' + title + '」');
          refresh();
        } catch (err) {
          btn.disabled = false;
          toast((err && err.message) || '恢复失败', true);
        }
        return;
      }
      btn.disabled = true;
      try {
        const gone = await purgeOne(item, eid, title);
        if (!gone) btn.disabled = false;
      } catch (err) {
        btn.disabled = false;
        toast((err && err.message) || '删除失败', true);
      }
    });
  }

  const empty = document.getElementById('trash-empty');
  if (empty) {
    empty.addEventListener('click', async () => {
      const n = Number(empty.dataset.count || 0);
      const ok = await confirmDanger({
        title: '清空回收站',
        message: '将永久删除回收站里的全部实验（共 ' + n + ' 个），无法恢复。',
        consequences: ['所有实验的 run、日志与指标', '运行产物与复现包', '审计轨迹、分享链接与访客批注'],
        requireText: '清空',
        confirmText: '清空回收站'
      });
      if (!ok) return;
      empty.disabled = true;
      try {
        const d = await api('/api/trash/empty', { method: 'POST', body: {} });
        toast('已清理 ' + ((d && d.deleted) || 0) + ' 个实验');
        refresh();
      } catch (err) {
        empty.disabled = false;
        toast((err && err.message) || '清空失败', true);
      }
    });
  }
})();
