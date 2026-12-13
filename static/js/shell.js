/* E4 全局搜索（⌘K）+ E6 通知中心 —— 全站顶栏共用，无框架依赖 */
(function () {
  'use strict';

  var cmd = document.getElementById('cmdk');
  var input = document.getElementById('cmdk-input');
  var list = document.getElementById('cmdk-list');
  var hint = document.getElementById('cmdk-hint');
  var searchBtn = document.getElementById('nav-search-btn');
  var bell = document.getElementById('nav-bell');
  var bellDot = document.getElementById('nav-bell-dot');
  var panel = document.getElementById('notify-panel');
  var body = document.getElementById('notify-body');
  var readAll = document.getElementById('notify-read-all');
  var notifyFoot = document.getElementById('notify-foot');
  var cmdkAll = document.getElementById('cmdk-all');

  /* ---------------- E4 全局搜索 ---------------- */
  var items = [];
  var active = -1;
  var timer = null;
  var seq = 0;

  function openCmd() {
    if (!cmd) return;
    cmd.hidden = false;
    document.body.classList.add('cmdk-open');
    if (input) { input.value = ''; input.focus(); }
    search('');                       // 空串给最近实验，直接回车就能进
  }

  function closeCmd() {
    if (!cmd) return;
    cmd.hidden = true;
    document.body.classList.remove('cmdk-open');
    active = -1;
  }

  function render(rows, note, totals, q) {
    if (!list) return;
    items = rows || [];
    active = items.length ? 0 : -1;
    if (!items.length) {
      list.innerHTML = '<p class="cmdk-empty">' + (note || '没有匹配结果') + '</p>';
      if (hint) hint.textContent = '';
      if (cmdkAll) cmdkAll.hidden = true;
      return;
    }
    var groups = { experiment: '实验', project: '项目', conclusion: '结论', run: '运行' };
    var groupKey = { experiment: 'experiments', project: 'projects', conclusion: 'conclusions', run: 'runs' };
    var shown = {};
    var html = '';
    var lastType = '';
    items.forEach(function (it, i) {
      if (it.type !== lastType) {
        if (lastType && totals && totals[groupKey[lastType]] > shown[lastType]) {
          html += '<a class="cmdk-more" href="/search?type=' + lastType + '&q=' + encodeURIComponent(q || '') + '">'
            + (groups[lastType] || lastType) + '还有 ' + totals[groupKey[lastType]] + ' 条 · 查看全部 →</a>';
        }
        lastType = it.type;
        shown[it.type] = shown[it.type] || 0;
        html += '<div class="cmdk-group">' + (groups[it.type] || it.type)
          + (totals && totals[groupKey[it.type]] ? ' · ' + totals[groupKey[it.type]] : '') + '</div>';
      }
      shown[it.type] = (shown[it.type] || 0) + 1;
      html += '<a class="cmdk-item' + (i === active ? ' on' : '') + '" role="option"'
        + ' data-i="' + i + '" href="' + esc(it.href) + '">'
        + '<span class="cmdk-ico" aria-hidden="true">' + esc(it.icon || '·') + '</span>'
        + '<span class="cmdk-main"><b>' + esc(it.title || '') + '</b>'
        + (it.sub ? '<small>' + esc(it.sub) + '</small>' : '') + '</span>'
        + '<span class="cmdk-type">' + esc(groups[it.type] || '') + '</span></a>';
    });
    if (lastType && totals && totals[groupKey[lastType]] > shown[lastType]) {
      html += '<a class="cmdk-more" href="/search?type=' + lastType + '&q=' + encodeURIComponent(q || '') + '">'
        + (groups[lastType] || lastType) + '还有 ' + totals[groupKey[lastType]] + ' 条 · 查看全部 →</a>';
    }
    list.innerHTML = html;
    if (hint) hint.textContent = items.length + ' 条结果';
    if (cmdkAll) {
      cmdkAll.hidden = !q;
      cmdkAll.href = '/search?q=' + encodeURIComponent(q || '');
    }
  }

  function recentVisits() {
    try {
      var rows = JSON.parse(localStorage.getItem('rekit-recent-visits') || '[]') || [];
      return rows.slice(0, 5).map(function (v) {
        return { type: 'experiment', icon: '🕘', id: v.id, title: v.title || ('实验 #' + v.id),
                 sub: '最近访问', href: v.href || ('/exp/' + v.id), _visit: true };
      });
    } catch (e) { return []; }
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function move(step) {
    if (!items.length) return;
    active = (active + step + items.length) % items.length;
    var nodes = list.querySelectorAll('.cmdk-item');
    for (var i = 0; i < nodes.length; i++) nodes[i].classList.toggle('on', i === active);
    if (nodes[active]) nodes[active].scrollIntoView({ block: 'nearest' });
  }

  function go(i) {
    var it = items[i];
    if (!it) return;
    closeCmd();
    location.href = it.href;
  }

  function search(q) {
    var mine = ++seq;
    if (typeof api !== 'function') return;
    api('/api/search?limit=6&with_total=1&q=' + encodeURIComponent(q), { noCache: true })
      .then(function (data) {
        if (mine !== seq) return;       // 有更新的输入了，丢弃旧结果
        var rows = (data && data.items) || [];
        if (!q) rows = recentVisits().concat(rows);
        render(rows,
               q ? ('没有找到「' + q + '」相关内容') : '还没有实验，先去工作台新建一个',
               data && data.totals, q);
      })
      .catch(function () {
        if (mine === seq) render([], '搜索失败，请稍后再试');
      });
  }

  if (input) {
    input.addEventListener('input', function () {
      var q = input.value.trim();
      clearTimeout(timer);
      timer = setTimeout(function () { search(q); }, q ? 180 : 0);
    });
  }
  if (list) {
    list.addEventListener('click', function (e) {
      var a = e.target.closest('.cmdk-item');
      if (!a) return;
      e.preventDefault();
      go(+a.dataset.i);
    });
    list.addEventListener('mousemove', function (e) {
      var a = e.target.closest('.cmdk-item');
      if (!a) return;
      var i = +a.dataset.i;
      if (i !== active) {
        active = i;
        var nodes = list.querySelectorAll('.cmdk-item');
        for (var k = 0; k < nodes.length; k++) nodes[k].classList.toggle('on', k === i);
      }
    });
  }
  if (cmd) {
    cmd.addEventListener('click', function (e) {
      if (e.target.hasAttribute('data-cmdk-close')) closeCmd();
    });
    document.addEventListener('keydown', function (e) {
      if ((e.metaKey || e.ctrlKey) && String(e.key).toLowerCase() === 'k') {
        e.preventDefault();
        if (cmd.hidden) openCmd(); else closeCmd();
        return;
      }
      if (cmd.hidden) return;
      if (e.key === 'Escape') { e.preventDefault(); closeCmd(); }
      else if (e.key === 'ArrowDown') { e.preventDefault(); move(1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); move(-1); }
      else if (e.key === 'Enter') { e.preventDefault(); go(active); }
    });
  }
  if (searchBtn) searchBtn.addEventListener('click', openCmd);

  /* ---------------- E6 通知中心 ---------------- */
  function paintCount(n) {
    if (!bellDot) return;
    n = +n || 0;
    bellDot.hidden = !n;
    bellDot.textContent = n > 99 ? '99+' : String(n);
  }

  function refCount() {
    if (typeof api !== 'function') return;
    api('/api/notifications/count', { noCache: true })
      .then(function (d) { paintCount(d && d.unread); })
      .catch(function () { /* 静默：顶栏数字不是关键路径 */ });
  }

  function fmtTime(ts) {
    var t = +ts || 0;
    if (!t) return '';
    var diff = Date.now() / 1000 - t;
    if (diff < 60) return '刚刚';
    if (diff < 3600) return Math.floor(diff / 60) + ' 分钟前';
    if (diff < 86400) return Math.floor(diff / 3600) + ' 小时前';
    var d = new Date(t * 1000);
    return (d.getMonth() + 1) + '/' + d.getDate() + ' ' + d.getHours() + ':' + ('0' + d.getMinutes()).slice(-2);
  }

  function loadNotify() {
    if (!body || typeof api !== 'function') return;
    body.innerHTML = '<p class="notify-empty">加载中…</p>';
    api('/api/notifications?limit=12', { noCache: true })
      .then(function (d) {
        var rows = (d && d.items) || [];
        paintCount(d && d.unread);
        if (notifyFoot) notifyFoot.hidden = !(Number(d && d.total) > 12);
        if (!rows.length) {
          body.innerHTML = '<p class="notify-empty">暂无通知</p>';
          return;
        }
        body.innerHTML = rows.map(function (n) {
          var unread = !Number(n.read_at || 0);
          return '<a class="notify-item' + (unread ? ' unread' : '') + '"'
            + ' href="' + esc(n.link || '#') + '" data-id="' + (n.id || '') + '">'
            + '<span class="notify-dot" aria-hidden="true"></span>'
            + '<span class="notify-main"><b>' + esc(n.title || '') + '</b>'
            + (n.body ? '<small>' + esc(n.body) + '</small>' : '')
            + '<em>' + fmtTime(n.ts) + '</em></span></a>';
        }).join('');
      })
      .catch(function () {
        body.innerHTML = '<p class="notify-empty">通知加载失败</p>';
      });
  }

  function togglePanel(show) {
    if (!panel) return;
    var open = typeof show === 'boolean' ? show : panel.hidden;
    panel.hidden = !open;
    if (bell) bell.setAttribute('aria-expanded', String(open));
    if (open) loadNotify();
  }

  if (bell) {
    bell.addEventListener('click', function (e) {
      e.stopPropagation();
      togglePanel();
    });
  }
  document.addEventListener('click', function (e) {
    if (panel && !panel.hidden && !e.target.closest('#nav-notify')) togglePanel(false);
  });
  if (readAll) {
    readAll.addEventListener('click', function () {
      api('/api/notifications/read', { method: 'POST', body: {} })
        .then(function (d) { paintCount(d && d.unread); loadNotify(); })
        .catch(function () { if (typeof toast === 'function') toast('标记已读失败', true); });
    });
  }
  if (body) {
    body.addEventListener('click', function (e) {
      var a = e.target.closest('.notify-item');
      if (!a) return;
      api('/api/notifications/read', { method: 'POST', body: { ids: [+a.dataset.id] } })
        .then(function (d) { paintCount(d && d.unread); })
        .catch(function () { /* 点开就跳走，标记失败不影响阅读 */ });
    });
  }

  refCount();
  setInterval(function () {
    if (!document.hidden) refCount();
  }, 60000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) refCount();
  });
})();
