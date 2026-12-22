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

  /* 最近访问：实验 / 项目 / 设置共用同一份 localStorage（F2） */
  var VISIT_KEY = 'rekit-recent-visits';
  function recordVisit(entry) {
    if (!entry || !entry.href) return;
    try {
      var rows = JSON.parse(localStorage.getItem(VISIT_KEY) || '[]') || [];
      rows = rows.filter(function (x) { return x && x.href !== entry.href; });
      rows.unshift({ id: entry.id, title: entry.title || '', href: entry.href });
      localStorage.setItem(VISIT_KEY, JSON.stringify(rows.slice(0, 5)));
    } catch (e) { /* 隐私模式不记录 */ }
  }
  window.rekitRecordVisit = recordVisit;

  /* ---------------- E4 全局搜索 ---------------- */
  var GROUPS = {
    action: '动作', experiment: '实验', project: '项目', conclusion: '结论', run: '运行',
    host: '服务器', dataset: '数据集', idea: '想法', ref: '文献', recent: '最近访问'
  };
  var GROUP_KEYS = {
    experiment: 'experiments', project: 'projects', conclusion: 'conclusions', run: 'runs',
    host: 'hosts', dataset: 'datasets', idea: 'ideas', ref: 'refs'
  };
  /* 静态动作：不依赖后端；admin 入口按账号菜单是否渲染判断权限 */
  function isAdmin() {
    return !!document.querySelector('#account-menu a[href="/admin"]');
  }
  function unreadText() {
    if (bellDot && !bellDot.hidden && bellDot.textContent) return bellDot.textContent + ' 条未读';
    return '通知中心 · 全部已读';
  }
  function actionRows(q) {
    var rows = [
      { title: '新建实验', sub: '打开工作台创建面板', icon: '＋', href: '/?new=1',
        keys: '新建 创建 实验 create new experiment' },
      { title: '设置', sub: 'API Key、模型、提醒与数据', icon: '⚙', href: '/settings',
        keys: '设置 配置 模型 api key settings' },
      { title: '服务器', sub: '主机、GPU 与终端', icon: '🖥', href: '/hosts',
        keys: '服务器 主机 ssh gpu 终端 host server' },
      { title: '项目列表', sub: '项目、成员与数据集', icon: '📁', href: '/projects',
        keys: '项目 成员 数据集 project' },
      { title: '回收站', sub: '恢复误删的实验与项目', icon: '🗑', href: '/trash',
        keys: '回收站 删除 恢复 trash' },
      { title: '通知', sub: unreadText(), icon: '🔔', href: '/notifications',
        keys: '通知 消息 notification' },
      { title: '账号安全', sub: '密码、两步验证与令牌', icon: '🔐', href: '/security',
        keys: '账号 安全 密码 令牌 security 2fa' },
      { title: '使用指南', sub: '快速上手与常见问题', icon: '📖',
        href: '/docs/使用指南.html', keys: '指南 帮助 文档 教程 guide docs' },
      { title: '数据集', sub: '在各项目的数据集页管理与查看', icon: '🗄', href: '/projects',
        keys: '数据集 数据 dataset', fallback: true },
      { title: '文献', sub: '在各项目的文献页管理与查看', icon: '📚', href: '/projects',
        keys: '文献 论文 refs', fallback: true },
      { title: '想法池', sub: '在各项目的想法页管理与查看', icon: '💡', href: '/projects',
        keys: '想法 点子 ideas', fallback: true }
    ];
    if (isAdmin()) {
      rows.push({ title: '运营', sub: '看板、账号与审计', icon: '📊', href: '/admin',
        keys: '运营 看板 管理 审计 admin' });
    }
    var kw = String(q || '').trim().toLowerCase();
    if (!kw) {
      return rows.filter(function (r) { return !r.fallback; }).map(function (r) {
        return { type: 'action', icon: r.icon, title: r.title, sub: r.sub, href: r.href };
      });
    }
    return rows.filter(function (r) {
      return (r.title + ' ' + r.sub + ' ' + r.keys).toLowerCase().indexOf(kw) >= 0;
    }).map(function (r) {
      return { type: 'action', icon: r.icon, title: r.title, sub: r.sub, href: r.href };
    });
  }

  var items = [];
  var active = -1;
  var timer = null;
  var seq = 0;
  var lastTrigger = null;

  function cmdBox() {
    return (cmd && (cmd.querySelector('.cmdk-box') || cmd)) || cmd;
  }

  function openCmd(trigger) {
    if (!cmd) return;
    lastTrigger = trigger || document.activeElement;
    if (!lastTrigger || lastTrigger === document.body) lastTrigger = searchBtn;
    cmd.hidden = false;
    document.body.classList.add('cmdk-open');
    if (searchBtn) searchBtn.setAttribute('aria-expanded', 'true');
    if (input) { input.value = ''; input.focus(); }
    search('');                       // 空串给动作 + 最近访问 + 最近实验，直接回车就能进
  }

  function closeCmd(restoreFocus) {
    if (!cmd || cmd.hidden) return;
    cmd.hidden = true;
    document.body.classList.remove('cmdk-open');
    active = -1;
    if (searchBtn) searchBtn.setAttribute('aria-expanded', 'false');
    var t = lastTrigger;
    lastTrigger = null;
    if (restoreFocus !== false && t && document.contains(t) && typeof t.focus === 'function') t.focus();
  }

  function render(rows, note, totals, q) {
    if (!list) return;
    items = rows || [];
    active = items.length ? 0 : -1;
    if (!items.length) {
      var extra = q
        ? '<a class="cmdk-item cmdk-fallback" href="/search?q=' + encodeURIComponent(q) + '">'
          + '<span class="cmdk-ico" aria-hidden="true">⌕</span>'
          + '<span class="cmdk-main"><b>在搜索页查看全部结果</b><small>实验、项目、服务器、数据集、文献与想法</small></span></a>'
        : '';
      list.innerHTML = '<p class="cmdk-empty">' + esc(note || '没有匹配结果') + '</p>' + extra;
      if (hint) hint.textContent = '';
      if (cmdkAll) cmdkAll.hidden = true;
      return;
    }
    var shown = {};
    var html = '';
    var lastType = '';
    function moreFor(type) {
      var key = GROUP_KEYS[type];
      if (!key || !totals || !(totals[key] > (shown[type] || 0))) return '';
      return '<a class="cmdk-more" href="/search?type=' + type + '&q=' + encodeURIComponent(q || '')
        + '">' + (GROUPS[type] || type) + '还有 ' + totals[key] + ' 条 · 查看全部 →</a>';
    }
    items.forEach(function (it, i) {
      var type = it.type || 'experiment';
      if (type !== lastType) {
        if (lastType) html += moreFor(lastType);
        lastType = type;
        shown[type] = shown[type] || 0;
        var key = GROUP_KEYS[type];
        var total = totals && key && totals[key] ? ' · ' + totals[key] : '';
        html += '<div class="cmdk-group">' + (GROUPS[type] || type) + total + '</div>';
      }
      shown[type] = (shown[type] || 0) + 1;
      html += '<a class="cmdk-item' + (i === active ? ' on' : '') + '" role="option"'
        + ' data-i="' + i + '" href="' + esc(it.href) + '">'
        + '<span class="cmdk-ico" aria-hidden="true">' + esc(it.icon || '·') + '</span>'
        + '<span class="cmdk-main"><b>' + esc(it.title || '') + '</b>'
        + (it.sub ? '<small>' + esc(it.sub) + '</small>' : '') + '</span>'
        + '<span class="cmdk-type">' + esc(GROUPS[type] || '') + '</span></a>';
    });
    if (lastType) html += moreFor(lastType);
    list.innerHTML = html;
    if (hint) hint.textContent = items.length + ' 条结果';
    if (cmdkAll) {
      cmdkAll.hidden = !q;
      cmdkAll.href = '/search?q=' + encodeURIComponent(q || '');
    }
  }

  function recentVisits() {
    try {
      var rows = JSON.parse(localStorage.getItem(VISIT_KEY) || '[]') || [];
      return rows.slice(0, 5).map(function (v) {
        return { type: 'recent', icon: '🕘', id: v.id, title: v.title || ('实验 #' + v.id),
                 sub: '最近访问', href: v.href || ('/exp/' + v.id), _visit: true };
      });
    } catch (e) { return []; }
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function optionNodes() {
    return list ? list.querySelectorAll('.cmdk-item') : [];
  }

  function move(step) {
    if (!items.length) return;
    active = (active + step + items.length) % items.length;
    var nodes = optionNodes();
    for (var i = 0; i < nodes.length; i++) nodes[i].classList.toggle('on', i === active);
    if (nodes[active]) nodes[active].scrollIntoView({ block: 'nearest' });
  }

  function go(i) {
    var it = items[i];
    if (!it) return;
    closeCmd(false);
    location.href = it.href;
  }

  function search(q) {
    var mine = ++seq;
    var local = actionRows(q);
    // 先画静态动作，网络结果回来后再合并，输入时不等待
    render(local, q ? ('没有找到「' + q + '」相关内容') : '', null, q);
    if (typeof api !== 'function') return;
    api('/api/search?limit=6&with_total=1&q=' + encodeURIComponent(q), { noCache: true })
      .then(function (data) {
        if (mine !== seq) return;       // 有更新的输入了，丢弃旧结果
        var rows = (data && data.items) || [];
        if (!q) rows = recentVisits().concat(rows);
        render(local.concat(rows),
               q ? ('没有找到「' + q + '」相关内容') : '还没有实验，先去工作台新建一个',
               data && data.totals, q);
      })
      .catch(function () {
        if (mine === seq) render(local, q ? '搜索失败，请稍后再试' : '', null, q);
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
      var idx = a.dataset.i;
      if (idx == null) { closeCmd(false); location.href = a.getAttribute('href'); return; }
      go(+idx);
    });
    list.addEventListener('mousemove', function (e) {
      var a = e.target.closest('.cmdk-item');
      if (!a || a.dataset.i == null) return;
      var i = +a.dataset.i;
      if (i !== active) {
        active = i;
        var nodes = optionNodes();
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
      else if (e.key === 'Tab') {
        // I4：焦点留在浮层内循环；复用全站抽屉的焦点陷阱
        if (typeof trapDrawerFocus === 'function') trapDrawerFocus(cmdBox(), e);
        else {
          var f = Array.prototype.slice.call(cmdBox().querySelectorAll(
            'button:not([disabled]), input:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'
          )).filter(function (x) { return x.offsetParent !== null; });
          if (f.length) {
            if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
            else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
          }
        }
      }
    });
    // 兜底：若焦点意外跑到背景，拉回搜索框（不阻断鼠标点击遮罩关闭）
    document.addEventListener('focusin', function (e) {
      if (!cmd.hidden && !cmd.contains(e.target)) {
        if (input) input.focus();
      }
    });
  }
  if (searchBtn) {
    searchBtn.setAttribute('aria-expanded', 'false');
    searchBtn.addEventListener('click', function () { openCmd(searchBtn); });
  }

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
        if (panel) {
          var count = Number(d && d.total) || rows.length;
          var unreadN = Number(d && d.unread) || 0;
          panel.setAttribute('aria-label', '通知' + (count
            ? '（共 ' + count + ' 条' + (unreadN ? '，' + unreadN + ' 条未读' : '') + '）' : ''));
        }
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

  function notifyItems() {
    if (!panel) return [];
    var nodes = panel.querySelectorAll('.notify-item');
    if (nodes.length) return Array.prototype.slice.call(nodes);
    return Array.prototype.slice.call(panel.querySelectorAll(
      'button:not([disabled]), a[href]'
    )).filter(function (x) { return x.offsetParent !== null; });
  }

  function focusNotify(index) {
    var nodes = notifyItems();
    if (!nodes.length) {
      var fallback = panel && panel.querySelector('#notify-read-all');
      if (fallback) fallback.focus();
      return;
    }
    var n = ((index % nodes.length) + nodes.length) % nodes.length;
    nodes[n].focus();
  }

  function togglePanel(show, restore) {
    if (!panel) return;
    var open = typeof show === 'boolean' ? show : panel.hidden;
    panel.hidden = !open;
    if (bell) bell.setAttribute('aria-expanded', String(open));
    if (open) loadNotify();
    else if (restore && bell) bell.focus();
  }

  if (bell) {
    bell.setAttribute('aria-controls', 'notify-panel');
    bell.addEventListener('click', function (e) {
      e.stopPropagation();
      togglePanel();
    });
    bell.addEventListener('keydown', function (e) {
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
      e.preventDefault();
      if (panel && panel.hidden) togglePanel(true);
      // 结果异步加载；已加载则直接进第一条通知，否则先落到「全部已读」
      var nodes = notifyItems();
      if (nodes.length && nodes[0].classList.contains('notify-item')) {
        focusNotify(e.key === 'ArrowDown' ? 0 : -1);
      } else {
        var first = panel && panel.querySelector('#notify-read-all');
        if (first) first.focus();
      }
    });
  }
  if (panel) {
    panel.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        e.preventDefault();
        togglePanel(false, true);
        return;
      }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        var nodes = notifyItems();
        if (!nodes.length) return;
        e.preventDefault();
        var idx = nodes.indexOf(document.activeElement);
        focusNotify(idx < 0 ? 0 : idx + (e.key === 'ArrowDown' ? 1 : -1));
      } else if (e.key === 'Home' || e.key === 'End') {
        e.preventDefault();
        focusNotify(e.key === 'Home' ? 0 : -1);
      }
    });
  }
  document.addEventListener('keydown', function (e) {
    // Esc 在任何焦点位置都能收起通知面板，并把焦点还给铃铛
    if (panel && !panel.hidden && e.key === 'Escape') {
      e.preventDefault();
      togglePanel(false, true);
    }
  });
  document.addEventListener('click', function (e) {
    if (panel && !panel.hidden && !e.target.closest('#nav-notify')) togglePanel(false);
  });
  document.addEventListener('focusin', function (e) {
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
