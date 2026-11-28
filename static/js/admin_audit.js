/* E2 审计日志检索页：筛选、分页、CSV 导出（仅管理员可见）。 */
(function () {
  'use strict';

  const $ = (sel, root) => (root || document).querySelector(sel);
  const state = { page: 1, pages: 1, total: 0 };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }

  function fmtTime(ts) {
    if (!ts) return '—';
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return '—';
    const p = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
      `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function params(extra) {
    const fd = new FormData($('#au-form'));
    const sp = new URLSearchParams();
    fd.forEach((value, key) => {
      const v = String(value == null ? '' : value).trim();
      if (v !== '' && !(key === 'days' && v === '0')) sp.set(key, v);
    });
    if (extra) Object.keys(extra).forEach(k => sp.set(k, extra[k]));
    return sp;
  }

  function rangeLabel() {
    const from = ($('#au-from').value || '').trim();
    const to = ($('#au-to').value || '').trim();
    if (from || to) return `${from || '不限'} ~ ${to || '今天'}`;
    const days = $('#au-days').value;
    return days === '1' ? '今天' : `近 ${days} 天`;
  }

  function render(items) {
    const tbody = $('#au-rows');
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="faint">没有符合条件的记录</td></tr>';
      return;
    }
    tbody.innerHTML = items.map(it => {
      const who = esc(it.username || '—');
      const actor = it.actor && it.actor !== it.username
        ? `<span class="faint"> · ${esc(it.actor)}</span>` : '';
      const exp = it.experiment_id
        ? `<a class="link" href="/experiments/${it.experiment_id}">${esc(it.experiment_title || ('#' + it.experiment_id))}</a>`
        : '<span class="faint">—</span>';
      const detail = it.detail && Object.keys(it.detail).length
        ? `<code class="au-detail" title="${esc(JSON.stringify(it.detail))}">${esc(JSON.stringify(it.detail))}</code>`
        : '<span class="faint">—</span>';
      return `<tr>
        <td class="mono nowrap">${fmtTime(it.ts)}</td>
        <td>${who}${actor}</td>
        <td class="mono">${esc(it.action || '—')}</td>
        <td class="tiny">${esc(it.stage || '—')}</td>
        <td class="tiny">${esc(it.decision || '—')}</td>
        <td class="tiny">${exp}</td>
        <td>${detail}</td>
      </tr>`;
    }).join('');
  }

  function syncPager() {
    $('#au-prev').disabled = state.page <= 1;
    $('#au-next').disabled = state.page >= state.pages;
    $('#au-page').textContent = `${state.page} / ${state.pages}`;
    $('#au-count').textContent = state.total ? `共 ${state.total} 条` : '—';
  }

  async function load(page) {
    state.page = Math.max(1, page || 1);
    const sp = params({ page: state.page });
    try {
      const data = await api('/api/admin/audit?' + sp.toString(), { noCache: true });
      state.pages = data.pages || 1;
      state.total = data.total || 0;
      if (state.page > state.pages) { state.page = state.pages; }
      render(data.items || []);
      syncPager();
      $('#au-summary').textContent =
        `${rangeLabel()} · 第 ${state.page} / ${state.pages} 页 · 共 ${state.total} 条`;
      $('#au-stamp').textContent = fmtTime(data.generated_at || Date.now() / 1000);
      $('#au-export').href = '/api/admin/audit?' + params({ format: 'csv' }).toString();
    } catch (e) {
      toast(e && e.message ? e.message : '审计日志加载失败', true);
      $('#au-rows').innerHTML =
        '<tr><td colspan="7" class="faint">加载失败，请稍后重试</td></tr>';
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    $('#au-form').addEventListener('submit', ev => {
      ev.preventDefault();
      load(1);
    });
    $('#au-refresh').addEventListener('click', () => load(state.page));
    $('#au-prev').addEventListener('click', () => load(state.page - 1));
    $('#au-next').addEventListener('click', () => load(state.page + 1));
    $('#au-reset').addEventListener('click', () => {
      $('#au-form').reset();
      $('#au-days').value = '7';
      load(1);
    });
    load(1);
  });
})();
