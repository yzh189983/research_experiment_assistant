/* H1–H3 好友与私信：会话列表 + QQ 式聊天面板 + 实验卡片分享。
   页面状态尽量放在 state 里，DOM 只做展示；轮询 5 秒（页面隐藏时暂停）。 */
(function () {
  'use strict';
  var bootEl = document.getElementById('fz-boot');
  var boot = bootEl ? JSON.parse(bootEl.textContent || '{}') : {};
  var $ = function (id) { return document.getElementById(id); };

  var state = {
    tab: 'chat',
    peer: 0,
    peerName: '',
    peerAlias: '',
    peerSub: '',
    conv: boot.conversations || [],
    friends: boot.friends || [],
    pending: boot.pending || [],
    suggested: boot.suggested || [],
    exps: boot.experiments || [],
    projects: boot.projects || [],
    mode: 'dm',            // dm | project
    project: 0,
    projLastId: 0,
    groupRole: '',
    lastId: 0,
    minimized: false,
    soloChat: false,
    skillFilter: '',
    staleBasis: {}
  };
  var PROJECT_ROLE_TEXT = { owner: 'owner', editor: 'editor', viewer: 'viewer' };
  var PROJECT_CAN_WRITE = function (role) { return role === 'owner' || role === 'editor'; };

  var MIN_KEY = 'rekit.fz.minPeer';

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function initial(name) {
    return String(name || '?').trim().slice(0, 1).toUpperCase();
  }

  function fmtTime(ts) {
    if (!ts) return '';
    var d = new Date(ts * 1000);
    var now = new Date();
    var sameDay = d.toDateString() === now.toDateString();
    var hm = ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
    if (sameDay) return hm;
    var y = new Date(now.getTime() - 86400000);
    if (d.toDateString() === y.toDateString()) return '昨天 ' + hm;
    return (d.getMonth() + 1) + '/' + d.getDate() + ' ' + hm;
  }

  function displayName(peer) {
    if (!peer) return '';
    return peer.alias || peer.username || '';
  }

  function findFriend(uid) {
    for (var i = 0; i < state.friends.length; i++) {
      if (Number(state.friends[i].id) === Number(uid)) return state.friends[i];
    }
    return null;
  }

  function findConv(uid) {
    for (var i = 0; i < state.conv.length; i++) {
      if (Number(state.conv[i].peer.id) === Number(uid)) return state.conv[i];
    }
    return null;
  }

  function findProject(pid) {
    for (var i = 0; i < state.projects.length; i++) {
      if (Number(state.projects[i].id) === Number(pid)) return state.projects[i];
    }
    return null;
  }

  /* ---------------- 左侧列表 ---------------- */

  function renderList() {
    var box = $('fz-list');
    if (!box) return;
    var filter = ($('fz-find').value || '').trim().toLowerCase();
    if (state.tab === 'chat') box.innerHTML = renderConvs(filter);
    else if (state.tab === 'friends') box.innerHTML = renderFriends(filter);
    else if (state.tab === 'projects') box.innerHTML = renderProjects(filter);
    else box.innerHTML = renderNew(filter);
    var dot = $('fz-dot');
    if (dot) dot.hidden = state.pending.length === 0;
  }

  function renderProjects(filter) {
    var items = state.projects.filter(function (p) {
      if (!filter) return true;
      return String(p.name || '').toLowerCase().indexOf(filter) >= 0;
    });
    if (!items.length) {
      return '<div class="fz-blank">还没有项目群<br><span class="tiny faint">加入项目后，每个项目的讨论都会出现在这里</span></div>';
    }
    var html = '<div class="fz-group">项目群（' + state.projects.length + '）</div>';
    html += items.map(function (p) {
      var active = state.mode === 'project' && Number(state.project) === Number(p.id);
      var preview = '';
      if (p.preview) {
        var who = p.last_kind === 'kaka' ? '卡卡：' : (p.last_username ? p.last_username + '：' : '');
        preview = esc(who + p.preview);
      } else {
        preview = '<span class="faint">还没有讨论</span>';
      }
      return '' +
        '<button type="button" class="fz-item ' + (active ? 'on' : '') + '" data-project="' + Number(p.id) + '">' +
          '<span class="fz-avatar proj">项</span>' +
          '<span class="fz-item-main">' +
            '<span class="fz-item-top"><b>' + esc(p.name) + '</b>' +
            '<span class="fz-item-time">' + (p.last_at ? fmtTime(p.last_at) : '') + '</span></span>' +
            '<span class="fz-item-sub">' + preview + '</span>' +
          '</span>' +
          '<span class="fz-item-role">' + esc(PROJECT_ROLE_TEXT[p.role] || p.role || '') + '</span>' +
        '</button>';
    }).join('');
    return html;
  }

  function renderConvs(filter) {
    var items = state.conv.slice();
    if (filter) {
      items = items.filter(function (c) {
        var n = (c.peer.alias || c.peer.username || '').toLowerCase();
        return n.indexOf(filter) >= 0;
      });
    }
    if (!items.length) {
      return '<div class="fz-blank">还没有会话<br><span class="tiny faint">点「好友」找一个开始聊</span></div>';
    }
    return items.map(function (c) {
      var name = displayName(c.peer);
      var last = c.last;
      var preview = last ? esc(last.preview) : '<span class="faint">还没有聊过</span>';
      if (last && last.mine && !last.recalled) preview = '我: ' + preview;
      return '' +
        '<button type="button" class="fz-item ' + (Number(c.peer.id) === state.peer ? 'on' : '') +
        '" data-peer="' + Number(c.peer.id) + '">' +
          '<span class="fz-avatar">' + esc(initial(name)) + '</span>' +
          '<span class="fz-item-main">' +
            '<span class="fz-item-top"><b>' + esc(name) + '</b>' +
            '<span class="fz-item-time">' + (last ? fmtTime(last.created_at) : '') + '</span></span>' +
            '<span class="fz-item-sub">' + preview + '</span>' +
          '</span>' +
          (c.unread ? '<span class="fz-badge">' + (c.unread > 99 ? '99+' : c.unread) + '</span>' : '') +
        '</button>';
    }).join('');
  }

  function renderFriends(filter) {
    var skill = state.skillFilter || '';
    var list = state.friends.filter(function (f) {
      if (skill && (f.skills || []).indexOf(skill) < 0) return false;
      if (!filter) return true;
      return ((f.alias || '') + ' ' + (f.username || '')).toLowerCase().indexOf(filter) >= 0;
    });
    var html = '<div class="fz-group">好友（' + state.friends.length + '）</div>';

    // R4：把好友的技能标签汇成一行可点的筛选条
    var pool = [];
    state.friends.forEach(function (f) {
      (f.skills || []).forEach(function (s) { if (pool.indexOf(s) < 0) pool.push(s); });
    });
    if (pool.length) {
      html += '<div class="fz-skill-filter">' + pool.slice(0, 12).map(function (s) {
        return '<button type="button" class="fz-skill' + (s === skill ? ' on' : '') +
          '" data-skill="' + esc(s) + '">' + esc(s) + '</button>';
      }).join('') + '</div>';
    }
    if (!list.length) html += '<div class="fz-blank">还没有好友<br><span class="tiny faint">在上面搜索用户名，或看看下面的「可能认识」</span></div>';
    html += list.map(function (f) {
      var name = f.alias || f.username;
      var skills = (f.skills || []).slice(0, 3).map(function (s) {
        return '<span class="fz-skill">' + esc(s) + '</span>';
      }).join('');
      return '<div class="fz-item" data-peer="' + Number(f.id) + '" role="button" tabindex="0">' +
        '<span class="fz-avatar">' + esc(initial(name)) + '</span>' +
        '<span class="fz-item-main"><span class="fz-item-top"><b>' + esc(name) + '</b></span>' +
        '<span class="fz-item-sub">' + esc(f.research_fields || f.username) + '</span>' +
        (skills ? '<span class="fz-skill-row">' + skills + '</span>' : '') + '</span>' +
        '<button type="button" class="fz-mini-btn" data-help="' + Number(f.id) + '">找 TA 帮忙</button>' +
        '</div>';
    }).join('');
    if (state.suggested.length) {
      html += '<div class="fz-group">可能认识</div>' + state.suggested.map(function (s) {
        return '<div class="fz-item static"><span class="fz-avatar">' + esc(initial(s.username)) + '</span>' +
          '<span class="fz-item-main"><span class="fz-item-top"><b>' + esc(s.username) + '</b></span>' +
          '<span class="fz-item-sub">共同好友 ' + Number(s.mutual || 0) + ' 人</span></span>' +
          '<button type="button" class="fz-mini-btn" data-add="' + esc(s.username) + '">加好友</button></div>';
      }).join('');
    }
    return html;
  }

  function renderNew(filter) {
    var html = '<div class="fz-group">新的朋友' + (state.pending.length ? '（' + state.pending.length + '）' : '') + '</div>';
    if (!state.pending.length) html += '<div class="fz-blank">没有待处理的申请</div>';
    html += state.pending.map(function (p) {
      return '<div class="fz-item static"><span class="fz-avatar">' + esc(initial(p.username)) + '</span>' +
        '<span class="fz-item-main"><span class="fz-item-top"><b>' + esc(p.username) + '</b></span>' +
        '<span class="fz-item-sub">请求加你为好友</span></span>' +
        '<span class="fz-actions">' +
        '<button type="button" class="fz-mini-btn ok" data-ans="accept" data-fid="' + p.fid + '">接受</button>' +
        '<button type="button" class="fz-mini-btn" data-ans="decline" data-fid="' + p.fid + '">拒绝</button>' +
        '</span></div>';
    }).join('');
    html += '<div class="fz-group">找人</div><div class="fz-blank tiny faint">在上面的搜索框输入完整或前缀用户名</div>';
    return html;
  }

  /* ---------------- 会话 ---------------- */

  async function openPeer(uid) {
    uid = Number(uid);
    if (!uid) return;
    state.mode = 'dm';
    state.project = 0;
    var f = findFriend(uid);
    state.peer = uid;
    state.peerName = f ? f.username : ((findConv(uid) || {}).peer || {}).username || '';
    state.peerAlias = f ? (f.alias || '') : '';
    state.lastId = 0;
    $('fz-empty').hidden = true;
    $('fz-chat').hidden = false;
    $('fz-peer-name').textContent = state.peerAlias || state.peerName;
    $('fz-peer-avatar').textContent = initial(state.peerAlias || state.peerName);
    var c = findConv(uid);
    $('fz-peer-sub').textContent = c && c.last ? '最近联系 ' + fmtTime(c.last.created_at) : '还没有聊过';
    $('fz-menu').hidden = true;
    var tools = $('fz-tools');
    if (tools) tools.hidden = false;
    var more = $('fz-more');
    if (more) more.hidden = false;
    $('fz-input').disabled = false;
    $('fz-send').disabled = false;
    $('fz-input').placeholder = '说点什么…';
    var ro = $('fz-group-readonly');
    if (ro) ro.remove();
    await loadMessages(uid);
    await markRead(uid);
    renderList();
    $('fz-input').focus();
    hist(uid);
  }

  function hist(uid) {
    try {
      if (uid) localStorage.setItem(MIN_KEY, String(uid));
      else localStorage.removeItem(MIN_KEY);
    } catch (e) {}
  }

  async function loadMessages(uid, keep) {
    var data;
    try {
      data = await api('/api/dm/messages?with=' + uid + '&limit=40', { fresh: true });
    } catch (e) {
      toast(e.message || '会话加载失败', true);
      return;
    }
    if (!data || !data.items) return;
    var stream = $('fz-stream');
    if (!keep) stream.innerHTML = '';
    data.items.forEach(function (m) {
      if (Number(m.id) <= state.lastId) return;
      state.lastId = Number(m.id);
      stream.appendChild(renderMsg(m));
    });
    if (!data.items.length && !keep) {
      stream.innerHTML = '<div class="fz-blank">打个招呼，把最近的实验发过去看看</div>';
    }
    scrollBottom();
  }

  function scrollBottom() {
    var s = $('fz-stream');
    if (s) s.scrollTop = s.scrollHeight;
  }

  /* ---------------- 项目群：在好友页直接看 / 发项目讨论 ---------------- */

  function setGroupReadonly(role) {
    var ro = $('fz-group-readonly');
    var canWrite = PROJECT_CAN_WRITE(role);
    $('fz-input').disabled = !canWrite;
    $('fz-send').disabled = !canWrite;
    $('fz-input').placeholder = canWrite
      ? '在项目群里说点什么…（@卡卡 可提问）'
      : '你是 viewer，可以阅读项目讨论，但不能发言。';
    if (!canWrite && !ro) {
      ro = document.createElement('div');
      ro.id = 'fz-group-readonly';
      ro.className = 'fz-proj-readonly';
      ro.textContent = '只读：viewer 可以看群聊，不能发言。';
      var composer = document.querySelector('.fz-composer');
      if (composer) composer.insertBefore(ro, composer.firstChild);
    } else if (canWrite && ro) {
      ro.remove();
    }
  }

  async function openProject(pid) {
    pid = Number(pid);
    if (!pid) return;
    var p = findProject(pid);
    state.mode = 'project';
    state.project = pid;
    state.peer = 0;
    state.projLastId = 0;
    state.groupRole = (p && p.role) || '';
    $('fz-empty').hidden = true;
    $('fz-chat').hidden = false;
    $('fz-peer-name').textContent = (p && p.name) || ('项目 #' + pid);
    $('fz-peer-avatar').textContent = '项';
    $('fz-peer-sub').textContent = '项目群 · ' + ((p && p.member_count) || 0) + ' 位成员 · ' +
      (PROJECT_ROLE_TEXT[state.groupRole] || state.groupRole || '');
    $('fz-menu').hidden = true;
    var more = $('fz-more');
    if (more) more.hidden = true;
    var tools = $('fz-tools');
    if (tools) tools.hidden = true;
    setGroupReadonly(state.groupRole);
    await loadProjectMessages();
    renderList();
  }

  async function loadProjectMessages(keep) {
    if (state.mode !== 'project' || !state.project) return;
    var data;
    try {
      data = await api('/api/projects/' + state.project + '/messages?limit=100', { fresh: true });
    } catch (e) {
      $('fz-stream').innerHTML = '<div class="fz-blank">' + esc(e.message || '群聊加载失败') + '</div>';
      return;
    }
    var items = (data && data.items) || [];
    var stream = $('fz-stream');
    if (!keep) { stream.innerHTML = ''; state.projLastId = 0; }
    items.forEach(function (m) {
      if (Number(m.id) <= state.projLastId) return;
      state.projLastId = Number(m.id);
      stream.appendChild(renderGroupMsg(m));
    });
    if (!items.length && !keep) {
      stream.innerHTML = '<div class="fz-blank">这个项目群还没有讨论<br><span class="tiny faint">成员在项目页「讨论」里发言、卡卡播报进展，都会出现在这里</span></div>';
    }
    scrollBottom();
  }

  function renderGroupMsg(m) {
    var mine = Number(m.user_id) === Number((boot.me || {}).id) && m.kind !== 'kaka';
    var wrap = document.createElement('div');
    wrap.className = 'fz-msg ' + (m.kind === 'kaka' ? 'kaka' : (mine ? 'mine' : 'theirs'));
    var av = document.createElement('span');
    av.className = 'fz-avatar sm';
    av.textContent = m.kind === 'kaka' ? '卡' : initial(m.username || '?');
    var body = document.createElement('div');
    body.className = 'fz-group-body';
    var meta = document.createElement('div');
    meta.className = 'fz-group-meta';
    meta.textContent = (m.kind === 'kaka' ? '卡卡 · 播报' : (m.username || '成员')) +
      ' · ' + fmtTime(m.created_at);
    var bubble = document.createElement('div');
    bubble.className = 'fz-bubble fz-group-text';
    bubble.textContent = m.content || '';
    body.appendChild(meta);
    body.appendChild(bubble);
    wrap.appendChild(av);
    wrap.appendChild(body);
    return wrap;
  }

  async function sendProject(content) {
    if (state.mode !== 'project' || !state.project) return;
    if (!PROJECT_CAN_WRITE(state.groupRole)) { toast('viewer 不能发言', true); return; }
    var btn = $('fz-send');
    btn.disabled = true;
    try {
      if (String(content).indexOf('@卡卡') === 0) {
        await api('/api/projects/' + state.project + '/kaka/ask', {
          method: 'POST', body: { question: String(content).slice(3).trim() }
        });
        toast('卡卡已回复，可在群聊中查看');
      } else {
        await api('/api/projects/' + state.project + '/messages', {
          method: 'POST', body: { content: content }
        });
      }
      await loadProjectMessages();
    } catch (e) {
      toast(e.message || '发送失败', true);
    } finally {
      if (PROJECT_CAN_WRITE(state.groupRole)) btn.disabled = false;
    }
  }

  async function refreshProjectGroups() {
    try {
      var data = await api('/api/friends/projects', { fresh: true });
      state.projects = (data && data.items) || [];
      var p = findProject(state.project);
      if (p) state.groupRole = p.role || state.groupRole;
      if (state.tab === 'projects') renderList();
    } catch (e) {}
  }

  function renderMsg(m) {
    var wrap = document.createElement('div');
    wrap.className = 'fz-msg ' + (m.mine ? 'mine' : 'theirs');
    wrap.dataset.mid = m.id;
    if (m.recalled) {
      wrap.className = 'fz-sys';
      wrap.textContent = (m.mine ? '你' : '对方') + '撤回了一条消息';
      return wrap;
    }
    var av = document.createElement('span');
    av.className = 'fz-avatar sm';
    av.textContent = initial(m.mine ? (boot.me.username) : (state.peerAlias || m.sender_name));
    var body = document.createElement('div');
    body.className = 'fz-bubble';
    if (m.kind === 'text') {
      body.textContent = m.content;
    } else if (m.kind === 'image') {
      body.classList.add('has-img');
      var img = document.createElement('img');
      img.className = 'fz-img';
      img.loading = 'lazy';
      img.alt = (m.payload || {}).name || '图片';
      img.src = '/api/dm/attachment/' + m.id + '?inline=1';
      img.addEventListener('click', function () { window.open(img.src, '_blank', 'noopener'); });
      body.appendChild(img);
    } else if (m.kind === 'file') {
      body.appendChild(renderFile(m));
    } else {
      body.appendChild(renderCard(m));
    }
    if (m.mine) {
      // row-reverse：DOM 顺序反着显示，头像在最右、气泡在其左
      wrap.appendChild(av);
      wrap.appendChild(body);
      if (Date.now() / 1000 - Number(m.created_at || 0) < 120) {
        var undo = document.createElement('button');
        undo.type = 'button';
        undo.className = 'fz-undo';
        undo.textContent = '撤回';
        undo.dataset.recall = m.id;
        wrap.appendChild(undo);
      }
    } else {
      wrap.appendChild(av);
      wrap.appendChild(body);
    }
    if (m.mine && m.broadcast_id && !m.recalled) {
      var rc = document.createElement('span');
      rc.className = 'fz-msg-time';
      rc.style.color = 'var(--accent)';
      rc.textContent = '已读 …';
      wrap.appendChild(rc);
      loadReceipt(m.broadcast_id, rc);
    }
    var t = document.createElement('span');
    t.className = 'fz-msg-time';
    t.textContent = fmtTime(m.created_at);
    wrap.appendChild(t);
    return wrap;
  }

  function fmtSize(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
    return (n / 1024 / 1024).toFixed(1) + ' MB';
  }

  function renderFile(m) {
    var p = m.payload || {};
    var a = document.createElement('a');
    a.className = 'fz-file';
    a.href = '/api/dm/attachment/' + m.id;
    a.setAttribute('download', p.name || 'file');
    a.title = '点击下载 ' + (p.name || '文件');
    a.innerHTML = '<span class="fz-file-ico">' + esc(String(p.ext || 'FILE').toUpperCase().slice(0, 4)) + '</span>' +
      '<span class="fz-file-body"><b class="fz-file-name">' + esc(p.name || '文件') + '</b>' +
      '<span class="fz-file-meta">' + fmtSize(p.size) + ' · 点击下载</span></span>';
    return a;
  }

  function renderCard(m) {
    var p = m.payload || {};
    var box = document.createElement('div');
    box.className = 'fz-card';
    if (m.kind === 'experiment_card') {
      var metrics = (p.metrics || []).map(function (x) {
        return '<span class="fz-metric"><i>' + esc(x.k) + '</i> ' + esc(x.v) + '</span>';
      }).join('');
      var titles = (p.conclusion_titles || []).map(function (c) {
        return '<li>' + esc(c.title) + '</li>';
      }).join('');
      box.innerHTML = '<div class="fz-card-head"><span class="fz-card-kind">实验</span><b>' +
        esc(p.name || '未命名实验') + '</b></div>' +
        '<div class="fz-card-meta">' + esc(p.project_name || '') +
        ' · <span class="fz-status">' + esc(p.status || '') + '</span></div>' +
        (metrics ? '<div class="fz-card-metrics">' + metrics + '</div>' : '') +
        (titles ? '<ul class="fz-card-list">' + titles + '</ul>' : '') +
        '<div class="fz-card-foot">数据截至 ' + fmtTime(p.snapshot_at) + ' · 非实时</div>';
      box.addEventListener('click', function () {
        if (p.exp_id) window.open('/exp/' + p.exp_id, '_blank');
      });
    } else if (m.kind === 'calendar_card') {
      var items = (p.items || []).map(function (it) {
        return '<li><span class="mono tiny">' + esc(it.date) + '</span> ' + esc(it.title) +
          ' <span class="fz-status">' + esc(it.status) + '</span></li>';
      }).join('');
      box.innerHTML = '<div class="fz-card-head"><span class="fz-card-kind">日历</span><b>' +
        esc(p.owner_name || '') + ' 最近 ' + (p.days || 7) + ' 天</b></div>' +
        (items ? '<ul class="fz-card-list">' + items + '</ul>' :
          '<div class="fz-card-meta">这段时间没有可分享的计划</div>') +
        '<div class="fz-card-foot">数据截至 ' + fmtTime(p.snapshot_at) + '</div>';
    } else if (m.kind === 'project_invite') {
      box.innerHTML = '<div class="fz-card-head"><span class="fz-card-kind">邀请</span><b>' +
        esc(p.project_name || '项目') + '</b></div>' +
        '<div class="fz-card-meta">角色：' + esc(p.role || 'viewer') + ' · 72 小时内有效</div>' +
        '<div class="fz-card-foot"><a class="btn primary btn-sm" href="/invite/' +
        esc(p.token) + '">去看看</a></div>';
    } else if (m.kind === 'review_invite') {
      var SCOPE_NAME = { criteria: '判据', stats: '统计', repro: '复现' };
      box.innerHTML = '<div class="fz-card-head"><span class="fz-card-kind">复核</span><b>' +
        esc(p.exp_name || '实验') + '</b></div>' +
        '<div class="fz-card-meta">请你看一眼' + esc(SCOPE_NAME[p.scope] || '') + '是否站得住' +
        (p.ask ? ' · ' + esc(p.ask) : '') + '</div>' +
        '<div class="fz-card-foot"><a class="btn primary btn-sm" href="/review/' +
        Number(p.review_id || 0) + '">去看看</a><span class="tiny faint"> · 7 天有效</span></div>';
    } else if (m.kind === 'digest_card') {
      // R7：发送那刻的快照；之后改 run 状态不影响这张卡
      box.innerHTML = '<div class="fz-card-head"><span class="fz-card-kind">进展</span><b>' +
        esc((m.sender_name || '') + ' 的本周进展') + '</b></div>' +
        '<pre class="fz-card-digest">' + esc(p.text || '') + '</pre>' +
        '<div class="fz-card-foot">发送时的快照 · 非实时</div>';
    } else if (m.kind === 'conclusion_card') {
      // R6：只有真的收到这张卡的人才有「附议 / 有异议」入口
      var evi = (p.evidence || []).map(function (x) {
        return '<span class="fz-metric"><i>' + esc(x.metric) + '</i> ' + esc(x.value) + '</span>';
      }).join('');
      var stale = state.staleBasis && state.staleBasis[Number(p.conclusion_id)];
      box.innerHTML = '<div class="fz-card-head"><span class="fz-card-kind">结论</span><b>' +
        esc(p.title || '结论卡') + '</b>' +
        (stale ? ' <span class="fz-status warn">依据已过期</span>' : '') + '</div>' +
        (p.conditions ? '<div class="fz-card-meta">适用条件：' + esc(p.conditions) + '</div>' : '') +
        (p.counterexamples ? '<div class="fz-card-meta">反例：' + esc(p.counterexamples) + '</div>' : '') +
        (evi ? '<div class="fz-card-metrics">' + evi + '</div>' : '') +
        '<div class="fz-card-foot" data-endorse-box="' + Number(p.conclusion_id) + '">' +
        '<span class="tiny faint">加载表态…</span></div>';
      box.setAttribute('data-concl', String(Number(p.conclusion_id)));
      loadEndorse(box, Number(p.conclusion_id));
    } else {
      box.textContent = '[卡片]';
    }
    return box;
  }

  /* ---------------- R6 结论附议 ---------------- */

  function loadEndorse(box, cid) {
    var foot = box.querySelector('[data-endorse-box]');
    if (!foot) return;
    api('/api/conclusions/' + cid + '/endorsements').then(function (d) {
      state.staleBasis = state.staleBasis || {};
      state.staleBasis[cid] = !!d.stale_basis;
      var mine = d.mine ? ({ endorse: '已附议', dispute: '已有异议' })[d.mine] : '';
      foot.innerHTML =
        '<span class="tiny">' + Number(d.endorse || 0) + ' 位同行附议 · ' +
        Number(d.dispute || 0) + ' 位有异议' + (mine ? ' · ' + mine : '') + '</span>' +
        (d.mine ? '' : '<span class="fz-actions" style="margin-left:8px">' +
          '<button type="button" class="fz-mini-btn ok" data-endorse="endorse" data-cid="' + cid + '">附议</button>' +
          '<button type="button" class="fz-mini-btn" data-endorse="dispute" data-cid="' + cid + '">有异议</button>' +
          '</span>');
    }).catch(function () { foot.textContent = ''; });
  }

  function endorseCard(btn) {
    var cid = Number(btn.dataset.cid);
    var verdict = btn.dataset.endorse;
    var note = window.prompt(verdict === 'endorse'
      ? '写一句附议理由（至少 5 个字）'
      : '写一句你的异议（至少 5 个字）', '');
    if (note === null) return;
    note = String(note).trim();
    if (note.length < 5) { toast('理由至少 5 个字', true); return; }
    api('/api/conclusions/' + cid + '/endorsements', {
      method: 'POST', body: { verdict: verdict, note: note }
    }).then(function () {
      toast(verdict === 'endorse' ? '已附议' : '已记录异议');
      var box = btn.closest('[data-concl]');
      if (box) loadEndorse(box, cid);
    }).catch(function (e) { toast(e.message || '提交失败', true); });
  }

  async function markRead(uid) {
    try {
      await api('/api/dm/read', { method: 'POST', body: { with: uid } });
    } catch (e) {}
    var c = findConv(uid);
    if (c) c.unread = 0;
    updateNavBadge();
  }

  async function send(kind, content, payload) {
    if (!state.peer) return;
    var btn = $('fz-send');
    btn.disabled = true;
    try {
      var res = await api('/api/dm/messages', {
        method: 'POST',
        body: { with: state.peer, kind: kind || 'text', content: content || '', payload: payload || {} }
      });
      if (res && res.message) {
        state.lastId = Math.max(state.lastId, Number(res.message.id));
        $('fz-stream').appendChild(renderMsg(res.message));
        scrollBottom();
        await refreshConvs();
      }
    } catch (e) {
      toast(e.message || '发送失败', true);
    } finally {
      btn.disabled = false;
    }
  }

  var MAX_UPLOAD = 10 * 1024 * 1024;

  function csrfHeader() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta && meta.content ? { 'X-CSRF-Token': meta.content } : {};
  }

  async function sendFile(file) {
    if (!file) return;
    if (!state.peer) { toast('先选一个好友', true); return; }
    if (!file.size) { toast('这个文件是空的', true); return; }
    if (file.size > MAX_UPLOAD) { toast('文件太大（上限 10 MB）', true); return; }

    // 先放一个「上传中」占位，失败时移除
    var ph = document.createElement('div');
    ph.className = 'fz-msg mine fz-uploading';
    ph.innerHTML = '<span class="fz-avatar sm">' + esc(initial(boot.me && boot.me.username)) + '</span>' +
      '<div class="fz-bubble"><span class="fz-upload-name">' + esc(file.name) + '</span>' +
      '<span class="fz-upload-bar"><i></i></span></div>';
    $('fz-stream').appendChild(ph);
    scrollBottom();

    var fd = new FormData();
    fd.append('with', String(state.peer));
    fd.append('file', file, file.name);
    try {
      var res = await fetch('/api/dm/messages', {
        method: 'POST',
        body: fd,
        credentials: 'same-origin',
        headers: csrfHeader()
      });
      var data = {};
      try { data = await res.json(); } catch (e2) {}
      if (!res.ok) {
        throw new Error(data.error || (res.status === 413 ? '文件太大，上传被拒绝' : '发送失败'));
      }
      ph.remove();
      if (data.message) {
        state.lastId = Math.max(state.lastId, Number(data.message.id));
        $('fz-stream').appendChild(renderMsg(data.message));
        scrollBottom();
        await refreshConvs();
      }
    } catch (e) {
      ph.remove();
      toast(e.message || '发送失败', true);
    }
  }

  async function refreshConvs() {
    try {
      var data = await api('/api/dm/conversations', { fresh: true });
      state.conv = (data && data.items) || [];
      renderList();
      updateNavBadge(data && data.unread);
      updateMiniBadge();
    } catch (e) {}
  }

  function updateNavBadge(n) {
    var el = document.getElementById('nav-dm-badge');
    if (!el) return;
    var total = 0;
    var have = (typeof n === 'number');
    if (have) total = n;
    else state.conv.forEach(function (c) { total += Number(c.unread || 0); });
    el.textContent = total > 99 ? '99+' : String(total);
    el.hidden = !total;
  }

  function updateMiniBadge() {
    if (!$('fz-mini') || $('fz-mini').hidden) return;
    var c = findConv(state.peer);
    var badge = $('fz-mini-badge');
    if (!badge) return;
    var n = c ? Number(c.unread || 0) : 0;
    badge.textContent = n > 99 ? '99+' : String(n);
    badge.hidden = !n;
  }

  /* ---------------- 最小化 / 专注 ---------------- */

  function minimize(uid) {
    state.minimized = true;
    $('fz').classList.add('fz-hidden');
    $('fz-mini').hidden = false;
    if (state.mode === 'project') {
      var p = findProject(state.project);
      $('fz-mini-name').textContent = (p && p.name) || '项目群';
      $('fz-mini-avatar').textContent = '项';
    } else {
      $('fz-mini-name').textContent = state.peerAlias || state.peerName || '聊天';
      $('fz-mini-avatar').textContent = initial(state.peerAlias || state.peerName);
    }
    updateMiniBadge();
    hist(uid || state.peer);
  }

  function restore() {
    state.minimized = false;
    $('fz').classList.remove('fz-hidden');
    $('fz-mini').hidden = true;
  }

  /* ---------------- 弹窗 ---------------- */

  function openModal(title, bodyHtml) {
    $('fz-modal-title').textContent = title;
    $('fz-modal-body').innerHTML = bodyHtml;
    $('fz-modal').hidden = false;
  }

  function closeModal() { $('fz-modal').hidden = true; }

  function pickExperiment() {
    var html = state.exps.length ? state.exps.map(function (e) {
      return '<button type="button" class="fz-pick" data-exp="' + Number(e.id) + '">' +
        '<b>' + esc(e.title) + '</b><span class="tiny faint">' + esc(e.status || '') + '</span></button>';
    }).join('') : '<div class="fz-blank">还没有实验</div>';
    openModal('分享实验', html);
  }

  function pickProject() {
    api('/api/projects').then(function (data) {
      var list = (data && (data.items || data.projects || data)) || [];
      if (!Array.isArray(list)) list = [];
      var manageable = list.filter(function (p) { return p.role === 'owner'; });
      var html = manageable.length ? manageable.map(function (p) {
        return '<button type="button" class="fz-pick" data-proj="' + Number(p.id) + '">' +
          '<b>' + esc(p.name) + '</b><span class="tiny faint">' + esc(p.role) + '</span></button>';
      }).join('') : '<div class="fz-blank">没有你有权管理的项目</div>';
      openModal('拉 TA 进项目', html);
    }).catch(function (e) { toast(e.message || '项目列表加载失败', true); });
  }

  /* ---------------- R2 多选转发 ---------------- */

  function loadReceipt(bid, el) {
    state.receipts = state.receipts || {};
    if (state.receipts[bid]) {
      el.textContent = '已读 ' + state.receipts[bid];
      el.title = '点开可以看具体谁读了';
      el.style.cursor = 'pointer';
      el.addEventListener('click', function () { showReceipt(bid); });
      return;
    }
    api('/api/dm/broadcast/' + encodeURIComponent(bid)).then(function (d) {
      state.receipts[bid] = d.read + '/' + d.total;
      el.textContent = '已读 ' + state.receipts[bid];
      el.style.cursor = 'pointer';
      el.addEventListener('click', function () { showReceipt(bid); });
    }).catch(function () { el.textContent = ''; });
  }

  function showReceipt(bid) {
    api('/api/dm/broadcast/' + encodeURIComponent(bid)).then(function (d) {
      var html = (d.items || []).map(function (it) {
        return '<div class="fz-pick" style="cursor:default">' +
          '<b>' + esc(it.username || ('用户 ' + it.peer)) + '</b>' +
          '<span class="tiny faint">' + (it.recalled ? '已撤回' : (it.read_at ? '已读 · ' + fmtTime(it.read_at) : '未读')) + '</span></div>';
      }).join('');
      openModal('已读 ' + d.read + '/' + d.total, html || '<div class="fz-blank">没有记录</div>');
    }).catch(function (e) { toast(e.message || '回执加载失败', true); });
  }

  function openBroadcast(kind, content, payload) {
    if (!state.friends || !state.friends.length) {
      toast('还没有好友，先去加一个', true);
      return;
    }
    var html = '<input type="search" id="fz-bc-q" class="fz-bc-q" ' +
      'placeholder="搜索名字 / 用户名 / 技能" aria-label="搜索好友">' +
      '<div class="tiny fz-bc-empty" id="fz-bc-empty" hidden>没有匹配的好友</div>';
    html += state.friends.map(function (f) {
      var kw = ((displayName(f) || '') + ' ' + (f.username || '') + ' ' +
        (f.skills || []).join(' ') + ' ' + (f.research_fields || '')).toLowerCase();
      return '<label class="fz-pick" data-kw="' + esc(kw) + '">' +
        '<input type="checkbox" value="' + Number(f.id) + '">' +
        '<b>' + esc(displayName(f)) + '</b>' +
        '<span class="tiny">' + esc(f.username || '') + '</span></label>';
    }).join('');
    html += '<div class="fz-modal-foot">' +
      '<div class="tiny" id="fz-bc-hint">已选 0 / 10 · 每人收到一条独立消息</div>' +
      '<button type="button" class="btn primary" id="fz-bc-go" disabled>发送给选中的人</button>' +
      '</div>';
    openModal(kind === 'text' ? '把这句话发给…' : '把这张卡发给…', html);
    var bq = $('fz-bc-q');
    if (bq) {
      bq.addEventListener('input', function () {
        var kw = bq.value.trim().toLowerCase();
        var shown = 0;
        Array.prototype.forEach.call(document.querySelectorAll('#fz-modal-body .fz-pick'),
          function (lb) {
            var hit = !kw || (lb.dataset.kw || '').indexOf(kw) >= 0;
            lb.style.display = hit ? '' : 'none';
            if (hit) shown++;
          });
        var empty = $('fz-bc-empty');
        if (empty) empty.hidden = shown > 0;
      });
      setTimeout(function () { bq.focus(); }, 30);
    }
    var syncBc = function () {
      var n = document.querySelectorAll('#fz-modal-body input[type=checkbox]:checked').length;
      $('fz-bc-hint').textContent = '已选 ' + n + ' / 10 · 每人收到一条独立消息';
      $('fz-bc-go').disabled = n === 0 || n > 10;
    };
    Array.prototype.forEach.call(
      document.querySelectorAll('#fz-modal-body input[type=checkbox]'),
      function (cb) { cb.addEventListener('change', syncBc); });
    $('fz-bc-go').addEventListener('click', async function () {
      var ids = Array.prototype.slice
        .call(document.querySelectorAll('#fz-modal-body input[type=checkbox]:checked'))
        .map(function (x) { return Number(x.value); });
      if (!ids.length) { toast('先选人', true); return; }
      if (ids.length > 10) { toast('一次最多 10 位', true); return; }
      var btn = $('fz-bc-go');
      btn.disabled = true;
      try {
        var r = await api('/api/dm/broadcast', {
          method: 'POST',
          body: { friend_ids: ids, kind: kind || 'text', content: content || '', payload: payload || {} }
        });
        closeModal();
        toast('已发给 ' + (r.count || ids.length) + ' 位好友');
        if (ids.indexOf(Number(state.peer)) >= 0) await reloadCurrent();
        await refreshConvs();
      } catch (e) {
        toast(e.message || '发送失败', true);
        btn.disabled = false;
      }
    });
  }

  /* ---------------- R7 本周进展摘要 ---------------- */

  function pickDigest() {
    if (!state.peer) { toast('先选一个好友', true); return; }
    api('/api/dm/digest?days=7').then(function (d) {
      var lines = String(d.text || '').split('\n');
      // 预览「可删不可加」：取消勾选即删掉该行，不能自己往里加内容
      var rows = lines.map(function (line, i) {
        if (!line.trim()) return '';
        return '<label class="fz-pick">' +
          '<input type="checkbox" checked data-line="' + i + '">' +
          '<b>' + esc(line) + '</b></label>';
      }).join('');
      var html = (rows || '<div class="fz-blank">这周没有可汇总的数据</div>') +
        '<div class="fz-modal-foot"><div class="tiny">发送后即为此版快照，不随 run 变化</div>' +
        '<button type="button" class="btn primary" id="fz-digest-go">发给 ' +
        esc(displayName(findFriend(state.peer) || {})) + '</button>' +
        '<button type="button" class="btn ghost" id="fz-digest-multi">发给多位…</button></div>';
      openModal('本周进展摘要', html);
      var build = function () {
        var keep = {};
        Array.prototype.forEach.call(
          document.querySelectorAll('#fz-modal-body input[data-line]:checked'),
          function (x) { keep[Number(x.dataset.line)] = true; });
        return lines.filter(function (l, i) { return keep[i]; }).join('\n').trim();
      };
      $('fz-digest-go').addEventListener('click', async function () {
        var text = build();
        if (!text) { toast('至少留一行', true); return; }
        closeModal();
        await send('digest_card', '', { text: text });
      });
      $('fz-digest-multi').addEventListener('click', function () {
        var text = build();
        if (!text) { toast('至少留一行', true); return; }
        closeModal();
        openBroadcast('digest_card', '', { text: text });
      });
    }).catch(function (e) { toast(e.message || '摘要生成失败', true); });
  }

  /* ---------------- R5 资源空档 ---------------- */

  function showResources() {
    if (!state.peer) return;
    api('/api/friends/resources/' + Number(state.peer)).then(function (d) {
      if (!d.registered) {
        openModal('资源空档', '<div class="fz-blank">对方还没有登记 GPU 资源</div>');
        return;
      }
      if (!d.models || !d.models.length) {
        openModal('资源空档', '<div class="fz-blank">未来 48 小时没有成段（≥2 小时）的空档</div>');
        return;
      }
      var html = d.models.map(function (m) {
        var mem = Number(m.memory_mb) > 0 ? Math.round(Number(m.memory_mb) / 1024) + ' GB' : '显存未登记';
        var slots = (m.free || []).map(function (w) {
          return '<span class="fz-metric">' + esc(w.label) + '</span>';
        }).join(' ');
        return '<div class="fz-pick" style="cursor:default;flex-wrap:wrap">' +
          '<b>' + esc(m.name || '显卡') + '</b>' +
          '<span class="tiny faint">' + mem + ' · ' + (m.borrowable ? '可借' : '维护中') + '</span>' +
          '<span class="tiny" style="width:100%">空闲：' + (slots || '—') + '</span></div>';
      }).join('');
      openModal('资源空档 · 未来 48 小时', html +
        '<div class="tiny faint" style="padding:8px 2px">只显示卡型号、显存与空闲时段；不含主机、路径与正在跑的实验。</div>');
    }).catch(function (e) { toast(e.message || '暂时看不到对方的资源', true); });
  }

  /* ---------------- R4 找 TA 帮忙 ---------------- */

  async function askForHelp(uid) {
    await openPeer(uid);
    var f = findFriend(uid) || {};
    var skill = (f.skills || [])[0] || '';
    var text = skill
      ? '你好，看到你擅长「' + skill + '」，我这边有个问题想请教：'
      : '你好，我这边有个问题想请教：';
    var input = $('fz-input');
    if (input) {
      input.value = text;
      input.focus();
      input.setSelectionRange(text.length, text.length);
    }
  }

  /* ---------------- 事件 ---------------- */

  function bind() {
    $('fz-list').addEventListener('click', async function (ev) {
      var add = ev.target.closest('[data-add]');
      if (add) {
        try {
          var r = await api('/api/friends/request', { method: 'POST', body: { username: add.dataset.add } });
          toast(r.message || '申请已发送');
          refreshAll();
        } catch (e) { toast(e.message || '申请失败', true); }
        return;
      }
      var ans = ev.target.closest('[data-ans]');
      if (ans) {
        try {
          await api('/api/friends/' + ans.dataset.fid + '/' + ans.dataset.ans, { method: 'POST' });
          toast(ans.dataset.ans === 'accept' ? '已添加为好友' : '已处理');
          refreshAll();
        } catch (e) { toast(e.message || '操作失败', true); }
        return;
      }
      var sk = ev.target.closest('[data-skill]');
      if (sk) {
        ev.stopPropagation();
        state.skillFilter = (state.skillFilter === sk.dataset.skill) ? '' : sk.dataset.skill;
        renderList();
        return;
      }
      var help = ev.target.closest('[data-help]');
      if (help) { ev.stopPropagation(); askForHelp(Number(help.dataset.help)); return; }
      var group = ev.target.closest('[data-project]');
      if (group) { openProject(Number(group.dataset.project)); return; }
      var item = ev.target.closest('[data-peer]');
      if (item) openPeer(item.dataset.peer);
    });

    // 搜索结果下拉里的「加好友」不在 #fz-list 内，需单独委托
    $('fz-find-result').addEventListener('click', async function (ev) {
      var add = ev.target.closest('[data-add]');
      if (!add || add.disabled) return;
      var label = add.textContent;
      add.disabled = true;
      add.textContent = '发送中…';
      try {
        var r = await api('/api/friends/request', { method: 'POST', body: { username: add.dataset.add } });
        toast(r.message || '申请已发送');
        $('fz-find-result').hidden = true;
        $('fz-find').value = '';
        await refreshAll();
      } catch (e) {
        add.disabled = false;
        add.textContent = label;
        toast(e.message || '申请失败', true);
      }
    });

    document.querySelectorAll('.fz-tabs button').forEach(function (btn) {
      btn.addEventListener('click', function () {
        document.querySelectorAll('.fz-tabs button').forEach(function (b) { b.classList.remove('on'); });
        btn.classList.add('on');
        state.tab = btn.dataset.tab;
        $('fz-find').placeholder = state.tab === 'projects' ? '搜项目群' : '找人 / 搜好友';
        if (state.tab === 'projects' && !state.minimized) refreshProjectGroups();
        renderList();
      });
    });

    $('fz-stream').addEventListener('click', async function (ev) {
      var r = ev.target.closest('[data-recall]');
      if (!r) return;
      try {
        await api('/api/dm/messages/' + r.dataset.recall + '/recall', { method: 'POST' });
        await reloadCurrent();
      } catch (e) { toast(e.message || '撤回失败', true); }
    });

    $('fz-send').addEventListener('click', function () {
      var t = $('fz-input');
      var v = (t.value || '').trim();
      if (!v) return;
      t.value = '';
      if (state.mode === 'project') { sendProject(v); return; }
      send('text', v);
    });

    $('fz-input').addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        $('fz-send').click();
      }
    });

    var fileInput = $('fz-file-input');
    if (fileInput) {
      fileInput.addEventListener('change', function () {
        var f = this.files && this.files[0];
        this.value = '';
        if (f) sendFile(f);
      });
    }
    var imgBtn = $('fz-tool-img');
    if (imgBtn) imgBtn.addEventListener('click', function () {
      if (!state.peer) { toast('先选一个好友', true); return; }
      if (fileInput) { fileInput.accept = 'image/*'; fileInput.click(); }
    });
    var fileBtn = $('fz-tool-file');
    if (fileBtn) fileBtn.addEventListener('click', function () {
      if (!state.peer) { toast('先选一个好友', true); return; }
      if (fileInput) { fileInput.accept = ''; fileInput.click(); }
    });

    var multiBtn = $('fz-tool-multi');
    if (multiBtn) multiBtn.addEventListener('click', function () {
      var v = ($('fz-input').value || '').trim();
      if (!v) { toast('先在输入框写一句话，再选人', true); return; }
      openBroadcast('text', v);
    });

    // 粘贴图片直接发送
    $('fz-input').addEventListener('paste', function (ev) {
      var items = (ev.clipboardData && ev.clipboardData.files) || [];
      for (var i = 0; i < items.length; i++) {
        if (items[i] && String(items[i].type || '').indexOf('image/') === 0) {
          ev.preventDefault();
          sendFile(items[i]);
          return;
        }
      }
    });

    // 拖文件到聊天区发送
    var zone = document.querySelector('.fz-main') || $('fz-stream');
    var depth = 0;
    if (zone) {
      zone.addEventListener('dragenter', function (ev) {
        if (!ev.dataTransfer || !ev.dataTransfer.types || ev.dataTransfer.types.indexOf('Files') < 0) return;
        ev.preventDefault();
        depth++;
        zone.classList.add('drop');
      });
      zone.addEventListener('dragover', function (ev) {
        if (!ev.dataTransfer || !ev.dataTransfer.types || ev.dataTransfer.types.indexOf('Files') < 0) return;
        ev.preventDefault();
        ev.dataTransfer.dropEffect = 'copy';
      });
      zone.addEventListener('dragleave', function () {
        depth = Math.max(0, depth - 1);
        if (!depth) zone.classList.remove('drop');
      });
      zone.addEventListener('drop', function (ev) {
        ev.preventDefault();
        depth = 0;
        zone.classList.remove('drop');
        var files = (ev.dataTransfer && ev.dataTransfer.files) || [];
        for (var i = 0; i < files.length; i++) sendFile(files[i]);
      });
    }

    $('fz-tool-exp').addEventListener('click', pickExperiment);
    $('fz-tool-cal').addEventListener('click', function () {
      send('calendar_card', '', {});
    });

    $('fz-min').addEventListener('click', function () { minimize(state.peer); });
    $('fz-mini').addEventListener('click', function () {
      restore();
      if (state.mode === 'project' && state.project) { openProject(state.project); return; }
      var uid = Number(localStorage.getItem(MIN_KEY) || 0);
      if (uid) openPeer(uid);
    });
    $('fz-fold').addEventListener('click', function () {
      state.soloChat = !state.soloChat;
      $('fz').classList.toggle('fz-solo', state.soloChat);
    });

    $('fz-more').addEventListener('click', function (ev) {
      ev.stopPropagation();
      $('fz-menu').hidden = !$('fz-menu').hidden;
    });
    document.addEventListener('click', function () { $('fz-menu').hidden = true; });

    $('fz-menu').addEventListener('click', async function (ev) {
      var b = ev.target.closest('[data-act]');
      if (!b) return;
      var f = findFriend(state.peer);
      var act = b.dataset.act;
      $('fz-menu').hidden = true;
      if (act === 'alias') {
        var name = window.prompt('给 TA 起个备注名（留空则清除）', f ? f.alias || '' : '');
        if (name === null) return;
        try {
          await api('/api/friends/alias', { method: 'PUT', body: { uid: state.peer, alias: name } });
          toast('已更新备注');
          refreshAll();
          openPeer(state.peer);
        } catch (e) { toast(e.message || '更新失败', true); }
        return;
      }
      if (act === 'block') {
        if (!window.confirm('拉黑后双方都不能再私聊，确定？')) return;
        try {
          await api('/api/friends/' + (f ? f.fid : 0) + '/block', { method: 'POST' });
          toast('已拉黑');
          location.reload();
        } catch (e) { toast(e.message || '操作失败', true); }
        return;
      }
      if (act === 'remove') {
        if (!window.confirm('删除好友后聊天记录仍保留在本机，确定？')) return;
        try {
          await api('/api/friends/' + (f ? f.fid : 0), { method: 'DELETE' });
          toast('已删除好友');
          location.reload();
        } catch (e) { toast(e.message || '操作失败', true); }
        return;
      }
      if (act === 'invite') pickProject();
      if (act === 'resources') showResources();
    });

    var digestBtn = $('fz-tool-digest');
    if (digestBtn) digestBtn.addEventListener('click', pickDigest);

    // R6：卡片里的「附议 / 有异议」
    $('fz-stream').addEventListener('click', function (ev) {
      var btn = ev.target.closest('[data-endorse]');
      if (btn) { ev.stopPropagation(); endorseCard(btn); }
    });

    $('fz-modal').addEventListener('click', function (ev) {
      if (ev.target === $('fz-modal') || ev.target.closest('#fz-modal-close')) { closeModal(); return; }
      var exp = ev.target.closest('[data-exp]');
      if (exp) {
        closeModal();
        send('experiment_card', '', { exp_id: Number(exp.dataset.exp) });
        return;
      }
      var proj = ev.target.closest('[data-proj]');
      if (proj) {
        closeModal();
        inviteToProject(Number(proj.dataset.proj));
      }
    });

    $('fz-find').addEventListener('input', debounce(async function () {
      var q = ($('fz-find').value || '').trim();
      renderList();
      var box = $('fz-find-result');
      if (q.length < 2) { box.hidden = true; return; }
      try {
        var data = await api('/api/friends/search?q=' + encodeURIComponent(q));
        var items = (data && data.items) || [];
        var known = items.filter(function (u) { return u.relation !== 'accepted'; });
        box.innerHTML = items.length ? items.map(function (u) {
          var label = u.relation === 'accepted' ? '已是好友'
            : u.relation === 'pending_out' ? '已申请'
              : u.relation === 'pending_in' ? '同意' : '加好友';
          return '<div class="fz-item static"><span class="fz-avatar">' + esc(initial(u.username)) + '</span>' +
            '<span class="fz-item-main"><span class="fz-item-top"><b>' + esc(u.username) + '</b></span>' +
            '<span class="fz-item-sub">' + esc(u.research_fields || '') + '</span></span>' +
            (u.relation === 'none' || u.relation === 'declined'
              ? '<button type="button" class="fz-mini-btn" data-add="' + esc(u.username) + '">' + label + '</button>'
              : '<span class="tiny faint">' + label + '</span>') + '</div>';
        }).join('') : '<div class="fz-blank tiny faint">没有找到，试试完整用户名</div>';
        box.hidden = false;
      } catch (e) { box.hidden = true; }
      void known;
    }, 220));

    $('fz-hide-nav').checked = !!boot.hide_nav;
    $('fz-hide-nav').addEventListener('change', async function () {
      try {
        await api('/api/social/settings', { method: 'PUT', body: { hide_friends: this.checked } });
        var link = document.querySelector('.nav-friends');
        if (link) link.style.display = this.checked ? 'none' : '';
        var podBtn = document.getElementById('pod-friends');
        if (podBtn) podBtn.style.display = this.checked ? 'none' : '';
        toast(this.checked ? '入口已隐藏，仍可直接访问 /friends' : '入口已恢复');
      } catch (e) {
        this.checked = !this.checked;
        toast(e.message || '保存失败', true);
      }
    });
  }

  async function inviteToProject(pid) {
    try {
      var r = await api('/api/projects/' + pid + '/invites/friends', {
        method: 'POST',
        body: { friend_ids: [state.peer], role: 'editor' }
      });
      if (r && r.invited && r.invited.length) {
        toast('已发出邀请，并给对方发了一条消息');
        await refreshConvs();
      } else {
        toast('TA 可能已经在项目里了', true);
      }
    } catch (e) { toast(e.message || '邀请失败', true); }
  }

  async function reloadCurrent() {
    if (!state.peer) return;
    state.lastId = 0;
    await loadMessages(state.peer);
  }

  function syncMeCount() {
    var el = document.getElementById('fz-me-friends');
    if (el) el.textContent = '好友 ' + state.friends.length + ' 人';
  }

  async function refreshAll() {
    var data = await api('/api/friends').catch(function () { return null; });
    if (data) {
      state.friends = data.friends || [];
      state.pending = data.pending || [];
      state.suggested = data.suggested || [];
      if (data.projects) state.projects = data.projects;
    }
    await refreshConvs();
    await refreshProjectGroups();
    renderList();
    syncMeCount();
  }

  function debounce(fn, ms) {
    var t;
    return function () {
      var args = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, args); }, ms);
    };
  }

  function poll() {
    if (document.hidden || state.minimized) return;
    if (state.mode === 'project') {
      refreshProjectGroups();
      loadProjectMessages(true);
      return;
    }
    api('/api/dm/conversations', { fresh: true }).then(function (data) {
      state.conv = (data && data.items) || [];
      renderList();
      updateNavBadge(data && data.unread);
      var c = findConv(state.peer);
      if (c && c.last && Number(c.last.id) > state.lastId) loadMessages(state.peer, true);
    }).catch(function () {});
  }

  /* ---------------- 启动 ---------------- */

  bind();
  renderList();
  updateNavBadge(boot.unread);

  // 弹窗（父页面）每次打开会发消息，让内嵌页重新拉一次好友/会话数据
  window.addEventListener('message', function (ev) {
    if (ev.origin !== location.origin) return;
    if (ev.data && ev.data.type === 'reki:friends-refresh') refreshAll();
  });
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden && !state.minimized) refreshAll();
  });
  document.querySelectorAll('.fz-tabs button').forEach(function (btn) {
    if (btn.dataset.tab === 'chat') btn.classList.add('on');
  });

  var saved = 0;
  try { saved = Number(localStorage.getItem(MIN_KEY) || 0); } catch (e) {}
  var want = Number(boot.with || 0) || saved;
  if (want) {
    openPeer(want);
    if (!boot.with && saved) minimize(saved);
  }

  setInterval(poll, 5000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) poll();
  });
})();
