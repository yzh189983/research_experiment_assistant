/* 日历共享设置：好友可见开关 + 只读链接（生成 / 复制 / 撤销）。
 *
 * 只共享 日期/标题/状态；用户在计划表单里勾掉「共享」后，这条不会出现在任何视图。
 */
(function () {
  'use strict';

  const panel = document.getElementById('cal-share-panel');
  if (!panel) return;

  const scopeEl = document.getElementById('cal-share-scope');
  const daysEl = document.getElementById('cal-share-days');
  const linkBtn = document.getElementById('cal-share-link');
  const listEl = document.getElementById('cal-share-links');
  let links = [];

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));

  function fmtDay(ts) {
    if (!ts) return '';
    const d = new Date(Number(ts) * 1000);
    const p = n => String(n).padStart(2, '0');
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
  }

  function urlOf(link) {
    return location.origin + (link.url || '/cal/' + link.token);
  }

  function renderLinks() {
    if (!listEl) return;
    const alive = links.filter(l => !l.revoked);
    const dead = links.length - alive.length;
    if (!alive.length) {
      listEl.innerHTML = '<p class="tiny faint">还没有链接。分享给不用本应用的人时用这个。</p>'
        + (dead ? '<p class="tiny faint">已失效 ' + dead + ' 个</p>' : '');
      return;
    }
    listEl.innerHTML = alive.map(l =>
      '<div class="cal-share-link" data-sid="' + l.id + '">'
      + '<div class="cal-share-link-main">'
      + '<span class="tiny">' + l.days + ' 天 · 浏览 ' + (l.views || 0) + ' 次</span>'
      + '<code>' + esc(urlOf(l)) + '</code>'
      + '<span class="tiny faint">有效期至 ' + fmtDay(l.expires_at) + '</span>'
      + '</div>'
      + '<div class="cal-share-link-ops">'
      + '<button type="button" class="fz-mini-btn" data-copy="' + l.id + '">复制</button>'
      + '<button type="button" class="fz-mini-btn" data-revoke="' + l.id + '">撤销</button>'
      + '</div></div>'
    ).join('') + (dead ? '<p class="tiny faint">已失效 ' + dead + ' 个</p>' : '');
  }

  function apply(data) {
    links = (data && data.links) || [];
    if (scopeEl) scopeEl.checked = (data && data.scope) === 'friends';
    renderLinks();
  }

  async function load() {
    try {
      apply(await api('/api/calendar/share', { fresh: true }));
    } catch (e) {
      listEl.innerHTML = '<p class="tiny faint">加载共享设置失败：' + esc(e.message) + '</p>';
    }
  }

  if (scopeEl) {
    scopeEl.onchange = async () => {
      scopeEl.disabled = true;
      try {
        const data = await api('/api/calendar/share', {
          method: 'PUT',
          body: { scope: scopeEl.checked ? 'friends' : 'off' },
        });
        toast(scopeEl.checked ? '好友现在能看到你的日历了' : '已关闭好友共享');
        apply({ scope: data.scope, links: links });
      } catch (e) {
        toast(e.message, true);
        scopeEl.checked = !scopeEl.checked;
      } finally {
        scopeEl.disabled = false;
      }
    };
  }

  if (linkBtn) {
    linkBtn.onclick = async () => {
      linkBtn.disabled = true;
      try {
        await api('/api/calendar/share/link', {
          method: 'POST',
          body: { days: Number(daysEl && daysEl.value) || 14 },
        });
        await load();
        toast('链接已生成，复制给对方即可');
      } catch (e) {
        toast(e.message, true);
      } finally {
        linkBtn.disabled = false;
      }
    };
  }

  if (listEl) {
    listEl.addEventListener('click', async e => {
      const copy = e.target.closest('[data-copy]');
      if (copy) {
        const link = links.find(l => String(l.id) === copy.dataset.copy);
        if (!link) return;
        const url = urlOf(link);
        try {
          await navigator.clipboard.writeText(url);
          toast('已复制链接');
        } catch (_) {
          window.prompt('复制这个链接：', url);
        }
        return;
      }
      const revoke = e.target.closest('[data-revoke]');
      if (!revoke) return;
      if (!confirm('撤销后这个链接立刻失效，确定？')) return;
      try {
        await api('/api/calendar/share/link/' + revoke.dataset.revoke, { method: 'DELETE' });
        await load();
        toast('已撤销');
      } catch (err) {
        toast(err.message, true);
      }
    });
  }

  load();
})();
