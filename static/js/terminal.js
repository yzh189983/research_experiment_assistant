/* 网页终端：xterm.js + WebSocket → 后端 paramiko shell 通道
 *
 * T-09 起支持多会话：每个会话独立 xterm / WebSocket / 重连 / 字号，
 * 侧边栏始终作用于当前主机（监控 / 实验 / 环境 / 转发 / 录制…）。
 */
(function () {
  const HOST = window.__HOST__ || {};
  const READ_ONLY = !!window.__READ_ONLY__;
  const MAX_SESSIONS = 6;

  const stack = document.getElementById('term-stack');
  const sessTabs = document.getElementById('sess-tabs');
  const dot = document.getElementById('conn-dot');
  const statusEl = document.getElementById('term-status');
  const overlay = document.getElementById('overlay');
  const overlayMsg = document.getElementById('overlay-msg');

  const t = (k, fb) => (window.I18n && I18n.t) ? I18n.t(k, fb) : fb;
  // 顶栏主机区域 = 服务器切换下拉：点击展开，选一台直接跳过去
  (function initHostSwitch() {
    const btn = document.getElementById('host-switch-btn');
    const menu = document.getElementById('host-menu');
    if (!btn || !menu) return;
    const options = () => Array.from(menu.querySelectorAll('.term-host-opt'));
    const isOpen = () => !menu.classList.contains('hide');
    function setOpen(open, focusCurrent) {
      menu.classList.toggle('hide', !open);
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open && focusCurrent) {
        const cur = menu.querySelector('.term-host-opt.on') || options()[0];
        if (cur) setTimeout(() => cur.focus({ preventScroll: true }), 0);
      }
    }
    btn.addEventListener('click', ev => {
      ev.stopPropagation();
      setOpen(!isOpen(), true);
    });
    btn.addEventListener('keydown', ev => {
      if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        if (!isOpen()) setOpen(true, true);
      }
    });
    menu.addEventListener('keydown', ev => {
      const list = options();
      if (!list.length) return;
      const i = list.indexOf(document.activeElement);
      if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        (list[i + 1] || list[0]).focus();
      } else if (ev.key === 'ArrowUp') {
        ev.preventDefault();
        (list[i - 1] || list[list.length - 1]).focus();
      } else if (ev.key === 'Home') {
        ev.preventDefault();
        list[0].focus();
      } else if (ev.key === 'End') {
        ev.preventDefault();
        list[list.length - 1].focus();
      } else if (ev.key === 'Escape') {
        ev.preventDefault();
        setOpen(false);
        btn.focus();
      } else if (ev.key === 'Tab') {
        setOpen(false);
      }
    });
    document.addEventListener('click', ev => {
      if (isOpen() && !btn.contains(ev.target) && !menu.contains(ev.target)) setOpen(false);
    });
    document.addEventListener('keydown', ev => {
      if (ev.key === 'Escape' && isOpen()) {
        setOpen(false);
        btn.focus();
      }
    });
  })();

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const THEME = {
    background: '#0E1110', foreground: '#D6D6CF', cursor: '#6FE0BE',
    cursorAccent: '#0E1110', selectionBackground: '#2A423B',
    black: '#22271F', red: '#E06C75', green: '#98C379', yellow: '#E5C07B',
    blue: '#61AFEF', magenta: '#C678DD', cyan: '#56B6C2', white: '#D6D6CF',
    brightBlack: '#5C6370', brightRed: '#EF7B85', brightGreen: '#A9D48C',
    brightYellow: '#F0CD8B', brightBlue: '#7CC0F5', brightMagenta: '#D08FE5',
    brightCyan: '#6FCAD6', brightWhite: '#F2F2EE'
  };

  let fontSize = Number(localStorage.getItem('rekit.term.fontSize') || 13);
  const sessions = [];
  let activeId = 0;
  let seq = 0;
  let pendingPid = '';

  function active() {
    return sessions.find(s => s.id === activeId) || sessions[0] || null;
  }

  // ==================== 会话管理（T-09） ====================
  function newSession(opts) {
    opts = opts || {};
    if (sessions.length >= MAX_SESSIONS) {
      toast(t('terminal.tooManySessions', '最多同时开 6 个会话'), false);
      return null;
    }
    const id = ++seq;
    const pane = document.createElement('div');
    pane.className = 'term-pane';
    stack.appendChild(pane);

    const term = new Terminal({
      fontFamily: '"SF Mono", ui-monospace, Menlo, Monaco, Consolas, "PingFang SC", monospace',
      fontSize: opts.fontSize || fontSize,
      lineHeight: 1.25, cursorBlink: true, cursorStyle: 'bar',
      scrollback: 5000, allowProposedApi: true, macOptionIsMeta: true, theme: THEME
    });
    const fit = new FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open(pane);

    // U6：把「已提交审批 #12」变成可点链接，跳到项目页的审批卡
    try {
      term.registerLinkProvider({
        provideLinks(lineNo, callback) {
          const line = term.buffer.active.getLine(lineNo - 1);
          const text = line ? line.translateToString(true) : '';
          const m = /已提交审批 #(\d+)/.exec(text);
          if (!m) return callback(undefined);
          const pid = new URLSearchParams(location.search).get('pid') || '';
          const start = text.indexOf(m[0]) + 1;
          callback({ links: [{
            text: m[0],
            range: { start: { x: start, y: lineNo }, end: { x: start + m[0].length, y: lineNo } },
            activate() { location.href = pid ? `/project/${pid}?tab=overview` : '/projects'; },
            decorations: { underline: true, pointerCursor: true },
          }] });
        },
      });
    } catch (e) { /* 旧版 xterm 没有 link provider，退化为纯文本 */ }

    const tab = document.createElement('div');
    tab.className = 'sess-tab';
    tab.dataset.sess = String(id);
    tab.innerHTML = '<span class="sess-dot wait"></span><span class="sess-name"></span>' +
      '<span class="sess-ro hide">RO</span><span class="sess-rec hide">●</span>' +
      '<span class="sess-x" title="关闭会话">×</span>';
    sessTabs.appendChild(tab);

    const s = {
      id, el: pane, term, fit, tab,
      ws: null, retries: 0, closedByUser: false, pingTimer: null,
      ro: !!opts.readOnly,
      name: opts.name || (opts.readOnly
        ? t('terminal.roSession', '只读会话')
        : t('terminal.session', '会话') + ' ' + id),
      recording: false, recBytes: 0,
      search: { q: '', hits: [], idx: -1 }
    };
    sessions.push(s);
    tab.querySelector('.sess-name').textContent = s.name;
    if (s.ro) tab.querySelector('.sess-ro').classList.remove('hide');

    tab.onclick = ev => {
      if (ev.target.classList.contains('sess-x')) { closeSession(s.id); return; }
      activate(s.id);
    };
    tab.ondblclick = ev => {
      if (ev.target.classList.contains('sess-x')) return;
      renameSession(s);
    };

    term.onData(d => sendInput(s, d));
    term.onBinary(d => sendInput(s, d));
    term.onResize(({ cols, rows }) => sendCtl(s, { type: 'resize', cols, rows }));

    activate(id);
    connect(s);
    return s;
  }
  function activate(id) {
    const s = sessions.find(x => x.id === id);
    if (!s) return;
    activeId = id;
    sessions.forEach(x => {
      x.el.classList.toggle('on', x.id === id);
      x.tab.classList.toggle('on', x.id === id);
    });
    requestAnimationFrame(() => {
      // 文件模式里终端是隐藏的，此时 fit 会把 cols/rows 算成很小，切回来再重算
      if (fmState.mode === 'shell') { try { s.fit.fit(); } catch (e) { /* 尺寸未知时忽略 */ } }
      s.term.focus();
      updateStatus(s);
      updateRecordBtn(s);
    });
  }

  function closeSession(id) {
    const i = sessions.findIndex(x => x.id === id);
    if (i < 0) return;
    const s = sessions[i];
    s.closedByUser = true;
    if (s.pingTimer) clearInterval(s.pingTimer);
    if (s.ws) { try { s.ws.close(); } catch (e) { } }
    try { s.term.dispose(); } catch (e) { }
    s.el.remove();
    s.tab.remove();
    sessions.splice(i, 1);
    if (!sessions.length) { newSession({}); return; }
    if (activeId === id) activate(sessions[Math.max(0, i - 1)].id);
  }

  async function renameSession(s) {
    const name = await askInput({ title: t('terminal.renameSession', '重命名会话'),
      label: t('terminal.sessionName', '会话名称'), value: s.name });
    if (!name) return;
    s.name = String(name).slice(0, 24);
    s.tab.querySelector('.sess-name').textContent = s.name;
  }

  function setDot(s, cls) {
    const d = s.tab.querySelector('.sess-dot');
    if (d) d.className = 'sess-dot ' + cls;
    if (s.id === activeId) dot.className = 'term-dot ' + cls;
  }

  function updateStatus(s, text) {
    if (s.id !== activeId) return;
    if (text !== undefined) statusEl.textContent = text;
  }

  // ==================== 连接 ====================
  function connect(s) {
    if (s.ws) { try { s.ws.close(); } catch (e) { } }
    if (s.pingTimer) { clearInterval(s.pingTimer); s.pingTimer = null; }
    s.closedByUser = false;
    setDot(s, 'wait');
    updateStatus(s, t('terminal.signing', '票据签发中…'));
    if (s.id === activeId) hideOverlay();

    api('/api/terminal/' + HOST.id + '/ticket', {
      method: 'POST', body: s.ro ? { read_only: true } : {}
    }).then(r => {
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const url = proto + '://' + location.host + '/ws/terminal/' + HOST.id +
        '?cols=' + s.term.cols + '&rows=' + s.term.rows +
        '&ticket=' + encodeURIComponent(r.ticket);
      const ws = new WebSocket(url);
      s.ws = ws;
      ws.binaryType = 'arraybuffer';

      ws.onopen = () => {
        s.retries = 0;
        setDot(s, 'on');
        updateStatus(s, s.ro ? t('terminal.connRo', '已连接（只读）') : t('terminal.connected', '已连接'));
        if (s.id === activeId) s.term.focus();
        try { s.fit.fit(); } catch (e) { }
        sendCtl(s, { type: 'resize', cols: s.term.cols, rows: s.term.rows });
        s.pingTimer = setInterval(() => sendCtl(s, { type: 'ping' }), 15000);
      };

      ws.onmessage = ev => {
        if (typeof ev.data === 'string') {
          let m = null;
          try { m = JSON.parse(ev.data); } catch (e) { }
          if (m && (m.type === 'pong' || m.type === 'ping')) return;
          if (m && m.type === 'record') { applyRecordState(s, m); return; }
          if (m && m.type === 'ready') {
            setDot(s, 'on');
            if (m.read_only || s.ro) {
              updateStatus(s, t('terminal.connRo', '已连接（只读）'));
              s.term.writeln('\x1b[38;5;245m[' + t('terminal.roNotice', '只读观察模式：输入已禁用') + ']\x1b[0m');
            } else {
              updateStatus(s, t('terminal.connected', '已连接'));
            }
            return;
          }
          if (m && m.type === 'error') {
            s.closedByUser = true;
            setDot(s, 'off');
            updateStatus(s, t('terminal.connFail', '连接失败'));
            if (s.id === activeId) showOverlay(m.message || t('terminal.connFail', '连接失败'), true);
            return;
          }
          if (m && m.type === 'exit') {
            setDot(s, 'off');
            updateStatus(s, t('terminal.ended', '会话已结束'));
            s.term.write('\r\n\x1b[38;5;245m[' + t('terminal.ended', '会话已结束') + ']\x1b[0m\r\n');
            if (s.id === activeId) {
              showOverlay(t('terminal.endedHint', '远程会话已结束，点「重连」开一个新会话。'), false);
            }
            return;
          }
          s.term.write(ev.data);
          return;
        }
        s.term.write(new Uint8Array(ev.data));
      };

      ws.onclose = () => {
        if (s.pingTimer) { clearInterval(s.pingTimer); s.pingTimer = null; }
        setDot(s, 'off');
        if (s.closedByUser) return;
        updateStatus(s, t('terminal.disconnected', '已断开'));
        if (s.retries < 2) {
          s.retries++;
          updateStatus(s, t('terminal.reconnecting', '重连中…') + '(' + s.retries + '/2)');
          setTimeout(() => connect(s), 700);
        } else if (s.id === activeId) {
          showOverlay(t('terminal.disconnectHint',
            '连接已断开。可能是网络中断，或服务器主动关闭了会话。'), true);
        }
      };
      ws.onerror = () => { };
    }).catch(err => {
      setDot(s, 'off');
      updateStatus(s, t('terminal.ticketFail', '票据获取失败'));
      if (s.id === activeId) {
        showOverlay(err.message || t('terminal.ticketErr', '无法获取终端票据'), true);
      }
    });
  }

  function sendCtl(s, obj) {
    if (s.ws && s.ws.readyState === WebSocket.OPEN) s.ws.send(JSON.stringify(obj));
  }

  function sendInput(s, data) {
    if (s.ro || READ_ONLY) return;
    if (s.ws && s.ws.readyState === WebSocket.OPEN) {
      s.ws.send(JSON.stringify({ type: 'input', data: data }));
    }
  }

  function showOverlay(msg, isErr) {
    overlayMsg.innerHTML = isErr ? '<span class="err">' + esc(msg) + '</span>' : esc(msg);
    overlay.classList.remove('hide');
  }
  function hideOverlay() { overlay.classList.add('hide'); }
  // ==================== 工具栏 ====================
  function applyFont(delta) {
    const s = active();
    if (!s) return;
    const size = Math.min(22, Math.max(10, (s.term.options.fontSize || fontSize) + delta));
    s.term.options.fontSize = size;
    fontSize = size;
    localStorage.setItem('rekit.term.fontSize', size);
    try { s.fit.fit(); } catch (e) { }
  }

  document.getElementById('btn-font-plus').onclick = () => applyFont(1);
  document.getElementById('btn-font-minus').onclick = () => applyFont(-1);
  document.getElementById('btn-reconnect').onclick = () => {
    const s = active();
    if (!s) return;
    s.term.reset();
    connect(s);
  };
  document.getElementById('btn-overlay-retry').onclick = () => {
    const s = active();
    if (!s) return;
    s.term.reset();
    connect(s);
  };
  document.getElementById('sess-add').onclick = () => newSession({});
  document.getElementById('sess-add-ro').onclick = () => newSession({ readOnly: true });

  let rt = null;
  window.addEventListener('resize', () => {
    if (fmState.mode !== 'shell') return;
    clearTimeout(rt);
    rt = setTimeout(() => {
      const s = active();
      if (s) { try { s.fit.fit(); } catch (e) { } }
    }, 120);
  });

  window.addEventListener('beforeunload', () => {
    sessions.forEach(s => {
      s.closedByUser = true;
      if (s.ws) { try { s.ws.close(); } catch (e) { } }
    });
  });

  // ==================== 会话内搜索 ====================
  const searchBar = document.getElementById('term-searchbar');
  const searchInput = document.getElementById('term-search-input');
  const searchCount = document.getElementById('term-search-count');

  function bufferLines(s) {
    const b = s.term.buffer.active;
    const out = [];
    for (let i = 0; i < b.length; i++) {
      const ln = b.getLine(i);
      out.push(ln ? ln.translateToString(true) : '');
    }
    return out;
  }

  function runSearch(s, q, jump) {
    s.search.q = q;
    s.search.hits = [];
    s.search.idx = -1;
    if (!q) { searchCount.textContent = '0/0'; return; }
    const needle = q.toLowerCase();
    bufferLines(s).forEach((line, i) => {
      const low = line.toLowerCase();
      let from = 0;
      while (s.search.hits.length < 500) {
        const col = low.indexOf(needle, from);
        if (col < 0) break;
        s.search.hits.push({ row: i, col: col });
        from = col + Math.max(1, needle.length);
      }
    });
    if (s.search.hits.length && jump !== false) gotoHit(s, 0);
    else searchCount.textContent = '0/' + s.search.hits.length;
  }

  function gotoHit(s, idx) {
    const hits = s.search.hits;
    if (!hits.length) { searchCount.textContent = '0/0'; return; }
    s.search.idx = (idx % hits.length + hits.length) % hits.length;
    const h = hits[s.search.idx];
    try {
      s.term.select(h.col, h.row, s.search.q.length);
      s.term.scrollToLine(Math.max(0, h.row - Math.floor(s.term.rows / 2)));
    } catch (e) { }
    searchCount.textContent = (s.search.idx + 1) + '/' + hits.length;
  }

  document.getElementById('btn-term-search').onclick = () => {
    searchBar.classList.toggle('hide');
    if (!searchBar.classList.contains('hide')) {
      searchInput.focus();
      searchInput.select();
    }
  };
  document.getElementById('btn-search-close').onclick = () => {
    searchBar.classList.add('hide');
    const s = active();
    if (s) s.term.focus();
  };
  searchInput.oninput = () => {
    const s = active();
    if (s) runSearch(s, searchInput.value, true);
  };
  searchInput.onkeydown = ev => {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      const s = active();
      if (s) gotoHit(s, s.search.idx + (ev.shiftKey ? -1 : 1));
    } else if (ev.key === 'Escape') {
      searchBar.classList.add('hide');
    }
  };
  document.getElementById('btn-search-next').onclick = () => {
    const s = active();
    if (s) gotoHit(s, s.search.idx + 1);
  };
  document.getElementById('btn-search-prev').onclick = () => {
    const s = active();
    if (s) gotoHit(s, s.search.idx - 1);
  };
  // ==================== 录制 / 导出（T-12） ====================
  function fmtSize(n) {
    return fmt.bytes(n);
  }

  function applyRecordState(s, m) {
    s.recording = !!m.recording;
    s.recBytes = m.bytes || 0;
    const badge = s.tab.querySelector('.sess-rec');
    if (badge) badge.classList.toggle('hide', !s.recording);
    updateRecordBtn(s);
    if (!s.recording && m.reason) {
      toast(t('terminal.recStopped', '录制已停止') + '：' + m.reason, false);
    }
  }

  function updateRecordBtn(s) {
    const btn = document.getElementById('btn-term-record');
    if (!btn || !s || s.id !== activeId) return;
    btn.classList.toggle('on', !!s.recording);
    btn.textContent = s.recording
      ? t('terminal.recording', '录制中') + ' ' + fmtSize(s.recBytes)
      : t('terminal.record', '录制');
  }

  document.getElementById('btn-term-record').onclick = () => {
    const s = active();
    if (!s) return;
    if (!s.ws || s.ws.readyState !== WebSocket.OPEN) {
      toast(t('terminal.notConnected', '还没连上，先等连接成功'), false);
      return;
    }
    sendCtl(s, { type: 'record', on: !s.recording, title: s.name });
  };

  function downloadText(name, text) {
    const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  }

  document.getElementById('btn-term-export').onclick = () => {
    const s = active();
    if (!s) return;
    const text = bufferLines(s).join('\n').replace(/\n{3,}/g, '\n\n').replace(/\s+$/, '');
    if (!text.trim()) { toast(t('terminal.exportEmpty', '当前会话还没有内容'), false); return; }
    downloadText('terminal-' + (HOST.name || HOST.id) + '-' + Date.now() + '.txt', text);
  };

  // ==================== 侧边栏 ====================
  const page = document.querySelector('.term-page');
  const sb = {
    open: localStorage.getItem('rekit.term.side') === '1',
    tab: 'stats',
    logs: { runId: 0, name: 'run.log', offset: 0, raw: '', paused: false, kw: '', timer: null },
    gpu: { open: {}, apps: null, loading: false },
    env: { compare: [] },
    lastGpus: []
  };

  function setSide(v) {
    sb.open = v;
    page.classList.toggle('side-open', v);
    localStorage.setItem('rekit.term.side', v ? '1' : '0');
    const s = active();
    if (v) {
      if (s && fmState.mode === 'shell') { try { s.fit.fit(); } catch (e) { } }
      onTab(sb.tab);
    } else {
      setTimeout(() => {
        const x = active();
        if (x && fmState.mode === 'shell') { try { x.fit.fit(); } catch (e) { } }
      }, 240);
    }
  }
  // 注意：首次 setSide 放在脚本末尾，避免在下方常量初始化前触发 onTab。
  document.getElementById('btn-side-toggle').onclick = () => setSide(!sb.open);
  document.getElementById('btn-side-close').onclick = () => setSide(false);

  document.querySelectorAll('.side-tab').forEach(tab => {
    tab.onclick = () => {
      document.querySelectorAll('.side-tab').forEach(x => {
        const on = x === tab;
        x.classList.toggle('on', on);
        x.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      document.querySelectorAll('.side-pane').forEach(p =>
        p.classList.toggle('on', p.dataset.sidePane === tab.dataset.sideTab));
      sb.tab = tab.dataset.sideTab;
      onTab(sb.tab);
    };
  });

  function onTab(which) {
    if (which === 'stats') loadStats();
    if (which === 'procs') loadProcs();
    if (which === 'exp') { if (!sb.expLoaded) { sb.expLoaded = true; loadExperiments(); } }
    if (which === 'env') { if (!sb.envLoaded) { sb.envLoaded = true; loadEnvSnapshots(); } }
    if (which === 'fwd') loadForwards();
    if (which === 'sess') loadRecordings();
    if (which === 'exp' && sb.logs.runId && !sb.logs.paused) startLogPoll();
  }

  function insertCmd(value) {
    const s = active();
    if (!s || s.ro || READ_ONLY) {
      toast(t('terminal.roNotice', '只读观察模式：输入已禁用'), false);
      return;
    }
    s.term.focus();
    // 必须用 paste（会触发 onData → WebSocket）：term.write 只写本地缓冲，
    // 文本不会被送到远程 PTY，回车时会变成一句空命令。
    // 粘贴内容一律压成单行：换行在终端里等价于回车，多行会连带执行前面的命令。
    const raw = String(value == null ? '' : value);
    const one = raw.replace(/\r\n|\r|\n/g, ' ').replace(/[ \t]{2,}/g, ' ').trim();
    if (!one) return;
    s.term.paste(one);
    if (one !== raw.trim()) {
      toast(t('terminal.askMultiline', '多行已合并为一行，确认后再按 Enter 执行'), false);
    }
  }

  // 高危命令插入前二次确认：必须手动输入 yes，避免误触把危险命令送进输入行。
  // 注意这只是「插入」的闸门，真正执行仍然只能由用户按 Enter。
  async function guardInsert(cmd, level, reasons) {
    if (level !== 'high') { insertCmd(cmd); return; }
    const why = (reasons || []).filter(Boolean).slice(0, 4);
    const ok = await confirmDanger({
      title: t('terminal.askHighTitle', '高危命令，确认插入？'),
      level: 'danger',
      message: t('terminal.askHighMsg', '命令只会被放进终端输入行，不会自动执行；按 Enter 才会真正运行。'),
      consequences: why.length ? why : [t('terminal.askHighMsg2', '请逐字核对路径与参数，尤其是删除、覆盖类操作')],
      requireText: 'yes',
      confirmText: t('terminal.askHighOk', '插入'),
      cancelText: t('terminal.askCancel', '取消'),
      auditAction: 'terminal_ask_insert_high',
    });
    if (ok) insertCmd(cmd);
  }
  // ==================== 资源监控 + GPU 进程归属（T-07） ====================
  const stTime = document.getElementById('stats-time');
  const bars = {
    cpu: document.getElementById('st-cpu-bar'),
    mem: document.getElementById('st-mem-bar'),
    disk: document.getElementById('st-disk-bar')
  };
  let statsBusy = false;

  function setBar(bar, v) {
    bar.style.width = (v == null ? 0 : Math.max(0, Math.min(100, v))) + '%';
    if (v != null) {
      bar.parentElement.className = 'side-bar' + (v >= 85 ? ' danger' : v >= 65 ? ' warn' : '');
    }
  }

  function mb(n) {
    if (n == null) return '—';
    return n >= 1024 ? (n / 1024).toFixed(1) + ' GB' : Math.round(n) + ' MB';
  }

  function renderStats(st) {
    const cpu = st.cpu || {}, mem = st.mem || {}, disk = st.disk || {};
    document.getElementById('st-cpu-usage').textContent = cpu.usage != null ? Math.round(cpu.usage) + '%' : '—';
    document.getElementById('st-cpu-meta').textContent =
      (cpu.cores ? cpu.cores + ' ' + t('terminal.cores', '核') + ' · ' : '') +
      t('terminal.load', '负载') + ' ' + (cpu.load || '—');
    setBar(bars.cpu, cpu.usage);

    document.getElementById('st-mem-usage').textContent = mem.percent != null ? Math.round(mem.percent) + '%' : '—';
    document.getElementById('st-mem-meta').textContent =
      mb(mem.used) + ' / ' + mb(mem.total) + ' · ' + t('terminal.free', '可用') + ' ' + mb(mem.avail);
    setBar(bars.mem, mem.percent);

    const dp = disk.percent != null ? parseFloat(disk.percent) : null;
    document.getElementById('st-disk-usage').textContent = dp != null ? Math.round(dp) + '%' : '—';
    document.getElementById('st-disk-meta').textContent =
      (disk.used || '—') + ' / ' + (disk.total || '—') + ' · ' + (disk.path || '');
    setBar(bars.disk, dp);

    renderGpus(st.has_gpu ? (st.gpus || []) : []);
  }

  function renderGpus(gpus) {
    sb.lastGpus = gpus;
    const gbox = document.getElementById('st-gpu');
    if (!gpus.length) {
      gbox.innerHTML = '<div class="gpu-none">' + t('terminal.noGpu', '未检测到 GPU') + '</div>';
      return;
    }
    gbox.innerHTML = gpus.map(g => {
      const upct = g.mem_total ? Math.round(g.mem_used / g.mem_total * 100) : 0;
      const key = String(g.index);
      const open = !!sb.gpu.open[key];
      const apps = (sb.gpu.apps && sb.gpu.apps[key]) || [];
      let detail = '';
      if (open) {
        if (sb.gpu.loading) {
          detail = '<div class="gpu-apps"><div class="gpu-app-none">' +
            t('terminal.loading', '加载中…') + '</div></div>';
        } else if (!apps.length) {
          detail = '<div class="gpu-apps"><div class="gpu-app-none">' +
            t('terminal.gpuFree', '空闲：无计算进程') + '</div></div>';
        } else {
          detail = '<div class="gpu-apps">' + apps.map(a =>
            '<div class="gpu-app" data-pid="' + esc(a.pid) + '">' +
            '<span class="ga-mem">' + esc(a.mem || '') + '</span>' +
            '<span class="ga-pid">PID ' + esc(a.pid) + '</span>' +
            '<span class="ga-name" title="' + esc(a.name) + '">' + esc(a.name) + '</span>' +
            '</div>').join('') + '</div>';
        }
      }
      return '<div class="gpu-card" data-gpu="' + esc(g.index) + '">' +
        '<div class="gpu-name">GPU ' + esc(g.index) + ' · ' + esc(g.name) + '</div>' +
        '<div class="side-bar' + (upct >= 85 ? ' danger' : upct >= 65 ? ' warn' : '') +
        '"><i style="width:' + upct + '%"></i></div>' +
        '<div class="gpu-meta">' + t('terminal.util', '利用率') + ' ' +
        Math.round(g.util || 0) + '% · ' + t('terminal.vram', '显存') + ' ' +
        Math.round(g.mem_used) + '/' + Math.round(g.mem_total) + ' MB' +
        (g.temp ? ' · ' + Math.round(g.temp) + '°C' : '') + '</div>' +
        '<button class="gpu-toggle" data-open="' + esc(g.index) + '">' +
        (open ? t('terminal.hideProcs', '收起进程') : t('terminal.showProcs', '占用进程')) +
        '</button>' + detail + '</div>';
    }).join('');

    gbox.querySelectorAll('.gpu-toggle').forEach(btn => {
      btn.onclick = () => {
        const key = String(btn.dataset.open);
        sb.gpu.open[key] = !sb.gpu.open[key];
        if (sb.gpu.open[key]) loadGpuApps();
        else renderGpus(sb.lastGpus);
      };
    });
    gbox.querySelectorAll('.gpu-app').forEach(row => {
      row.onclick = () => {
        pendingPid = row.dataset.pid;
        document.querySelector('.side-tab[data-side-tab="procs"]').click();
      };
    });
  }

  async function loadGpuApps() {
    sb.gpu.loading = true;
    renderGpus(sb.lastGpus);
    try {
      const d = await api('/api/terminal/' + HOST.id + '/gpu-processes');
      const map = {};
      (d.gpus || []).forEach(g => { map[String(g.index)] = g.apps || []; });
      sb.gpu.apps = map;
    } catch (e) {
      sb.gpu.apps = {};
      toast(e.message || t('terminal.gpuFail', 'GPU 进程采集失败'), false);
    } finally {
      sb.gpu.loading = false;
      renderGpus(sb.lastGpus);
    }
  }

  async function loadStats() {
    if (statsBusy) return;
    statsBusy = true;
    try {
      const d = await api('/api/terminal/' + HOST.id + '/stats');
      if (d.ok && d.stats) {
        renderStats(d.stats);
        let clock = '';
        const ts = d.collected_at;
        if (typeof ts === 'number') clock = new Date(ts * 1000).toTimeString().slice(0, 8);
        else if (typeof ts === 'string') {
          clock = /^[0-9]{1,10}(\.[0-9]+)?$/.test(ts)
            ? new Date(Number(ts) * 1000).toTimeString().slice(0, 8) : ts.slice(11, 19);
        }
        stTime.textContent = t('terminal.updated', '更新于') + ' ' + (clock || '—');
        if (Object.keys(sb.gpu.open).some(k => sb.gpu.open[k])) loadGpuApps();
      } else {
        stTime.textContent = d.error || t('terminal.statFail', '采集失败');
      }
    } catch (e) {
      stTime.textContent = e.message || t('terminal.statFail', '采集失败');
    } finally {
      statsBusy = false;
    }
  }
  document.getElementById('btn-stats-refresh').onclick = loadStats;
  setInterval(() => {
    if (!sb.open) return;
    if (sb.tab === 'stats') loadStats();
  }, 15000);
  // ==================== 文件模式：上传 / 下载 / 在终端打开 ====================
  const fmUploadInput = document.getElementById('fm-upload-file');
  const fmMask = document.getElementById('fm-drop-mask');
  const fmExplorer = document.getElementById('fm-explorer');

  function fmtKb(n) {
    return fmt.bytes(n);
  }

  /** 重新读取树里某个已展开目录（上传 / 删除后刷新用）；由下方文件模式实现。 */
  // 具体实现见「视图模式：命令行 / 文件查看」下的 fmReloadDir。

  async function fmUpload(files) {
    const list = Array.from(files || []);
    if (!list.length) return;
    if (READ_ONLY) { toast(t('terminal.fmReadOnly', '只读会话不能上传'), true); return; }
    const target = fmState.cwdRel || '';
    let ok = 0;
    for (const f of list) {
      const fd = new FormData();
      // 后端读的是 path（相对 ~ 的子目录）；旧侧边栏传 target_dir，目标目录一直没生效
      fd.append('path', target);
      fd.append('file', f, f.name);
      try {
        const d = await api('/api/terminal/' + HOST.id + '/upload', { method: 'POST', body: fd });
        if (!d.ok) throw new Error(d.error || t('terminal.uploadFail', '上传失败'));
        ok++;
        toast(f.name + ' → ' + fmLabel(target), false);
      } catch (e) {
        toast(f.name + '：' + (e.message || t('terminal.uploadFail', '上传失败')), true);
      }
    }
    if (ok) fmReloadDir(target);
  }

  function fmDownload(rel) {
    const tok = new URLSearchParams(location.search).get('token');
    window.open('/api/terminal/' + HOST.id + '/files/download?path=' +
      encodeURIComponent(rel) + (tok ? '&token=' + encodeURIComponent(tok) : ''));
  }

  /** 在命令行模式里 cd 到该文件所在目录（终端在文件模式下是隐藏的，切回去） */
  function fmOpenInTerminal(rel) {
    const abs = fmAbs(rel);
    const dir = abs.replace(/\/[^/]*$/, '') || '/';
    setMode('shell');
    insertCmd("cd '" + dir.replace(/'/g, "'\\''") + "'");
  }

  document.getElementById('fm-upload').onclick = () => {
    if (READ_ONLY) { toast(t('terminal.fmReadOnly', '只读会话不能上传'), true); return; }
    fmUploadInput.click();
  };
  fmUploadInput.onchange = () => { fmUpload(fmUploadInput.files); fmUploadInput.value = ''; };
  ['dragenter', 'dragover'].forEach(ev => fmExplorer.addEventListener(ev, e => {
    if (READ_ONLY) return;
    e.preventDefault();
    fmMask.classList.remove('hide');
  }));
  fmExplorer.addEventListener('dragleave', e => {
    if (!e.relatedTarget || !fmExplorer.contains(e.relatedTarget)) fmMask.classList.add('hide');
  });
  fmExplorer.addEventListener('drop', e => {
    e.preventDefault();
    fmMask.classList.add('hide');
    fmUpload(e.dataTransfer && e.dataTransfer.files);
  });

  // ==================== 进程面板 ====================
  const procList = document.getElementById('proc-list');
  const procsTime = document.getElementById('procs-time');

  function fmtTs(ts) {
    if (ts == null || ts === '') return '—';
    const n = typeof ts === 'number' ? ts
      : (/^\d+(\.\d+)?$/.test(String(ts)) ? Number(ts) : 0);
    if (!n) return String(ts).slice(0, 16);      // 远端可能直接给字符串时间，原样截断
    return fmt.short(n);
  }

  function authUrl(url) {
    const tok = new URLSearchParams(location.search).get('token');
    if (!tok) return url;
    return url + (url.indexOf('?') >= 0 ? '&' : '?') + 'token=' + encodeURIComponent(tok);
  }

  async function loadProcs() {
    procList.innerHTML = '<div class="side-empty">' + t('terminal.loading', '加载中…') + '</div>';
    try {
      const d = await api('/api/hosts/' + HOST.id + '/processes');
      if (!d.ok) throw new Error(d.error || t('terminal.procFail', '进程扫描失败'));
      renderProcs(d.processes || []);
      procsTime.textContent = t('terminal.updated', '更新于') + ' ' + fmtTs(d.scanned_at);
    } catch (e) {
      procList.innerHTML = '<div class="side-empty err">' + esc(e.message || '扫描失败') + '</div>';
      procsTime.textContent = '—';
    }
  }

  function renderProcs(items) {
    if (!items.length) {
      procList.innerHTML = '<div class="side-empty">' +
        t('terminal.noProc', '没有扫到手动运行的 Python 脚本') + '</div>';
      return;
    }
    // T13：按 PID 复用节点，刷新时只更新变化的字段，滚动与选区不丢
    renderList(procList, items, p => p.pid, (p, node) => {
      if (!node) {
        node = document.createElement('div');
        node.className = 'proc-item';
        node.innerHTML = '<div class="proc-top">' +
          '<span class="proc-pid"></span>' +
          '<span class="proc-stat"></span>' +
          '</div>' +
          '<div class="proc-script"></div>' +
          '<div class="proc-meta"><span></span>' +
          '<button class="proc-act" data-cmd="1">' + t('terminal.showCmd', '命令') + '</button>' +
          '<button class="proc-act danger" data-kill="1">' +
          t('terminal.kill', '终止') + '</button></div>' +
          '<pre class="proc-cmd hide"></pre>';
        node.querySelector('[data-cmd]').onclick = () => {
          node.querySelector('.proc-cmd').classList.toggle('hide');
        };
        node.querySelector('[data-kill]').onclick = () => killProc(node._item || p);
      }
      node._item = p;
      node.classList.toggle('hit', String(p.pid) === String(pendingPid));
      const q = s => node.querySelector(s);
      q('.proc-pid').textContent = 'PID ' + (p.pid == null ? '' : p.pid);
      q('.proc-stat').textContent = (p.cpu || '') + ' / ' + (p.mem || '');
      const script = q('.proc-script');
      script.textContent = p.script || p.command || '';
      script.title = p.command || '';
      q('.proc-meta span').textContent = p.elapsed || '';
      q('.proc-cmd').textContent = p.command || '';
      return node;
    });
  }

  async function killProc(p) {
    const ok = await confirmDanger({
      title: t('terminal.killTitle', '终止远程进程'),
      message: 'PID ' + p.pid + ' · ' + (p.script || ''),
      consequences: [
        t('terminal.killWarn1', '进程会被 kill -TERM，未保存的中间结果可能丢失'),
        t('terminal.killWarn2', '如果它正在写 run.log，日志会就此中断')
      ],
      confirmText: t('terminal.kill', '终止'),
      requireText: String(p.pid)
    });
    if (!ok) return;
    try {
      const d = await api('/api/terminal/' + HOST.id + '/processes/kill', {
        method: 'POST', body: { pid: String(p.pid), confirm: String(p.pid) }
      });
      if (!d.ok) throw new Error(d.error || '终止失败');
      toast(t('terminal.killed', '已发送终止信号') + ' PID ' + p.pid, false);
      setTimeout(loadProcs, 1200);
    } catch (e) {
      toast(e.message || t('terminal.killFail', '终止失败'), true);
    }
  }
  document.getElementById('btn-procs-refresh').onclick = loadProcs;

  // ==================== 命令片段 ====================
  const BUILTIN_CMDS = [
    { label: 'GPU 实时', cmd: 'watch -n 1 nvidia-smi' },
    { label: 'GPU 概览', cmd: 'nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total --format=csv' },
    { label: '目录大小', cmd: 'du -sh * 2>/dev/null | sort -h | tail -20' },
    { label: '磁盘空间', cmd: 'df -h . 2>/dev/null; quota -s 2>/dev/null' },
    { label: 'Conda 环境', cmd: 'conda env list' },
    { label: '当前进程', cmd: 'ps -eo pid,etime,pcpu,pmem,args --sort=-pcpu | head -20' },
    { label: '跟踪日志', cmd: 'tail -f run.log' },
    { label: '显存占用进程', cmd: 'nvidia-smi --query-compute-apps=pid,used_memory --format=csv' }
  ];

  function customCmds() {
    try { return JSON.parse(localStorage.getItem('rekit.term.cmds') || '[]'); } catch (e) { return []; }
  }
  function saveCustomCmds(list) {
    localStorage.setItem('rekit.term.cmds', JSON.stringify(list.slice(0, 40)));
  }

  let cmdsBuilt = false;
  function renderCmds() {
    // T13：内置命令是常量，只建一次；自定义命令按 label+cmd 复用节点
    const bi = document.getElementById('cmd-builtin');
    if (!cmdsBuilt) {
      renderList(bi, BUILTIN_CMDS, c => c.cmd, (c, node) => {
        if (!node) {
          node = document.createElement('button');
          node.type = 'button';
          node.className = 'cmd-item';
          node.innerHTML = '<span class="cmd-label"></span><code class="cmd-value"></code>';
        }
        node.querySelector('.cmd-label').textContent = c.label;
        node.querySelector('.cmd-value').textContent = c.cmd;
        node.onclick = () => insertCmd(c.cmd);
        return node;
      });
      cmdsBuilt = true;
    }

    const cu = document.getElementById('cmd-custom');
    const list = customCmds();
    if (!list.length) {
      cu.innerHTML = '<div class="side-empty">' +
        t('terminal.noCustomCmd', '还没有自定义命令，下面加一条') + '</div>';
      return;
    }
    renderList(cu, list, c => c.label + '\u0000' + c.cmd, (c, node) => {
      if (!node) {
        node = document.createElement('div');
        node.className = 'cmd-item custom';
        node.innerHTML = '<span class="cmd-label"></span><code class="cmd-value"></code>' +
          '<button class="cmd-del" title="删除">×</button>';
        node.onclick = ev => {
          if (ev.target.classList.contains('cmd-del')) {
            const cur = customCmds();
            const at = cur.findIndex(x => x.label === node._item.label && x.cmd === node._item.cmd);
            if (at >= 0) cur.splice(at, 1);
            saveCustomCmds(cur); renderCmds(); return;
          }
          insertCmd(node._item.cmd);
        };
      }
      node._item = c;
      node.querySelector('.cmd-label').textContent = c.label;
      node.querySelector('.cmd-value').textContent = c.cmd;
      return node;
    });
  }

  document.getElementById('btn-cmd-add').onclick = () => {
    const label = document.getElementById('cmd-new-label');
    const value = document.getElementById('cmd-new-value');
    const cmd = value.value.trim();
    if (!cmd) { toast(t('terminal.cmdEmpty', '先填命令内容'), true); return; }
    const list = customCmds();
    list.unshift({ label: label.value.trim() || cmd.slice(0, 16), cmd: cmd });
    saveCustomCmds(list);
    label.value = ''; value.value = '';
    renderCmds();
  };
  renderCmds();
  const askBox = document.getElementById('ask-result');
  const askQ = document.getElementById('ask-q');

  document.getElementById('btn-ask-clear').onclick = () => {
    askQ.value = '';
    askBox.classList.add('hide');
    askBox.innerHTML = '';
  };

  document.getElementById('btn-ask').onclick = async () => {
    const q = askQ.value.trim();
    if (!q) { toast(t('terminal.askNeedQ', '先说一下你想干什么'), true); return; }
    const btn = document.getElementById('btn-ask');
    btn.disabled = true;
    askBox.classList.remove('hide');
    askBox.innerHTML = '<div class="side-empty">' + t('terminal.askBusy', '卡卡思考中…') + '</div>';
    try {
      const d = await api('/api/terminal/' + HOST.id + '/ask-command', {
        method: 'POST',
        body: { question: q, model: window.__chatModel ? window.__chatModel() : '' }
      });
      if (!d.ok) throw new Error(d.error || '生成失败');
      renderAsk(d);
    } catch (e) {
      askBox.innerHTML = '<div class="side-empty err">' + esc(e.message || '生成失败') + '</div>';
    } finally {
      btn.disabled = false;
    }
  };

  function renderAsk(d) {
    const risk = d.risk || { level: 'none', reasons: [] };
    const lvl = risk.level || 'none';
    if (!d.command) {
      askBox.innerHTML = '<div class="ask-explain">' +
        esc(d.explanation || t('terminal.askNoCmd', '这个问题不好翻译成命令')) + '</div>';
      return;
    }
    const alts = (d.alternatives || []).map(a =>
      '<div class="ask-alt" data-cmd="' + esc(a.command) + '" data-risk="' + esc(a.risk || 'none') + '">' +
      '<code>' + esc(a.command) + '</code>' +
      (a.risk && a.risk !== 'none' ? '<span class="ask-risk ' + esc(a.risk) + '">' + esc(a.risk) + '</span>' : '') +
      '</div>').join('');
    askBox.innerHTML =
      (lvl !== 'none' ? '<div class="ask-warn ' + esc(lvl) + '">⚠ ' +
        esc((risk.reasons || []).join('；')) + '</div>' : '') +
      '<pre class="ask-cmd">' + esc(d.command) + '</pre>' +
      '<div class="ask-actions2">' +
      '<button class="btn primary sm" id="ask-insert">' + t('terminal.askInsert', '插入终端') + '</button>' +
      '<button class="btn ghost sm" id="ask-copy">' + t('terminal.askCopy', '复制') + '</button>' +
      '</div>' +
      (d.explanation ? '<div class="ask-explain">' + esc(d.explanation) + '</div>' : '') +
      (d.notes ? '<div class="ask-notes">' + esc(d.notes) + '</div>' : '') +
      (alts ? '<div class="ask-alts-title">' + t('terminal.askAlts', '备选') + '</div>' + alts : '');

    document.getElementById('ask-insert').onclick = () => guardInsert(d.command, lvl, (risk.reasons || []));
    document.getElementById('ask-copy').onclick = () => {
      navigator.clipboard.writeText(d.command).then(
        () => toast(t('terminal.copied', '已复制'), false),
        () => toast(t('terminal.copyFail', '复制失败'), true));
    };
    askBox.querySelectorAll('.ask-alt').forEach(el => {
      el.onclick = () => guardInsert(el.dataset.cmd || '', el.dataset.risk || 'none');
    });
  }

  // ==================== 实验联动 + 日志尾随（T-05 / T-06） ====================
  const expList = document.getElementById('exp-list');
  const expTime = document.getElementById('exp-time');
  const logPanel = document.getElementById('log-panel');
  const logBody = document.getElementById('log-body');
  const logTitle = document.getElementById('log-title');
  const logFlag = document.getElementById('log-flag');

  const RUN_STATE = {
    pending: t('terminal.runPending', '等待中'),
    uploading: t('terminal.runUploading', '上传中'),
    setup: t('terminal.runSetup', '准备环境'),
    running: t('terminal.runRunning', '运行中'),
    finished: t('terminal.runFinished', '已完成'),
    success: t('terminal.runOk', '成功'),
    failed: t('terminal.runFail', '失败'),
    lost: t('terminal.runLost', '已失联'),
    killed: t('terminal.runKilled', '已终止'),
    cancelled: t('terminal.runCancel', '已取消')
  };

  async function loadExperiments() {
    expList.innerHTML = '<div class="side-empty">' + t('terminal.loading', '加载中…') + '</div>';
    try {
      const d = await api('/api/terminal/' + HOST.id + '/experiments?limit=15');
      renderExps(d.experiments || [], d.runs || []);
      expTime.textContent = t('terminal.updated', '更新于') + ' ' +
        new Date().toTimeString().slice(0, 8);
    } catch (e) {
      expList.innerHTML = '<div class="side-empty err">' + esc(e.message || '读取失败') + '</div>';
    }
  }

  function renderExps(exps, runs) {
    expList.innerHTML = '';
    if (!exps.length) {
      expList.innerHTML = '<div class="side-empty">' +
        t('terminal.noExp', '这台机器上还没有实验运行记录') + '</div>';
      return;
    }
    exps.forEach((e, idx) => {
      const mine = runs.filter(r => Number(r.experiment_id) === Number(e.id));
      const box = document.createElement('div');
      box.className = 'exp-item' + (idx === 0 ? ' open' : '');
      const head = document.createElement('div');
      head.className = 'exp-head';
      head.innerHTML = '<span class="exp-title" title="' + esc(e.title) + '">' + esc(e.title) + '</span>' +
        '<a class="exp-go" href="/exp/' + esc(e.id) + '" target="_blank" rel="noopener"' +
        ' title="' + esc(t('terminal.openExp', '打开实验详情')) + '">↗</a>' +
        '<span class="exp-runs">' + esc(e.runs) + ' ' + t('terminal.runsUnit', '次') + '</span>';
      head.onclick = () => box.classList.toggle('open');
      // 链接自己跳转，别顺带把折叠一起触发
      head.querySelector('.exp-go').onclick = ev => ev.stopPropagation();
      box.appendChild(head);

      const meta = document.createElement('div');
      meta.className = 'exp-meta';
      meta.innerHTML = '<span>' +
        esc(t('status.' + String(e.status || '').toLowerCase(), e.status || '—')) +
        '</span><span class="exp-dot">·</span><span>' + fmtTs(e.last_at) + '</span>';
      box.appendChild(meta);

      const list = document.createElement('div');
      list.className = 'exp-runs-list';
      mine.forEach(r => {
        const row = document.createElement('div');
        row.className = 'run-row';
        const st = String(r.status || '').toLowerCase();
        row.innerHTML = '<span class="run-dot ' + esc(st) + '"></span>' +
          '<span class="run-id">#' + esc(r.id) + '</span>' +
          '<span class="run-state">' + esc(t('status.' + st, RUN_STATE[st] || r.status || '')) + '</span>' +
          '<span class="run-time">' + esc(fmtTs(r.started_at)) + '</span>' +
          '<button class="run-log" data-log="1">' +
          t('terminal.viewLog', '日志') + '</button>';
        row.title = r.remote_dir || '';
        row.querySelector('[data-log]').onclick = ev => { ev.stopPropagation(); openLog(r); };
        list.appendChild(row);
      });
      if (!mine.length) {
        list.innerHTML = '<div class="exp-none">' +
          t('terminal.noRun', '没有运行记录') + '</div>';
      }
      box.appendChild(list);
      expList.appendChild(box);
    });
  }
  function openLog(run) {
    sb.logs.runId = run.id;
    sb.logs.name = 'run.log';
    sb.logs.offset = 0;
    sb.logs.raw = '';
    sb.logs.paused = false;
    sb.logs.missing = false;
    logPanel.classList.remove('hide');
    logTitle.textContent = t('terminal.runLog', '运行') + ' #' + run.id + ' · run.log';
    logFlag.textContent = '';
    logBody.innerHTML = '<span class="faint">' + t('terminal.loading', '加载中…') + '</span>';
    document.getElementById('btn-log-pause').textContent = t('terminal.logPause', '暂停');
    startLogPoll();
    // 面板在侧栏底部，打开后滚到可见位置，避免被视口底边裁掉
    try { logPanel.scrollIntoView({ block: 'nearest' }); } catch (e) { /* noop */ }
  }

  function stopLogPoll() {
    // T11：可见性轮询器用 stop()，不再直接 clearInterval
    if (sb.logs.timer) { sb.logs.timer.stop(); sb.logs.timer = null; }
  }

  function startLogPoll() {
    stopLogPoll();
    if (!sb.logs.runId) return;
    sb.logs.timer = everyVisible(fetchLog, 2500);
  }

  async function fetchLog() {
    if (!sb.logs.runId || sb.logs.paused) return;
    const rid = sb.logs.runId;
    try {
      const d = await api('/api/runs/' + rid + '/log?name=' +
        encodeURIComponent(sb.logs.name) + '&offset=' + sb.logs.offset);
      if (rid !== sb.logs.runId) return;
      if (!d.ok) { logFlag.textContent = d.error || '读取失败'; return; }
      sb.logs.offset = d.offset || 0;
      if (d.text) {
        sb.logs.raw += d.text;
        if (sb.logs.raw.length > 400000) sb.logs.raw = sb.logs.raw.slice(-320000);
      }
      if (!d.exists) {
        logFlag.innerHTML = '<span class="err">' + t('terminal.logMissing', '还没有 run.log') + '</span>';
      } else {
        logFlag.textContent = fmtSize(d.size) + (sb.logs.paused ? ' · ' +
          t('terminal.logPaused', '已暂停') : '');
      }
      renderLog();
    } catch (e) {
      logFlag.innerHTML = '<span class="err">' + esc(e.message || '读取失败') + '</span>';
    }
  }

  function renderLog() {
    const kw = document.getElementById('log-kw').value.trim();
    sb.logs.kw = kw;
    const box = logBody;
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 40;
    box.innerHTML = highlightKw(sb.logs.raw || '', kw) ||
      '<span class="faint">' + t('terminal.logEmpty', '（还没有输出）') + '</span>';
    if (atBottom) box.scrollTop = box.scrollHeight;
  }

  function highlightKw(text, kw) {
    if (!kw) return esc(text);
    const low = text.toLowerCase(), k = kw.toLowerCase();
    let out = '', i = 0, guard = 0;
    while (i <= text.length && guard++ < 4000) {
      const j = low.indexOf(k, i);
      if (j < 0) { out += esc(text.slice(i)); break; }
      out += esc(text.slice(i, j)) + '<mark>' + esc(text.slice(j, j + k.length)) + '</mark>';
      i = j + k.length;
    }
    return out;
  }

  document.getElementById('btn-exp-refresh').onclick = () => {
    sb.expLoaded = true;
    loadExperiments();
  };
  document.getElementById('btn-log-pause').onclick = () => {
    sb.logs.paused = !sb.logs.paused;
    document.getElementById('btn-log-pause').textContent = sb.logs.paused
      ? t('terminal.logResume', '继续') : t('terminal.logPause', '暂停');
    if (!sb.logs.paused) fetchLog();
    else logFlag.textContent = fmtSize(sb.logs.raw.length) + ' · ' +
      t('terminal.logPaused', '已暂停');
  };
  document.getElementById('btn-log-close').onclick = () => {
    stopLogPoll();
    sb.logs.runId = 0;
    logPanel.classList.add('hide');
  };
  document.getElementById('log-kw').oninput = () => renderLog();

  // ==================== 环境快照（T-08） ====================
  const envList = document.getElementById('env-list');
  const envDiffBox = document.getElementById('env-diff');
  const envCompareBar = document.getElementById('env-compare');

  async function loadEnvSnapshots() {
    envList.innerHTML = '<div class="side-empty">' + t('terminal.loading', '加载中…') + '</div>';
    try {
      const d = await api('/api/terminal/' + HOST.id + '/env-snapshots');
      sb.env.items = d.snapshots || [];
      sb.env.compare = (sb.env.compare || []).filter(id =>
        sb.env.items.some(s => Number(s.id) === Number(id)));
      renderEnvList();
      updateEnvCompare();
    } catch (e) {
      envList.innerHTML = '<div class="side-empty err">' + esc(e.message || '读取失败') + '</div>';
    }
  }

  function renderEnvList() {
    const items = sb.env.items || [];
    if (!items.length) {
      envList.innerHTML = '<div class="side-empty">' +
        t('terminal.noEnvSnap', '还没有快照，点上面「抓取环境」') + '</div>';
      return;
    }
    envList.innerHTML = '';
    items.forEach(s => {
      const sid = Number(s.id);
      const picked = (sb.env.compare || []).some(x => Number(x) === sid);
      const pipN = s.pip_len ? '~' + Math.round(s.pip_len / 24) : '?';
      const box = document.createElement('div');
      box.className = 'env-item' + (picked ? ' picked' : '');
      box.innerHTML =
        '<div class="env-head">' +
        '<label class="env-pick" title="' + esc(t('terminal.envPick', '选中用于对比')) + '">' +
        '<input type="checkbox"' + (picked ? ' checked' : '') + '></label>' +
        '<span class="env-label" title="' + esc(s.label) + '">' + esc(s.label || ('#' + sid)) + '</span>' +
        '<span class="env-time">' + esc(fmtTs(s.created_at)) + '</span>' +
        '</div>' +
        '<div class="env-meta"><span>' + esc(s.python_version || 'python ?') + '</span>' +
        '<span>' + pipN + ' ' + t('terminal.pkgs', '个包') + '</span>' +
        (s.conda_len ? '<span>conda</span>' : '') + '</div>' +
        '<div class="env-acts">' +
        '<button class="btn ghost sm" data-detail="1">' + t('terminal.detail', '详情') + '</button>' +
        '<a class="btn ghost sm" target="_blank" data-export="requirements">requirements</a>' +
        '<a class="btn ghost sm" target="_blank" data-export="yml">env.yml</a>' +
        '<a class="btn ghost sm" target="_blank" data-export="txt">' + t('terminal.raw', '原始') + '</a>' +
        '<button class="btn ghost sm danger" data-del="1">' + t('terminal.del', '删除') + '</button>' +
        '</div>' +
        '<pre class="env-detail hide"></pre>';

      box.querySelector('.env-pick input').onchange = ev => {
        const list = sb.env.compare || [];
        if (ev.target.checked) {
          if (list.length >= 2) { ev.target.checked = false; toast(t('terminal.envMax2', '最多对比两个快照'), false); return; }
          list.push(sid);
        } else {
          const i = list.findIndex(x => Number(x) === sid);
          if (i >= 0) list.splice(i, 1);
        }
        sb.env.compare = list;
        box.classList.toggle('picked', ev.target.checked);
        updateEnvCompare();
      };
      box.querySelectorAll('[data-export]').forEach(a => {
        a.href = authUrl('/api/env-snapshots/' + sid + '/export?format=' + a.dataset.export);
      });
      box.querySelector('[data-detail]').onclick = () => toggleEnvDetail(box, sid);
      box.querySelector('[data-del]').onclick = () => deleteEnvSnapshot(sid, s.label);
      envList.appendChild(box);
    });
  }

  function updateEnvCompare() {
    const n = (sb.env.compare || []).length;
    envCompareBar.classList.toggle('hide', n === 0);
    document.getElementById('env-compare-tip').textContent = n
      ? t('terminal.envPicked', '已选') + ' ' + n + '/2'
      : '';
    document.getElementById('btn-env-diff').disabled = n !== 2;
    if (!n) envDiffBox.classList.add('hide');
  }
  async function toggleEnvDetail(box, sid) {
    const pre = box.querySelector('.env-detail');
    if (!pre.classList.contains('hide')) { pre.classList.add('hide'); return; }
    pre.classList.remove('hide');
    pre.textContent = t('terminal.loading', '加载中…');
    try {
      const d = await api('/api/env-snapshots/' + sid);
      const s = d.snapshot || {};
      const pip = (s.pip_freeze || '').split('\n').filter(Boolean);
      const lines = [
        '# ' + (s.label || '#' + sid) + '  ' + fmtTs(s.created_at),
        'Python : ' + (s.python_version || '—'),
        'CUDA   : ' + (s.cuda_info || '—'),
        'OS     : ' + (s.os_info || '—'),
        '',
        '## pip (' + pip.length + ')',
        pip.slice(0, 60).join('\n'),
        pip.length > 60 ? '… ' + t('terminal.moreLines', '只显示前 60 行，完整内容请导出') : ''
      ].filter(x => x !== null && x !== undefined);
      pre.textContent = lines.join('\n').replace(/\n{2,}/g, '\n\n');
    } catch (e) {
      pre.textContent = e.message || '读取失败';
    }
  }

  async function deleteEnvSnapshot(sid, label) {
    const ok = await confirmDanger({
      title: t('terminal.envDelTitle', '删除环境快照'),
      message: '#' + sid + ' ' + (label || ''),
      consequences: [t('terminal.envDelWarn', '快照入库的依赖清单会被删除，不影响远端环境')],
      confirmText: t('terminal.del', '删除')
    });
    if (!ok) return;
    try {
      await api('/api/env-snapshots/' + sid, { method: 'DELETE' });
      toast(t('terminal.deleted', '已删除'), false);
      sb.env.compare = (sb.env.compare || []).filter(x => Number(x) !== Number(sid));
      loadEnvSnapshots();
    } catch (e) {
      toast(e.message || '删除失败', true);
    }
  }

  document.getElementById('btn-env-snap').onclick = async () => {
    const btn = document.getElementById('btn-env-snap');
    const label = document.getElementById('env-label').value.trim();
    btn.disabled = true;
    btn.textContent = t('terminal.envSnapping', '采集中…');
    try {
      const d = await api('/api/terminal/' + HOST.id + '/env-snapshot', {
        method: 'POST', body: { label: label }
      });
      if (!d.ok) throw new Error(d.error || '采集失败');
      toast(t('terminal.envSnapOk', '环境已快照') + ' · ' + (d.packages || 0) + ' ' +
        t('terminal.pkgs', '个包'), false);
      document.getElementById('env-label').value = '';
      sb.envLoaded = true;
      loadEnvSnapshots();
    } catch (e) {
      toast(e.message || '采集失败', true);
    } finally {
      btn.disabled = false;
      btn.textContent = t('terminal.envSnap', '抓取环境');
    }
  };

  document.getElementById('btn-env-cancel').onclick = () => {
    sb.env.compare = [];
    envDiffBox.classList.add('hide');
    renderEnvList();
    updateEnvCompare();
  };

  document.getElementById('btn-env-diff').onclick = async () => {
    const [a, b] = sb.env.compare || [];
    if (!a || !b) return;
    envDiffBox.classList.remove('hide');
    envDiffBox.innerHTML = '<div class="side-empty">' + t('terminal.loading', '加载中…') + '</div>';
    try {
      const d = await api('/api/env-snapshots/diff?a=' + a + '&b=' + b);
      if (!d.ok) throw new Error(d.error || '对比失败');
      const sec = (title, rows, cls) => rows.length
        ? '<div class="diff-sec ' + cls + '"><div class="diff-title">' + title +
        ' (' + rows.length + ')</div>' + rows.map(r => '<div class="diff-row">' + esc(r) + '</div>').join('') +
        '</div>' : '';
      envDiffBox.innerHTML =
        '<div class="diff-head">#' + a + ' → #' + b + '</div>' +
        (sec('+' + t('terminal.diffAdded', ' 新增'), d.added || [], 'add') +
          sec('−' + t('terminal.diffRemoved', ' 移除'), d.removed || [], 'del') +
          sec('±' + t('terminal.diffChanged', ' 版本变化'),
            (d.changed || []).map(c => c.name + ' ' + c.from + ' → ' + c.to), 'chg') ||
          '<div class="side-empty">' + t('terminal.diffSame', '依赖没有差异') + '</div>');
    } catch (e) {
      envDiffBox.innerHTML = '<div class="side-empty err">' + esc(e.message || '对比失败') + '</div>';
    }
  };

  // ==================== 端口转发（T-10） ====================
  const fwdList = document.getElementById('fwd-list');
  const fwdRemoteEl = document.getElementById('fwd-remote');
  const fwdKnownEl = document.getElementById('fwd-known');
  const fwdChipsEl = document.getElementById('fwd-chips');
  const isEn = () => !!(window.I18n && I18n.lang === 'en');

  // 常见远端服务端口：输入端口后自动识别服务名；chips 可一键填入
  const FWD_SERVICES = [
    { port: 6006, name: 'TensorBoard', proto: 'http',
      zh: 'tensorboard --logdir runs', en: 'tensorboard --logdir runs' },
    { port: 8888, name: 'Jupyter / JupyterLab', proto: 'http',
      zh: '若 / 返回 404，路径通常是 /jupyter/', en: 'if / is 404, path is usually /jupyter/' },
    { port: 8501, name: 'Streamlit', proto: 'http',
      zh: 'streamlit run app.py', en: 'streamlit run app.py' },
    { port: 7860, name: 'Gradio / SD WebUI', proto: 'http',
      zh: 'gradio launch / webui.py', en: 'gradio launch / webui.py' },
    { port: 8000, name: 'FastAPI / vLLM', proto: 'http',
      zh: 'uvicorn、vLLM 的 OpenAI 兼容接口在 /v1', en: 'uvicorn; vLLM OpenAI API at /v1' },
    { port: 5000, name: 'Flask / MLflow', proto: 'http',
      zh: 'flask run 默认端口', en: 'flask run default port' },
    { port: 8080, name: '通用 HTTP / 代理', proto: 'http',
      zh: '备用 Web 端口、HTTPS 代理', en: 'alt web port / https proxy' },
    { port: 3000, name: 'Grafana / Node', proto: 'http',
      zh: 'Grafana 面板、Node 前端', en: 'Grafana, Node frontends' },
    { port: 9090, name: 'Prometheus', proto: 'http',
      zh: '指标查询界面', en: 'metrics / query UI' },
    { port: 8265, name: 'Ray Dashboard', proto: 'http',
      zh: 'ray start --dashboard-host=0.0.0.0', en: 'ray start --dashboard-host=0.0.0.0' },
    { port: 5601, name: 'Kibana', proto: 'http',
      zh: 'ELK 可视化', en: 'ELK visualization' },
    { port: 4040, name: 'Spark UI', proto: 'http',
      zh: 'Spark 作业监控', en: 'Spark job monitoring' },
    { port: 9001, name: 'MinIO Console', proto: 'http',
      zh: '对象存储控制台（9000 是 API）', en: 'object storage console (9000 = API)' },
    { port: 1234, name: 'LM Studio', proto: 'http',
      zh: '本地模型 OpenAI 兼容接口', en: 'local OpenAI-compatible API' },
    { port: 11434, name: 'Ollama', proto: 'http',
      zh: '接口路径 /api/generate', en: 'endpoint /api/generate' },
    { port: 22, name: 'SSH', proto: 'tcp',
      zh: '非 HTTP，需 SSH 客户端', en: 'not HTTP, needs an SSH client' },
    { port: 6379, name: 'Redis', proto: 'tcp',
      zh: '非 HTTP，需 redis-cli', en: 'not HTTP, needs redis-cli' },
    { port: 3306, name: 'MySQL', proto: 'tcp',
      zh: '非 HTTP，需数据库客户端', en: 'not HTTP, needs a DB client' },
    { port: 5432, name: 'PostgreSQL', proto: 'tcp',
      zh: '非 HTTP，需数据库客户端', en: 'not HTTP, needs a DB client' },
    { port: 27017, name: 'MongoDB', proto: 'tcp',
      zh: '非 HTTP，需数据库客户端', en: 'not HTTP, needs a DB client' }
  ];
  const fwdSvcOf = p => FWD_SERVICES.find(x => x.port === Number(p)) || null;
  const fwdNote = s => (isEn() ? s.en : s.zh) || '';

  function renderFwdChips() {
    fwdChipsEl.innerHTML = '';
    FWD_SERVICES.forEach(s => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'fwd-chip' + (s.proto === 'http' ? '' : ' tcp');
      b.title = s.name + ' · ' + fwdNote(s);
      b.innerHTML = '<b>' + s.port + '</b>' + esc(s.name);
      b.onclick = () => {
        fwdRemoteEl.value = s.port;
        updateFwdKnown();
        fwdRemoteEl.focus();
      };
      fwdChipsEl.appendChild(b);
    });
  }

  function updateFwdKnown() {
    const s = fwdSvcOf(fwdRemoteEl.value);
    if (!s) {
      fwdKnownEl.classList.add('hide');
      fwdKnownEl.innerHTML = '';
      return;
    }
    fwdKnownEl.classList.remove('hide');
    fwdKnownEl.innerHTML =
      '<span class="fwd-known-label">' + t('terminal.fwdKnownAs', '识别为') + '</span>' +
      '<span class="fwd-svc">' + esc(s.name) + '</span>' +
      '<span class="fwd-proto' + (s.proto === 'http' ? '' : ' tcp') + '">' +
      s.proto.toUpperCase() + '</span>' +
      (fwdNote(s) ? '<span class="fwd-known-note">' + esc(fwdNote(s)) + '</span>' : '');
  }
  renderFwdChips();
  fwdRemoteEl.addEventListener('input', updateFwdKnown);
  fwdRemoteEl.addEventListener('keydown', ev => {
    if (ev.key === 'Enter') document.getElementById('btn-fwd-add').click();
  });

  async function loadForwards() {
    fwdList.innerHTML = '<div class="side-empty">' + t('terminal.loading', '加载中…') + '</div>';
    try {
      const d = await api('/api/terminal/' + HOST.id + '/forwards');
      renderForwards(d.items || []);
    } catch (e) {
      fwdList.innerHTML = '<div class="side-empty err">' + esc(e.message || '读取失败') + '</div>';
    }
  }

  function renderForwards(items) {
    if (!items.length) {
      fwdList.innerHTML = '<div class="side-empty">' +
        t('terminal.noFwd', '还没有转发规则') + '</div>';
      return;
    }
    fwdList.innerHTML = '';
    items.forEach(f => {
      const row = document.createElement('div');
      row.className = 'fwd-item';
      const svc = fwdSvcOf(f.remote_port);
      // 链接里可能带路径与 token，展示只显示 host:port + 路径，避免把票据露出来
      const shown = String(f.url || '').replace(/^https?:\/\//, '').split('?')[0];
      const hostPort = shown.split('/')[0];
      const pathPart = shown.slice(hostPort.length);
      const svcName = svc ? svc.name : (f.service || '');
      const proto = svc ? svc.proto : '';
      row.innerHTML = '<div class="fwd-line">' +
        '<a class="fwd-url" href="' + esc(f.url) + '" target="_blank" rel="noopener"' +
        ' title="' + esc(f.url.replace(/\?.*$/, '')) + '">' +
        esc(hostPort) + (pathPart ? '<span class="fwd-path">' + esc(pathPart) + '</span>' : '') +
        '</a>' +
        '<span class="fwd-arrow">→</span>' +
        '<span class="fwd-remote">' + esc(f.remote_host) + ':' + esc(f.remote_port) + '</span>' +
        (svcName ? '<span class="fwd-svc" title="' + esc(svc ? fwdNote(svc) : '') + '">' +
          esc(svcName) + '</span>' : '') +
        (proto ? '<span class="fwd-proto' + (proto === 'http' ? '' : ' tcp') + '">' +
          proto.toUpperCase() + '</span>' : '') +
        (f.has_token ? '<span class="fwd-token">token</span>' : '') +
        '</div>' +
        (svc && fwdNote(svc) && (!f.probed || (f.path || '/') === '/')
          ? '<div class="fwd-hint">' + esc(fwdNote(svc)) + '</div>' : '') +
        '<div class="fwd-meta"><span>' + t('terminal.fwdConns', '连接') + ' ' +
        esc(f.connections || 0) + '</span><span>' + esc(fmtTs(f.created_at)) + '</span>' +
        (f.error ? '<span class="err">' + esc(f.error) + '</span>' : '') + '</div>' +
        '<div class="fwd-acts">' +
        (!f.probed ? '<button class="btn ghost sm" data-probe="1">' +
          t('terminal.fwdProbe', '识别路径') + '</button>' : '') +
        '<button class="btn ghost sm danger" data-stop="1">' +
        t('terminal.fwdStop', '停止') + '</button></div>';
      row.querySelector('[data-stop]').onclick = () => stopForward(f);
      const probeBtn = row.querySelector('[data-probe]');
      if (probeBtn) probeBtn.onclick = () => probeForward(f, probeBtn);
      fwdList.appendChild(row);
    });
  }

  async function probeForward(f, btn) {
    if (btn) btn.disabled = true;
    try {
      const d = await api('/api/terminal/' + HOST.id + '/forwards/' + f.id + '/probe',
        { method: 'POST', body: {} });
      if (!d.ok) throw new Error(d.error || '识别失败');
      const it = d.item || {};
      if (it.probed) {
        toast(t('terminal.fwdProbeOk', '已识别服务路径') + ' ' + it.path, false);
      } else {
        toast(t('terminal.fwdProbeFailed', '未识别到服务路径，确认服务已在远端启动'), true);
      }
      renderForwards((await api('/api/terminal/' + HOST.id + '/forwards')).items || []);
    } catch (e) {
      toast(e.message || '识别失败', true);
      if (btn) btn.disabled = false;
    }
  }

  async function stopForward(f) {
    try {
      const d = await api('/api/terminal/' + HOST.id + '/forwards/' + f.id, { method: 'DELETE' });
      if (!d.ok) throw new Error(d.error || '停止失败');
      toast(t('terminal.fwdStopped', '已停止转发'), false);
      loadForwards();
    } catch (e) {
      toast(e.message || '停止失败', true);
    }
  }

  document.getElementById('btn-fwd-add').onclick = async () => {
    const rp = parseInt(document.getElementById('fwd-remote').value, 10);
    const lp = parseInt(document.getElementById('fwd-local').value, 10) || 0;
    if (!rp || rp < 1 || rp > 65535) {
      toast(t('terminal.fwdPortErr', '远程端口需在 1-65535 之间'), true);
      return;
    }
    const btn = document.getElementById('btn-fwd-add');
    btn.disabled = true;
    try {
      const d = await api('/api/terminal/' + HOST.id + '/forwards', {
        method: 'POST', body: { remote_port: rp, local_port: lp }
      });
      if (!d.ok) throw new Error(d.error || '转发失败');
      const svc = fwdSvcOf(rp);
      toast(t('terminal.fwdOk', '已开始转发') + ' ' + d.item.url +
        (svc ? ' · ' + svc.name : ''), false);
      document.getElementById('fwd-remote').value = '';
      document.getElementById('fwd-local').value = '';
      updateFwdKnown();
      renderForwards((await api('/api/terminal/' + HOST.id + '/forwards')).items || []);
    } catch (e) {
      toast(e.message || '转发失败', true);
    } finally {
      btn.disabled = false;
    }
  };

  // ==================== 会话录制检索（T-12） ====================
  const recList = document.getElementById('rec-list');
  const recQ = document.getElementById('rec-q');

  async function loadRecordings() {
    recList.innerHTML = '<div class="side-empty">' + t('terminal.loading', '加载中…') + '</div>';
    try {
      const d = await api('/api/terminal/recordings?host_id=' + HOST.id +
        '&q=' + encodeURIComponent(recQ.value.trim()));
      renderRecordings(d.items || [], d.q || '');
    } catch (e) {
      recList.innerHTML = '<div class="side-empty err">' + esc(e.message || '读取失败') + '</div>';
    }
  }

  function renderRecordings(items, q) {
    if (!items.length) {
      recList.innerHTML = '<div class="side-empty">' + (q
        ? t('terminal.recNoHit', '没有匹配的录制内容')
        : t('terminal.noRec', '还没有录制，点上方「录制」开始')) + '</div>';
      return;
    }
    recList.innerHTML = '';
    items.forEach(rec => {
      const row = document.createElement('div');
      row.className = 'rec-item';
      const hits = (rec.matches || []).map(m =>
        '<div class="rec-hit"><span class="rec-ln">' + esc(m.line) + '</span>' +
        esc(m.text) + '</div>').join('');
      row.innerHTML =
        '<div class="rec-head">' +
        '<span class="rec-title" title="' + esc(rec.title) + '">' +
        esc(rec.title || ('#' + rec.id)) + '</span>' +
        (rec.read_only ? '<span class="badge warn">RO</span>' : '') +
        '</div>' +
        '<div class="rec-meta"><span>' + esc(fmtTs(rec.started_at || rec.ended_at)) + '</span>' +
        '<span>' + fmtSize(rec.bytes) + '</span>' +
        (rec.hits ? '<span class="rec-hits">' + rec.hits + ' ' +
          t('terminal.recHits', '处命中') + '</span>' : '') + '</div>' +
        (hits ? '<div class="rec-matches">' + hits + '</div>' : '') +
        '<div class="rec-acts">' +
        '<button class="btn ghost sm" data-view="1">' + t('terminal.view', '查看') + '</button>' +
        '<a class="btn ghost sm" target="_blank" href="' +
        authUrl('/api/terminal/recordings/' + rec.id + '/download') + '">' +
        t('terminal.download', '下载') + '</a>' +
        '<button class="btn ghost sm danger" data-del="1">' + t('terminal.del', '删除') + '</button>' +
        '</div>' +
        '<pre class="rec-body hide"></pre>';
      row.querySelector('[data-view]').onclick = () => viewRecording(row, rec, q);
      row.querySelector('[data-del]').onclick = () => deleteRecording(rec);
      recList.appendChild(row);
    });
  }

  async function viewRecording(row, rec, q) {
    const pre = row.querySelector('.rec-body');
    if (!pre.classList.contains('hide')) { pre.classList.add('hide'); return; }
    pre.classList.remove('hide');
    pre.textContent = t('terminal.loading', '加载中…');
    try {
      const url = '/api/terminal/recordings/' + rec.id + '/text' + (q ? '?q=' + encodeURIComponent(q) : '');
      const d = await api(url);
      if (q) {
        const hits = d.hits || [];
        pre.textContent = hits.length
          ? hits.map(h => h.line + '  ' + h.text).join('\n') +
            (d.total > hits.length ? '\n… ' + t('terminal.recMoreHits', '命中太多，只显示前 200 条') : '')
          : t('terminal.recNoHit', '没有匹配的录制内容');
      } else {
        pre.textContent = (d.text || '') || t('terminal.recEmpty', '（录制为空）');
      }
    } catch (e) {
      pre.textContent = e.message || '读取失败';
    }
  }

  async function deleteRecording(rec) {
    const ok = await confirmDanger({
      title: t('terminal.recDelTitle', '删除录制'),
      message: rec.title || ('#' + rec.id),
      consequences: [t('terminal.recDelWarn', '录制文件与索引会一起删除，无法恢复')],
      confirmText: t('terminal.del', '删除')
    });
    if (!ok) return;
    try {
      await api('/api/terminal/recordings/' + rec.id, { method: 'DELETE' });
      toast(t('terminal.deleted', '已删除'), false);
      loadRecordings();
    } catch (e) {
      toast(e.message || '删除失败', true);
    }
  }

  document.getElementById('btn-rec-search').onclick = loadRecordings;
  recQ.onkeydown = ev => { if (ev.key === 'Enter') { ev.preventDefault(); loadRecordings(); } };

  // ==================== 视图模式：命令行 / 文件查看 ====================
  const fmState = {
    mode: localStorage.getItem('rekit.term.mode') === 'files' ? 'files' : 'shell',
    home: '', cwdRel: '', file: null, busy: false, loaded: false,
    // 文件操作开关：关闭时只能下载 / 上传 / 在终端打开目录，删除和编辑要显式开启
    allowWrite: false, editing: false,
    // 资源管理器：默认隐藏点文件（参考 Fun Harness），点眼睛后再显示
    showHidden: localStorage.getItem('rekit.term.showHidden') === '1',
    wrap: localStorage.getItem('rekit.term.wrap') !== '0',
    expanded: new Set(),
    query: '', searchSeq: 0, searchTimer: null, searchBusy: false,
    openSeq: 0, loadingMore: false, view: 'preview',
    lastRel: '', lastName: '', pendingReveal: '', imgZoom: 'fit'
  };
  const fmBox = document.getElementById('term-files');
  const fmTree = document.getElementById('fm-tree');
  const fmCrumb = document.getElementById('fm-crumb');
  const fmFileName = document.getElementById('fm-file-name');
  const fmMeta = document.getElementById('fm-file-meta');
  const fmBody = document.getElementById('fm-view-body');
  const fmLog = document.getElementById('fm-kaka-log');
  const fmInput = document.getElementById('fm-kaka-input');
  const fmSend = document.getElementById('fm-kaka-send');
  const fmRwBtn = document.getElementById('fm-rw');
  const fmEditBtn = document.getElementById('fm-edit');
  const fmEditorWrap = document.getElementById('fm-editor-wrap');
  const fmEditor = document.getElementById('fm-editor');
  const fmEditSave = document.getElementById('fm-edit-save');
  const fmHiddenBtn = document.getElementById('fm-hidden-toggle');
  const fmSearchInput = document.getElementById('fm-search-input');
  const fmSearchClear = document.getElementById('fm-search-clear');
  const fmSearchSpin = document.getElementById('fm-search-spin');
  const fmSearchStatus = document.getElementById('fm-search-status');
  const fmWrapBtn = document.getElementById('fm-wrap');
  const fmViewToggleBtn = document.getElementById('fm-view-toggle');
  const fmDownloadBtn = document.getElementById('fm-download');
  const fmLoadMoreBtn = document.getElementById('fm-load-more');
  const fmResizer = document.getElementById('fm-resizer');

  const fmLabel = rel => (rel ? '~/' + rel : '~');
  const fmJoin = (base, name) => (base ? base.replace(/\/+$/, '') + '/' + name : name);
  const fmAbs = rel => {
    const base = String(fmState.home || '').replace(/\/+$/, '');
    if (!rel) return base || '~';
    return base ? base + '/' + rel : rel;
  };
  const fmDir = rel => String(rel || '').split('/').slice(0, -1).join('/');
  const fmBase = rel => String(rel || '').split('/').pop() || '';

  // 路径标签：目录弱化、最后一段突出；过长时从左侧裁掉目录，保留文件名。
  function fmSetPathLabel(el, rel) {
    el.innerHTML = '';
    const head = document.createElement('span');
    head.className = 'fm-path-head';
    const last = document.createElement('span');
    last.className = 'fm-path-last';
    if (!rel) {
      last.textContent = '~';
    } else {
      const segs = String(rel).split('/').filter(Boolean);
      const name = segs.pop();
      head.textContent = segs.length ? '~/' + segs.join('/') + '/' : '~/';
      last.textContent = name;
    }
    el.appendChild(head);
    el.appendChild(last);
    el.title = rel ? fmAbs(rel) : (fmState.home || '~');
  }

  function fmSetCrumb(rel) {
    fmSetPathLabel(fmCrumb, rel || '');
  }

  function fmSetNoFileHeader() {
    fmFileName.innerHTML = '';
    const sp = document.createElement('span');
    sp.className = 'fm-title-empty';
    sp.textContent = t('terminal.fmNoFile', '未选择文件');
    fmFileName.appendChild(sp);
    fmFileName.title = '';
  }

  const FM_EXT_LANG = {
    py: 'Python', pyw: 'Python', ipynb: 'Jupyter',
    js: 'JavaScript', mjs: 'JavaScript', cjs: 'JavaScript', jsx: 'JavaScript',
    ts: 'TypeScript', tsx: 'TypeScript', vue: 'Vue', svelte: 'Svelte',
    json: 'JSON', jsonl: 'JSON Lines', geojson: 'GeoJSON',
    md: 'Markdown', markdown: 'Markdown', rst: 'reStructuredText',
    yaml: 'YAML', yml: 'YAML', toml: 'TOML', ini: 'INI', cfg: 'Config', conf: 'Config',
    sh: 'Shell', bash: 'Shell', zsh: 'Shell', fish: 'Shell',
    txt: 'Text', log: 'Log', out: 'Log', err: 'Log',
    csv: 'CSV', tsv: 'TSV',
    html: 'HTML', htm: 'HTML', xhtml: 'HTML', xml: 'XML', svg: 'SVG',
    css: 'CSS', scss: 'SCSS', less: 'Less', sql: 'SQL',
    c: 'C', h: 'C', cc: 'C++', cpp: 'C++', cxx: 'C++', hpp: 'C++', hh: 'C++',
    java: 'Java', kt: 'Kotlin', kts: 'Kotlin', scala: 'Scala', go: 'Go', rs: 'Rust',
    rb: 'Ruby', php: 'PHP', swift: 'Swift', m: 'MATLAB', mm: 'Objective-C',
    r: 'R', jl: 'Julia', lua: 'Lua', pl: 'Perl', dart: 'Dart',
    tex: 'LaTeX', bib: 'BibTeX',
    proto: 'Protobuf', graphql: 'GraphQL', dockerfile: 'Dockerfile', makefile: 'Makefile',
  };
  const FM_EXT_KEY = {
    py: 'python', pyw: 'python', js: 'js', mjs: 'js', cjs: 'js', jsx: 'js', ts: 'js', tsx: 'js',
    json: 'json', jsonl: 'json', geojson: 'json',
    yaml: 'yaml', yml: 'yaml', toml: 'toml', ini: 'ini', cfg: 'ini', conf: 'ini',
    sh: 'sh', bash: 'sh', zsh: 'sh', fish: 'sh',
    html: 'html', htm: 'html', xhtml: 'html', xml: 'xml', svg: 'xml',
    css: 'css', scss: 'css', less: 'css',
    md: 'markdown', markdown: 'markdown', csv: 'csv', tsv: 'csv', sql: 'sql',
    c: 'c', h: 'c', cc: 'c', cpp: 'c', cxx: 'c', hpp: 'c', hh: 'c',
    java: 'java', kt: 'java', kts: 'java', go: 'go', rs: 'rust', r: 'r',
    dockerfile: 'dockerfile', makefile: 'makefile',
  };

  function fmExt(name) {
    const base = String(name || '').toLowerCase();
    if (base === 'dockerfile') return 'dockerfile';
    if (base === 'makefile' || base === 'gnumakefile') return 'makefile';
    const i = base.lastIndexOf('.');
    return i < 0 ? '' : base.slice(i + 1);
  }
  function fmLangKey(name) {
    const base = String(name || '').toLowerCase();
    if (base === 'dockerfile') return 'dockerfile';
    if (base === 'makefile' || base === 'gnumakefile') return 'makefile';
    if (['.bashrc', '.bash_profile', '.zshrc', '.profile', '.bash_aliases'].indexOf(base) >= 0) return 'sh';
    return FM_EXT_KEY[fmExt(name)] || 'plain';
  }
  function fmLangLabel(name) {
    const base = String(name || '').toLowerCase();
    if (base === 'dockerfile') return 'Dockerfile';
    if (base === 'makefile' || base === 'gnumakefile') return 'Makefile';
    if (['.bashrc', '.bash_profile', '.zshrc', '.profile', '.bash_aliases'].indexOf(base) >= 0) return 'Shell';
    const ext = fmExt(name);
    if (FM_EXT_LANG[ext]) return FM_EXT_LANG[ext];
    if (!ext) return t('terminal.fmPlainText', '纯文本');
    return ext.toUpperCase();
  }
  function fmViewKind(file) {
    if (!file) return '';
    if (file.kind === 'image') return 'image';
    if (file.kind === 'pdf') return 'pdf';
    if (file.kind === 'binary') return 'binary';
    const ext = fmExt(file.name);
    if (ext === 'md' || ext === 'markdown') return 'markdown';
    if (ext === 'csv' || ext === 'tsv') return 'table';
    if (ext === 'json' || ext === 'geojson') return 'json';
    return 'code';
  }

  const FM_SVG_FOLDER = '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M1.8 4.2c0-.65.52-1.2 1.2-1.2h3.05c.36 0 .7.16.94.44l.76.9h5.25c.68 0 1.2.55 1.2 1.2v6.24c0 .66-.52 1.2-1.2 1.2H3c-.68 0-1.2-.54-1.2-1.2V4.2Z" fill="currentColor"/></svg>';
  const FM_SVG_FILE = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M4 1.8h5.2L12.5 5v9.2H4V1.8Z" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/><path d="M9 1.9V5.3h3.3" fill="none" stroke="currentColor" stroke-width="1.25" stroke-linejoin="round"/></svg>';
  const FM_SVG_CHEVRON = '<svg viewBox="0 0 12 12" width="9" height="9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m4.2 2.5 3.5 3.5-3.5 3.5"/></svg>';
  function fmIconClass(name) {
    const ext = fmExt(name);
    if (['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'ico', 'svg'].indexOf(ext) >= 0) return 'ft-img';
    if (['csv', 'tsv', 'json', 'jsonl', 'geojson', 'yaml', 'yml', 'toml', 'ini'].indexOf(ext) >= 0) return 'ft-data';
    if (['py', 'pyw', 'ipynb', 'js', 'mjs', 'cjs', 'jsx', 'ts', 'tsx', 'sh', 'bash', 'zsh', 'c', 'h', 'cc', 'cpp', 'hpp', 'java', 'kt', 'go', 'rs', 'rb', 'php', 'sql', 'r', 'lua', 'swift'].indexOf(ext) >= 0) return 'ft-code';
    if (['md', 'markdown', 'txt', 'log', 'rst', 'tex', 'bib'].indexOf(ext) >= 0) return 'ft-doc';
    if (['pdf', 'zip', 'gz', 'tar', 'tgz', 'xz', 'bz2', 'pt', 'pth', 'ckpt', 'bin', 'npy', 'npz', 'pkl'].indexOf(ext) >= 0) return 'ft-bin';
    return 'ft-other';
  }
  function fmEntryIcon(ent) {
    if (ent.dir) return '<span class="fm-entry-ico fm-folder-ico">' + FM_SVG_FOLDER + '</span>';
    return '<span class="fm-entry-ico fm-file-ico ' + fmIconClass(ent.name) + '">' + FM_SVG_FILE + '</span>';
  }

  function setMode(m, silent) {
    fmState.mode = m === 'files' ? 'files' : 'shell';
    localStorage.setItem('rekit.term.mode', fmState.mode);
    page.classList.toggle('files-mode', fmState.mode === 'files');
    document.body.classList.toggle('term-files-mode', fmState.mode === 'files');
    fmBox.classList.toggle('hide', fmState.mode !== 'files');
    document.querySelectorAll('#mode-switch .mode-btn').forEach(b => {
      const on = b.dataset.mode === fmState.mode;
      b.classList.toggle('on', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    if (fmState.mode === 'files') {
      if (!fmState.loaded) { fmState.loaded = true; fmLoadRoot(); }
      // 任务历史第一次进文件模式时加载；之后由轮询与「刷新」按钮维护
      if (!ag.loaded) { ag.loaded = true; agLoadTasks(); }
      agSyncCwd();
      agStartPoll();
    } else {
      agStopPoll();
      if (!silent) {
        const s = active();
        if (s) requestAnimationFrame(() => { try { s.fit.fit(); } catch (e) { } s.term.focus(); });
      }
    }
  }

  /** 按开关状态刷新界面：锁图标、编辑按钮、每行的删除按钮。 */
  function fmApplyWriteUI() {
    const on = !!fmState.allowWrite;
    fmRwBtn.classList.toggle('on', on);
    fmRwBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    fmRwBtn.textContent = on ? '🔓' : '🔒';
    fmRwBtn.title = on ? t('terminal.fmRwOn', '文件操作已开启：可删除、编辑文件')
      : t('terminal.fmRwOff', '文件操作已关闭：只能下载、上传、在终端打开目录');
    fmTree.querySelectorAll('.fm-row').forEach(row => {
      const acts = row.querySelector('.fm-acts');
      if (!acts) return;
      const old = acts.querySelector('[data-act="del"]');
      if (on && !old) {
        const isDir = row.classList.contains('dir');
        const del = document.createElement('button');
        del.type = 'button'; del.className = 'fm-act danger';
        del.dataset.act = 'del';
        del.dataset.dir = isDir ? '1' : '0';
        del.title = isDir ? t('terminal.fmDeleteDir', '删除目录（含全部内容）')
          : t('terminal.fmDelete', '删除');
        del.textContent = '✕';
        acts.appendChild(del);
      } else if (!on && old) {
        old.remove();
      }
    });
    fmSyncViewControls();
  }

  async function fmSetWrite(allow) {
    if (READ_ONLY) {
      toast(t('terminal.fmRwReadOnly', '只读会话不能开启文件操作'), true);
      return;
    }
    const d = await api('/api/terminal/' + HOST.id + '/file-ops', {
      method: 'POST', body: { allow: !!allow }
    });
    if (!d.ok) { toast(d.error || t('terminal.fmFail', '请求失败'), true); return; }
    fmState.allowWrite = !!d.allow;
    if (!fmState.allowWrite) fmEndEdit();
    fmApplyWriteUI();
    toast(fmState.allowWrite
      ? t('terminal.fmRwOnToast', '已开启：可删除、编辑文件')
      : t('terminal.fmRwOffToast', '已关闭：仅可下载、上传、在终端打开目录'), false);
  }

  async function fmDelete(rel, name, isDir) {
    if (!fmState.allowWrite) {
      toast(t('terminal.fmRwNeedOn', '先开启文件操作（左侧的锁）'), true);
      return;
    }
    if (isDir) {
      // 目录是递归删除，问两次：第一次确认对象，第二次确认后果
      if (!window.confirm(t('terminal.fmDelDirConfirm', '确定删除目录 ') + name + ' 及其全部内容？')) return;
      if (!window.confirm(t('terminal.fmDelDirConfirm2',
        '再确认一次：' + name + ' 里的所有文件都会被永久删除，无法恢复。继续？'))) return;
    } else if (!window.confirm(t('terminal.fmDeleteConfirm', '确定删除 ') + name + ' ？此操作不可撤销')) {
      return;
    }
    const q = '/files?path=' + encodeURIComponent(rel) + (isDir ? '&recursive=1' : '');
    const d = await api('/api/terminal/' + HOST.id + q, { method: 'DELETE' });
    if (!d.ok) { toast(d.error || t('terminal.fmDeleteFail', '删除失败'), true); return; }
    // 正在查看的文件被删（或被删目录里的文件）时清空预览，避免还留着已不存在的内容
    if (fmState.file && (fmState.file.rel === rel || (isDir && fmState.file.rel.startsWith(rel + '/')))) {
      fmClearFile();
    }
    if (isDir) {
      Array.from(fmState.expanded).forEach(x => {
        if (x === rel || x.startsWith(rel + '/')) fmState.expanded.delete(x);
      });
      if (fmState.cwdRel === rel || fmState.cwdRel.startsWith(rel + '/')) {
        fmState.cwdRel = fmDir(rel);
        fmSetCrumb(fmState.cwdRel);
        agSyncCwd();
      }
    }
    toast(t('terminal.fmDeleted', '已删除'), false);
    fmReloadDir(fmDir(rel));
  }

  function fmResetBody() {
    fmBody.className = 'fm-view-body';
    fmBody.innerHTML = '';
    fmBody.setAttribute('data-i18n-raw', '');
    fmBody.style.removeProperty('--fm-scroll-top');
  }
  function fmShowEmptyHint(text) {
    fmResetBody();
    fmBody.classList.add('fm-view-empty');
    fmBody.textContent = text || t('terminal.fmHint', '从左侧选择一个文件查看内容');
  }
  function fmShowLoading() {
    fmResetBody();
    fmBody.classList.add('fm-view-state');
    fmBody.innerHTML = '<div class="fm-state fm-state-loading"><span class="fm-spinner" aria-hidden="true"></span><span>' +
      esc(t('terminal.fmLoading', '正在读取…')) + '</span></div>';
  }
  function fmShowError(msg) {
    fmResetBody();
    fmBody.classList.add('fm-view-state');
    fmBody.innerHTML = '<div class="fm-state fm-state-err"><div class="fm-state-mark" aria-hidden="true">!</div><b>' +
      esc(t('terminal.fmLoadFail', '读取失败')) + '</b><p>' + esc(msg || '') + '</p>' +
      '<div class="fm-state-actions"><button type="button" class="btn ghost sm" data-fm-retry>' +
      esc(t('terminal.fmRetry', '重试')) + '</button></div></div>';
  }

  function fmClearFile() {
    fmState.file = null;
    fmState.openSeq++;
    fmState.loadingMore = false;
    fmEndEdit();
    fmSetNoFileHeader();
    fmMeta.innerHTML = '';
    fmShowEmptyHint(t('terminal.fmHint', '从左侧选择一个文件查看内容'));
    fmTree.querySelectorAll('.fm-row.cur').forEach(x => x.classList.remove('cur'));
    fmSyncViewControls();
  }

  async function fmStartEdit() {
    if (!fmState.file || fmState.file.kind !== 'text') return;
    if (!fmState.allowWrite) {
      toast(t('terminal.fmRwNeedOn', '先开启文件操作（左侧的锁）'), true);
      return;
    }
    fmEditBtn.disabled = true;
    // 先切到编辑态，避免点了没反应；正文用预览内容占位，拿到全文再替换
    fmEditor.value = String(fmState.file.text || '');
    fmEditorWrap.classList.remove('hide');
    fmBody.classList.add('hide');
    fmState.editing = true;
    fmSyncViewControls();
    fmEditSave.disabled = true;
    const d = await api('/api/terminal/' + HOST.id + '/files/raw?path=' +
      encodeURIComponent(fmState.file.rel));
    fmEditBtn.disabled = false;
    if (!d.ok) {
      fmEndEdit();
      toast(d.error || t('terminal.fmLoadFail', '读取失败'), true);
      return;
    }
    // 编辑必须拿全文，预览只是分页读取，拿它存回去会截断文件
    fmEditor.value = d.text || '';
    fmEditSave.disabled = false;
    fmEditor.focus();
  }

  function fmEndEdit() {
    fmState.editing = false;
    fmEditorWrap.classList.add('hide');
    fmBody.classList.remove('hide');
    fmUpdateLoadMore(fmState.file);
  }

  async function fmSaveEdit() {
    if (!fmState.file || !fmState.editing) return;
    fmEditSave.disabled = true;
    const d = await api('/api/terminal/' + HOST.id + '/files/write', {
      method: 'POST',
      body: { path: fmState.file.rel, content: fmEditor.value }
    });
    fmEditSave.disabled = false;
    if (!d.ok) { toast(d.error || t('terminal.fmSaveFail', '保存失败'), true); return; }
    const rel = fmState.file.rel, name = fmState.file.name;
    toast(t('terminal.fmSaved', '已保存'), false);
    fmEndEdit();
    fmOpenFile(rel, name);
  }

  function fmFindRow(rel, dirOnly) {
    let found = null;
    fmTree.querySelectorAll(dirOnly ? '.fm-row.dir' : '.fm-row').forEach(x => {
      if (!found && (x.dataset.rel || '') === rel) found = x;
    });
    return found;
  }

  function fmUpdateHiddenBtn() {
    fmHiddenBtn.classList.toggle('on', !!fmState.showHidden);
    fmHiddenBtn.setAttribute('aria-pressed', fmState.showHidden ? 'true' : 'false');
    const label = fmState.showHidden
      ? t('terminal.fmHideHidden', '隐藏点文件')
      : t('terminal.fmShowHidden', '显示隐藏项');
    fmHiddenBtn.title = label;
    fmHiddenBtn.setAttribute('aria-label', label);
  }

  function fmSetShowHidden(on) {
    fmState.showHidden = !!on;
    localStorage.setItem('rekit.term.showHidden', fmState.showHidden ? '1' : '0');
    fmTree.classList.toggle('show-hidden', fmState.showHidden);
    fmUpdateHiddenBtn();
    if (fmState.query) fmRunSearch();
  }

  function fmHideLoadMore() {
    fmLoadMoreBtn.classList.add('hide');
    fmLoadMoreBtn.disabled = false;
  }
  function fmUpdateLoadMore(file) {
    const show = !!(file && file.kind === 'text' && !file.eof && !fmState.editing);
    fmLoadMoreBtn.classList.toggle('hide', !show);
    fmLoadMoreBtn.disabled = !!fmState.loadingMore;
    fmLoadMoreBtn.textContent = fmState.loadingMore
      ? t('terminal.fmLoading', '正在读取…')
      : t('terminal.fmLoadMore', '加载更多');
  }

  function fmSyncViewControls() {
    const file = fmState.file;
    const has = !!file;
    ['fm-copy', 'fm-ask', 'fm-reload'].forEach(id => {
      const b = document.getElementById(id);
      if (b) b.disabled = !has;
    });
    fmDownloadBtn.disabled = !has;
    const kind = file ? fmViewKind(file) : '';
    const canToggle = kind === 'markdown' || kind === 'table';
    const previewMode = canToggle && fmState.view !== 'source';
    fmViewToggleBtn.classList.toggle('hide', !canToggle);
    fmViewToggleBtn.textContent = previewMode
      ? t('terminal.fmViewSource', '源码')
      : t('terminal.fmViewPreview', '预览');
    const isText = has && file.kind === 'text';
    const showWrap = isText && !previewMode;
    fmWrapBtn.classList.toggle('hide', !showWrap);
    fmWrapBtn.classList.toggle('on', !!fmState.wrap);
    fmWrapBtn.setAttribute('aria-pressed', fmState.wrap ? 'true' : 'false');
    fmEditBtn.classList.toggle('hide', !(has && isText && fmState.allowWrite));
    fmUpdateLoadMore(file);
  }

  async function fmLoadRoot(opts) {
    opts = opts || {};
    if (!opts.preserve) fmState.expanded.clear();
    if (!fmState.query) {
      fmTree.classList.remove('fm-search-results');
      fmTree.innerHTML = '<div class="fm-empty">' + esc(t('terminal.fmLoading', '正在读取目录…')) + '</div>';
    }
    const d = await api('/api/terminal/' + HOST.id + '/files?path=', { fresh: true });
    if (!d.ok) {
      if (!fmState.query) {
        fmTree.innerHTML = '<div class="fm-empty err">' +
          esc(d.error || t('terminal.fmLoadFail', '目录读取失败')) + '</div>';
      }
      return;
    }
    fmState.home = d.home || '';
    if (!opts.preserve) { fmState.cwdRel = ''; fmState.file = null; }
    fmState.allowWrite = !!d.allow_write;
    fmTree.classList.toggle('show-hidden', fmState.showHidden);
    fmSetCrumb(fmState.cwdRel);
    agSyncCwd();
    if (fmState.query) { fmApplyWriteUI(); return; }
    fmTree.innerHTML = '';
    fmRenderNodes(fmTree, d.entries || [], '', 0);
    if (opts.preserve) {
      const rels = Array.from(fmState.expanded).filter(Boolean).sort((a, b) =>
        a.split('/').length - b.split('/').length || a.localeCompare(b));
      for (const rel of rels) {
        const ok = await fmExpandRel(rel);
        if (!ok) fmState.expanded.delete(rel);
      }
      if (fmState.cwdRel && !fmFindRow(fmState.cwdRel, true)) {
        fmState.cwdRel = '';
        fmSetCrumb('');
        agSyncCwd();
      }
      if (fmState.file) fmMarkCurrentRow(fmState.file.rel, false);
    }
    fmApplyWriteUI();
  }

  function fmMarkCurrentRow(rel, scroll) {
    fmTree.querySelectorAll('.fm-row.cur').forEach(x => x.classList.remove('cur'));
    const row = fmFindRow(rel, false);
    if (row) {
      row.classList.add('cur');
      if (scroll && row.scrollIntoView) row.scrollIntoView({ block: 'nearest' });
    }
  }

  function fmRenderNodes(box, entries, baseRel, depth) {
    box.innerHTML = '';
    depth = depth || 0;
    const sorted = (entries || []).slice().sort((a, b) => {
      if (!!a.dir !== !!b.dir) return a.dir ? -1 : 1;
      return String(a.name).localeCompare(String(b.name), undefined, { numeric: true, sensitivity: 'base' });
    });
    if (!sorted.length) {
      box.innerHTML = '<div class="fm-empty">' + esc(t('terminal.fmEmptyDir', '空目录')) + '</div>';
      return;
    }
    let hiddenCount = 0;
    sorted.forEach(ent => {
      const rel = fmJoin(baseRel, ent.name);
      const isHidden = !!(ent.hidden || String(ent.name).startsWith('.'));
      if (isHidden) hiddenCount++;
      const wrap = document.createElement('div');
      wrap.className = 'fm-item';
      const row = document.createElement('div');
      row.className = 'fm-row' + (ent.dir ? ' dir' : '');
      row.dataset.rel = rel;
      row.dataset.depth = String(depth);
      if (isHidden) row.dataset.hidden = '1';
      row.style.setProperty('--fm-depth', String(depth));
      row.innerHTML = '<span class="fm-caret">' + (ent.dir ? FM_SVG_CHEVRON : '') + '</span>' +
        fmEntryIcon(ent) +
        '<span class="fm-name"></span><span class="fm-size"></span><span class="fm-acts"></span>';
      row.querySelector('.fm-name').textContent = ent.name;
      row.querySelector('.fm-name').title = ent.name;
      if (!ent.dir) {
        row.querySelector('.fm-size').textContent = fmtKb(ent.size);
        const acts = row.querySelector('.fm-acts');
        const dl = document.createElement('button');
        dl.type = 'button'; dl.className = 'fm-act'; dl.dataset.act = 'dl';
        dl.title = t('terminal.fmDownload', '下载'); dl.textContent = '↓';
        const cd = document.createElement('button');
        cd.type = 'button'; cd.className = 'fm-act'; cd.dataset.act = 'cd';
        cd.title = t('terminal.fmCd', '在终端打开所在目录'); cd.textContent = 'cd';
        acts.appendChild(dl);
        acts.appendChild(cd);
      }
      if (fmState.allowWrite) {
        const acts = row.querySelector('.fm-acts');
        const del = document.createElement('button');
        del.type = 'button'; del.className = 'fm-act danger'; del.dataset.act = 'del';
        del.dataset.dir = ent.dir ? '1' : '0';
        del.title = ent.dir ? t('terminal.fmDeleteDir', '删除目录（含全部内容）')
          : t('terminal.fmDelete', '删除');
        del.textContent = '✕';
        acts.appendChild(del);
      }
      const kids = document.createElement('div');
      kids.className = 'fm-children hide';
      wrap.appendChild(row);
      wrap.appendChild(kids);
      if (ent.dir) {
        row.onclick = ev => {
          const actEl = ev.target && ev.target.closest ? ev.target.closest('[data-act]') : null;
          const act = actEl ? actEl.dataset.act : '';
          if (act === 'del') { fmDelete(rel, ent.name, true); return; }
          fmToggleDir(row, kids, rel);
        };
      } else {
        row.onclick = ev => {
          const actEl = ev.target && ev.target.closest ? ev.target.closest('[data-act]') : null;
          const act = actEl ? actEl.dataset.act : '';
          if (act === 'dl') { fmDownload(rel); return; }
          if (act === 'cd') { fmOpenInTerminal(rel); return; }
          if (act === 'del') { fmDelete(rel, ent.name); return; }
          fmPick(row, rel, ent.name);
        };
      }
      box.appendChild(wrap);
    });
    if (hiddenCount) {
      const note = document.createElement('button');
      note.type = 'button';
      note.className = 'fm-hidden-note';
      note.textContent = t('terminal.fmHiddenCount', '已隐藏 {n} 项 · 点击显示').replace('{n}', String(hiddenCount));
      note.onclick = () => fmSetShowHidden(true);
      box.appendChild(note);
    }
  }

  function fmSelectDirRow(row, rel) {
    fmTree.querySelectorAll('.fm-row.cur').forEach(x => x.classList.remove('cur'));
    if (row) row.classList.add('cur');
    fmState.cwdRel = rel;
    fmSetCrumb(rel);
    agSyncCwd();
  }

  async function fmExpandDir(row, kids, rel, opts) {
    opts = opts || {};
    if (!opts.force && kids.dataset.loaded === '1') {
      kids.classList.remove('hide');
      row.classList.add('open');
      fmState.expanded.add(rel);
      if (opts.select !== false) fmSelectDirRow(row, rel);
      return true;
    }
    if (kids.dataset.loading === '1') return false;
    kids.dataset.loading = '1';
    kids.classList.remove('hide');
    row.classList.add('open');
    kids.innerHTML = '<div class="fm-empty">…</div>';
    const d = await api('/api/terminal/' + HOST.id + '/files?path=' + encodeURIComponent(rel), { fresh: true });
    kids.dataset.loading = '';
    if (!d.ok) {
      kids.innerHTML = '<div class="fm-empty err">' +
        esc(d.error || t('terminal.fmLoadFail', '目录读取失败')) + '</div>';
      fmState.expanded.delete(rel);
      row.classList.remove('open');
      return false;
    }
    kids.dataset.loaded = '1';
    fmState.expanded.add(rel);
    fmRenderNodes(kids, d.entries || [], rel, (Number(row.dataset.depth) || 0) + 1);
    if (opts.select !== false) fmSelectDirRow(row, rel);
    fmApplyWriteUI();
    return true;
  }

  async function fmToggleDir(row, kids, rel) {
    if (!kids.classList.contains('hide')) {
      kids.classList.add('hide');
      row.classList.remove('open');
      fmState.expanded.delete(rel);
      if (fmState.cwdRel === rel || fmState.cwdRel.startsWith(rel + '/')) {
        fmState.cwdRel = fmDir(rel);
        fmSetCrumb(fmState.cwdRel);
        agSyncCwd();
      }
      return;
    }
    await fmExpandDir(row, kids, rel, { select: true });
  }

  async function fmExpandRel(rel) {
    const parts = String(rel || '').split('/').filter(Boolean);
    for (let i = 0; i < parts.length; i++) {
      const sub = parts.slice(0, i + 1).join('/');
      const row = fmFindRow(sub, true);
      if (!row) return false;
      if (row.classList.contains('open')) continue;
      const kids = row.parentElement ? row.parentElement.querySelector('.fm-children') : null;
      if (!kids) return false;
      const ok = await fmExpandDir(row, kids, sub, { select: false });
      if (!ok) return false;
    }
    return true;
  }

  async function fmRevealPath(rel, opts) {
    opts = opts || {};
    const dir = fmDir(rel);
    if (dir) {
      const ok = await fmExpandRel(dir);
      if (!ok) return false;
    }
    const row = fmFindRow(rel, !!opts.dirOnly);
    if (!row) return false;
    fmTree.querySelectorAll('.fm-row.cur').forEach(x => x.classList.remove('cur'));
    row.classList.add('cur');
    if (row.scrollIntoView) row.scrollIntoView({ block: 'nearest' });
    return true;
  }

  function fmPick(row, rel, name) {
    fmTree.querySelectorAll('.fm-row.cur').forEach(x => x.classList.remove('cur'));
    if (row) row.classList.add('cur');
    fmOpenFile(rel, name);
  }

  function fmUpdateMeta(file) {
    const kind = fmViewKind(file);
    let label = fmLangLabel(file.name);
    if (kind === 'image') label = t('terminal.fmKindImage', '图片');
    else if (kind === 'pdf') label = 'PDF';
    else if (kind === 'binary') label = t('terminal.fmKindBinary', '二进制');
    else if (kind === 'table') label = fmExt(file.name) === 'tsv' ? 'TSV' : 'CSV';
    const parts = ['<span class="fm-meta-kind">' + esc(label) + '</span>'];
    if (kind !== 'image' && kind !== 'pdf' && kind !== 'binary') {
      parts.push('<span>' + esc(String(file.lines.length)) + ' ' +
        esc(t('terminal.fmLines', '行')) + (file.eof ? '' : '…') + '</span>');
    }
    parts.push('<span>' + esc(fmt.bytes(file.size || 0)) + '</span>');
    if (file.mtime) parts.push('<span>' + esc(fmt.time(file.mtime)) + '</span>');
    fmMeta.innerHTML = parts.join('<span class="fm-meta-sep" aria-hidden="true">·</span>');
  }

  function fmRenderFile() {
    const file = fmState.file;
    if (!file) { fmShowEmptyHint(); return; }
    const kind = fmViewKind(file);
    if (kind === 'image') fmRenderImage(file);
    else if (kind === 'pdf') fmRenderPdf(file);
    else if (kind === 'binary') fmRenderBinary(file);
    else if (kind === 'markdown' && fmState.view !== 'source') fmRenderMarkdown(file);
    else if (kind === 'table' && fmState.view !== 'source') fmRenderTable(file);
    else if (kind === 'json') fmRenderJson(file);
    else fmRenderCode(file);
    fmUpdateMeta(file);
    fmSyncViewControls();
  }

  async function fmOpenFile(rel, name) {
    if (!rel) return;
    const same = !!(fmState.file && fmState.file.rel === rel);
    const seq = ++fmState.openSeq;
    fmState.loadingMore = false;
    if (!same) fmState.view = 'preview';
    fmState.file = null;
    if (fmState.editing) fmEndEdit();
    name = name || fmBase(rel);
    fmState.lastRel = rel;
    fmState.lastName = name;
    fmState.cwdRel = fmDir(rel);
    fmSetCrumb(fmState.cwdRel);
    agSyncCwd();
    fmSetPathLabel(fmFileName, rel);
    fmMeta.innerHTML = '';
    fmHideLoadMore();
    fmState.imgZoom = 'fit';
    fmShowLoading();
    fmSyncViewControls();
    try {
      const d = await api('/api/terminal/' + HOST.id + '/files/preview?path=' +
        encodeURIComponent(rel) + '&offset=0&lines=200', { fresh: true });
      if (seq !== fmState.openSeq) return;
      if (!d.ok) {
        fmState.file = null;
        fmShowError(d.error || t('terminal.fmLoadFail', '读取失败'));
        fmSyncViewControls();
        toast(t('terminal.fmPreviewFail', '这个文件没法预览，卡卡也拿不到内容'), true);
        return;
      }
      const lines = Array.isArray(d.lines) ? d.lines.slice() : [];
      const file = {
        rel, name,
        path: d.path || fmAbs(rel),
        kind: d.kind || 'text',
        size: d.size || 0,
        mtime: d.mtime || 0,
        mime: d.mime || '',
        lines,
        text: lines.join('\n'),
        eof: d.eof !== undefined ? !!d.eof : !d.truncated,
        nextOffset: d.next_offset != null ? d.next_offset : lines.length
      };
      fmState.file = file;
      if (!fmState.query) fmMarkCurrentRow(rel, false);
      fmRenderFile();
      fmApplyWriteUI();
    } catch (e) {
      if (seq !== fmState.openSeq) return;
      fmState.file = null;
      fmShowError(e.message || t('terminal.fmLoadFail', '读取失败'));
      fmSyncViewControls();
      toast(t('terminal.fmPreviewFail', '这个文件没法预览，卡卡也拿不到内容'), true);
    }
  }

  async function fmLoadMore() {
    const file = fmState.file;
    if (!file || file.kind !== 'text' || file.eof || fmState.loadingMore) return;
    fmState.loadingMore = true;
    fmUpdateLoadMore(file);
    const seq = fmState.openSeq;
    try {
      const d = await api('/api/terminal/' + HOST.id + '/files/preview?path=' +
        encodeURIComponent(file.rel) + '&offset=' + encodeURIComponent(file.nextOffset) +
        '&lines=200', { fresh: true });
      if (seq !== fmState.openSeq || fmState.file !== file) return;
      if (!d.ok) { toast(d.error || t('terminal.fmLoadFail', '读取失败'), true); return; }
      const more = Array.isArray(d.lines) ? d.lines : [];
      const start = file.lines.length;
      const prevScroll = fmCodeScrollTop();
      file.lines = file.lines.concat(more);
      file.text = file.lines.join('\n');
      file.eof = d.eof !== false;
      file.nextOffset = d.next_offset != null ? d.next_offset : file.lines.length;
      if (file.renderMode === 'lines' && file.codeLinesEl) {
        fmAppendCodeLines(file, start, file.lines.length);
        file.copyText = file.text;
        fmUpdateMeta(file);
        fmSyncViewControls();
        if (prevScroll != null) fmSetCodeScrollTop(prevScroll);
      } else {
        fmRenderFile();
        if (prevScroll != null) fmSetCodeScrollTop(prevScroll);
      }
    } catch (e) {
      toast(e.message || t('terminal.fmFail', '请求失败'), true);
    } finally {
      if (fmState.file === file) {
        fmState.loadingMore = false;
        fmUpdateLoadMore(file);
      }
    }
  }

  function fmCodeScrollTop() {
    const sc = fmBody.querySelector('.fm-fill-scroll');
    if (sc) return sc.scrollTop;
    return fmBody.classList.contains('fm-view-doc') || fmBody.classList.contains('fm-view-body') ? fmBody.scrollTop : null;
  }
  function fmSetCodeScrollTop(top) {
    const sc = fmBody.querySelector('.fm-fill-scroll');
    if (sc) { sc.scrollTop = top; return; }
    fmBody.scrollTop = top;
  }

  function fmCodeLineEl(i, raw, lang) {
    const line = document.createElement('div');
    line.className = 'fm-code-line';
    const no = document.createElement('span');
    no.className = 'fm-ln';
    no.textContent = String(i + 1);
    const code = document.createElement('span');
    code.className = 'fm-lc';
    const s = raw == null ? '' : String(raw);
    code.innerHTML = s ? fmHighlightLine(s, lang) : '&nbsp;';
    line.appendChild(no);
    line.appendChild(code);
    return line;
  }
  function fmAppendCodeLines(file, start, end) {
    const linesEl = file.codeLinesEl;
    if (!linesEl) return;
    const frag = document.createDocumentFragment();
    for (let i = start; i < end; i++) frag.appendChild(fmCodeLineEl(i, file.lines[i], file.lineLangKey || 'plain'));
    linesEl.appendChild(frag);
  }

  function fmCodeBar(lang, hint) {
    const bar = document.createElement('div');
    bar.className = 'fm-code-bar';
    bar.innerHTML = '<span class="fm-lang">' + esc(lang) + '</span>' +
      '<span class="fm-code-hint">' + esc(hint || t('terminal.fmReadOnlyHint', '只读预览 · 可复制内容')) + '</span>' +
      '<button type="button" class="fm-mini-btn" data-fm-copy-content>' +
      esc(t('terminal.fmCopyContent', '复制内容')) + '</button>';
    return bar;
  }

  function fmEmptyStateEl(text) {
    const box = document.createElement('div');
    box.className = 'fm-empty';
    box.textContent = text;
    return box;
  }

  function fmRenderCode(file) {
    fmResetBody();
    fmBody.classList.add('fm-view-fill');
    if (fmState.wrap) fmBody.classList.add('fm-wrap');
    file.renderMode = 'lines';
    file.lineLangKey = fmLangKey(file.name);
    file.lineLangLabel = fmLangLabel(file.name);
    file.copyText = file.text;
    const bar = fmCodeBar(file.lineLangLabel);
    const scroller = document.createElement('div');
    scroller.className = 'fm-fill-scroll fm-code-scroll';
    const linesEl = document.createElement('div');
    linesEl.className = 'fm-code-lines';
    scroller.appendChild(linesEl);
    fmBody.appendChild(bar);
    fmBody.appendChild(scroller);
    file.codeLinesEl = linesEl;
    file.codeScroller = scroller;
    if (!file.lines.length) {
      scroller.appendChild(fmEmptyStateEl(t('terminal.fmEmptyFile', '（空文件）')));
      return;
    }
    fmAppendCodeLines(file, 0, file.lines.length);
  }

  function fmRenderJson(file) {
    let text = file.text, hint = '';
    try {
      const obj = JSON.parse(file.text);
      text = JSON.stringify(obj, null, 2);
      hint = t('terminal.fmJsonFormatted', '已格式化');
    } catch (e) {
      text = file.text;
      hint = t('terminal.fmJsonInvalid', '不是合法 JSON，按原文显示');
    }
    file.renderMode = 'rerender';
    file.copyText = text;
    fmResetBody();
    fmBody.classList.add('fm-view-fill');
    if (fmState.wrap) fmBody.classList.add('fm-wrap');
    const bar = fmCodeBar('JSON', hint);
    const scroller = document.createElement('div');
    scroller.className = 'fm-fill-scroll fm-code-scroll';
    const linesEl = document.createElement('div');
    linesEl.className = 'fm-code-lines';
    const src = text.split('\n');
    const frag = document.createDocumentFragment();
    for (let i = 0; i < src.length; i++) frag.appendChild(fmCodeLineEl(i, src[i], 'json'));
    linesEl.appendChild(frag);
    scroller.appendChild(linesEl);
    fmBody.appendChild(bar);
    fmBody.appendChild(scroller);
  }

  function fmRenderTable(file) {
    file.renderMode = 'rerender';
    file.copyText = file.text;
    fmResetBody();
    fmBody.classList.add('fm-view-fill');
    const delim = fmExt(file.name) === 'tsv' ? '\t' : ',';
    const rows = (file.text.trim() ? fmParseDelimited(file.text, delim) : []).filter(r => r.length > 0);
    const maxRows = 1000, maxCols = 100;
    const shown = rows.slice(0, maxRows).map(r => r.slice(0, maxCols));
    const cols = shown.reduce((m, r) => Math.max(m, r.length), 0);
    if (!shown.length || !cols) {
      fmShowEmptyStateInFill(t('terminal.fmEmptyFile', '（空文件）'));
      return;
    }
    const cut = rows.length > maxRows || rows.some(r => r.length > maxCols);
    const bar = fmCodeBar(delim === '\t' ? 'TSV' : 'CSV',
      shown.length + ' × ' + cols + (cut ? ' · ' + t('terminal.fmTableCut', '仅显示前 1000 行 / 100 列') : ''));
    const wrap = document.createElement('div');
    wrap.className = 'fm-fill-scroll fm-table-scroll';
    const table = document.createElement('table');
    table.className = 'fm-data-table';
    const head = shown[0] || [];
    const bodyRows = shown.slice(1);
    table.innerHTML = '<thead><tr>' +
      Array.from({ length: cols }, (_, i) => '<th>' + esc(head[i] == null ? '' : head[i]) + '</th>').join('') +
      '</tr></thead><tbody>' +
      bodyRows.map(r => '<tr>' +
        Array.from({ length: cols }, (_, i) => '<td>' + esc(r[i] == null ? '' : r[i]) + '</td>').join('') +
        '</tr>').join('') + '</tbody>';
    wrap.appendChild(table);
    fmBody.appendChild(bar);
    fmBody.appendChild(wrap);
  }
  function fmShowEmptyStateInFill(text) {
    const box = document.createElement('div');
    box.className = 'fm-empty';
    box.style.padding = '16px 18px';
    box.textContent = text;
    fmBody.appendChild(box);
  }

  function fmParseDelimited(text, delim) {
    const rows = [];
    let row = [], cell = '', inQ = false;
    const s = String(text || '');
    for (let i = 0; i < s.length; i++) {
      const c = s[i];
      if (inQ) {
        if (c === '"') {
          if (s[i + 1] === '"') { cell += '"'; i++; }
          else inQ = false;
        } else cell += c;
      } else if (c === '"' && cell === '') {
        inQ = true;
      } else if (c === delim) {
        row.push(cell); cell = '';
      } else if (c === '\n') {
        row.push(cell); rows.push(row); row = []; cell = '';
      } else if (c !== '\r') {
        cell += c;
      }
    }
    if (cell !== '' || row.length) { row.push(cell); rows.push(row); }
    return rows;
  }

  function fmRenderMarkdown(file) {
    file.renderMode = 'rerender';
    file.copyText = file.text;
    fmResetBody();
    fmBody.classList.add('fm-view-doc');
    if (!file.text.trim()) {
      fmBody.appendChild(fmEmptyStateEl(t('terminal.fmEmptyFile', '（空文件）')));
      return;
    }
    const art = document.createElement('article');
    art.className = 'fm-md';
    art.innerHTML = fmMdBlocks(file.text, file.rel);
    fmBody.appendChild(art);
  }

  function fmDecodeLocal(s) {
    try { return decodeURIComponent(s || ''); } catch (e) { return s || ''; }
  }
  function fmNormalizeRel(baseRel, href) {
    const parts = String(baseRel || '').split('/').filter(Boolean);
    String(href || '').split('/').forEach(seg => {
      if (!seg || seg === '.') return;
      if (seg === '..') { if (parts.length) parts.pop(); return; }
      parts.push(seg);
    });
    return parts.join('/');
  }
  function fmMdPlain(s) {
    let h = esc(s);
    h = h.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    h = h.replace(/__([^_]+)__/g, '<strong>$1</strong>');
    h = h.replace(/~~([^~]+)~~/g, '<del>$1</del>');
    h = h.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
    h = h.replace(/(^|[^_\w])_([^_\n]+)_(?!_)/g, '$1<em>$2</em>');
    return h;
  }
  function fmMdLink(label, url, title, fileRel, isImg) {
    const raw = String(url || '').trim();
    const tAttr = title ? ' title="' + esc(title) + '"' : '';
    if (isImg) {
      let src = '';
      if (/^https?:\/\//i.test(raw)) src = raw;
      else if (/^data:image\/(png|jpeg|gif|webp|bmp);base64,/i.test(raw)) src = raw;
      else if (!/^[a-zA-Z][\w+.-]*:/.test(raw) && raw.indexOf('//') !== 0) {
        const rel = fmNormalizeRel(fmDir(fileRel), fmDecodeLocal(raw.split('#')[0].split('?')[0]));
        if (rel) src = authUrl('/api/terminal/' + HOST.id + '/files/blob?path=' + encodeURIComponent(rel));
      }
      if (!src) return null;
      return '<img class="fm-md-img" src="' + esc(src) + '" alt="' + esc(label) + '"' + tAttr + ' loading="lazy">';
    }
    if (/^https?:\/\//i.test(raw) || /^mailto:/i.test(raw)) {
      return '<a href="' + esc(raw) + '" target="_blank" rel="noopener noreferrer"' + tAttr + '>' +
        fmMdInline(label, fileRel) + '</a>';
    }
    if (raw.charAt(0) === '#') {
      return '<a href="' + esc(raw) + '"' + tAttr + '>' + fmMdInline(label, fileRel) + '</a>';
    }
    if (!/^[a-zA-Z][\w+.-]*:/.test(raw) && raw.indexOf('//') !== 0) {
      const rel = fmNormalizeRel(fmDir(fileRel), fmDecodeLocal(raw.split('#')[0].split('?')[0]));
      if (rel) return '<a href="#" class="fm-md-local-link" data-fm-local="' + esc(rel) + '"' + tAttr + '>' +
        fmMdInline(label, fileRel) + '</a>';
    }
    return null;
  }
  function fmMdText(raw, fileRel) {
    const re = /(!?)\[([^\]]*)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)/g;
    let out = '', last = 0, m;
    while ((m = re.exec(raw))) {
      out += fmMdPlain(raw.slice(last, m.index));
      const html = fmMdLink(m[2] || '', m[3] || '', m[4] || '', fileRel, m[1] === '!');
      out += html != null ? html : fmMdPlain(m[0]);
      last = m.index + m[0].length;
    }
    out += fmMdPlain(raw.slice(last));
    return out;
  }
  function fmMdInline(text, fileRel) {
    const src = String(text == null ? '' : text);
    const re = /(`+)([\s\S]*?)\1/g;
    let out = '', last = 0, m;
    while ((m = re.exec(src))) {
      out += fmMdText(src.slice(last, m.index), fileRel);
      out += '<code>' + esc(m[2].replace(/^ | $/g, '')) + '</code>';
      last = m.index + m[0].length;
    }
    out += fmMdText(src.slice(last), fileRel);
    return out;
  }
  function fmMdBlocks(text, fileRel) {
    const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
    let html = '', i = 0;
    const isTableSep = s => /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$/.test(s || '');
    const isList = s => /^\s*[-*+]\s+/.test(s) || /^\s*\d+[.)]\s+/.test(s);
    while (i < lines.length) {
      const line = lines[i];
      const fence = /^\s*(```+|~~~+)\s*([\w+#.-]*)\s*$/.exec(line);
      if (fence) {
        const mark = fence[1].charAt(0);
        const len = fence[1].length;
        const closeRe = new RegExp('^\\s*' + (mark === '`' ? '`' : '~') + '{' + len + ',}\\s*$');
        const code = [];
        i++;
        while (i < lines.length && !closeRe.test(lines[i])) { code.push(lines[i]); i++; }
        if (i < lines.length) i++;
        html += '<pre class="fm-md-pre"><code>' + esc(code.join('\n')) + '</code></pre>';
        continue;
      }
      if (!line.trim()) { i++; continue; }
      const h = /^(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line);
      if (h) {
        const lvl = h[1].length;
        html += '<h' + lvl + '>' + fmMdInline(h[2], fileRel) + '</h' + lvl + '>';
        i++;
        continue;
      }
      if (/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(line)) { html += '<hr>'; i++; continue; }
      if (line.indexOf('|') >= 0 && i + 1 < lines.length && isTableSep(lines[i + 1])) {
        const splitRow = r => String(r).trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
        const headers = splitRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].indexOf('|') >= 0) { rows.push(splitRow(lines[i])); i++; }
        html += '<div class="fm-md-table-wrap"><table class="fm-md-table"><thead><tr>' +
          headers.map(c => '<th>' + fmMdInline(c, fileRel) + '</th>').join('') +
          '</tr></thead><tbody>' +
          rows.map(r => '<tr>' + headers.map((_, ci) => '<td>' + fmMdInline(r[ci] || '', fileRel) + '</td>').join('') + '</tr>').join('') +
          '</tbody></table></div>';
        continue;
      }
      if (/^\s*>\s?/.test(line)) {
        const q = [];
        while (i < lines.length && /^\s*>\s?/.test(lines[i])) { q.push(lines[i].replace(/^\s*>\s?/, '')); i++; }
        html += '<blockquote>' + fmMdBlocks(q.join('\n'), fileRel) + '</blockquote>';
        continue;
      }
      if (isList(line)) {
        const ordered = /^\s*\d+[.)]\s+/.test(line);
        const tag = ordered ? 'ol' : 'ul';
        const items = [];
        while (i < lines.length) {
          const m = ordered ? /^\s*\d+[.)]\s+(.*)$/.exec(lines[i]) : /^\s*[-*+]\s+(.*)$/.exec(lines[i]);
          if (!m) break;
          let item = m[1];
          i++;
          while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !isList(lines[i])) {
            item += ' ' + lines[i].trim();
            i++;
          }
          items.push('<li>' + fmMdInline(item, fileRel) + '</li>');
        }
        html += '<' + tag + '>' + items.join('') + '</' + tag + '>';
        continue;
      }
      const para = [line];
      i++;
      while (i < lines.length && lines[i].trim() &&
        !/^(#{1,6}\s|```|~~~|\s*>|\s*[-*+]\s+|\s*\d+[.)]\s+|\s*([-*_])(?:\s*\1){2,}\s*$)/.test(lines[i]) &&
        !(lines[i].indexOf('|') >= 0 && i + 1 < lines.length && isTableSep(lines[i + 1]))) {
        para.push(lines[i]);
        i++;
      }
      html += '<p>' + fmMdInline(para.join(' '), fileRel) + '</p>';
    }
    return html;
  }

  function fmRenderImage(file) {
    file.renderMode = 'rerender';
    file.copyText = '';
    fmResetBody();
    fmBody.classList.add('fm-view-image');
    const url = authUrl('/api/terminal/' + HOST.id + '/files/blob?path=' + encodeURIComponent(file.rel));
    fmBody.innerHTML = '<div class="fm-image-stage" id="fm-image-stage">' +
      '<img class="fm-image" id="fm-image" alt="' + esc(file.name) + '" draggable="false"></div>' +
      '<div class="fm-zoom-bar" role="group" aria-label="' + esc(t('terminal.fmZoom', '图片缩放')) + '">' +
      '<button type="button" class="fm-zoom-btn" data-fm-zoom="fit">' + esc(t('terminal.fmZoomFit', '适应宽度')) + '</button>' +
      '<button type="button" class="fm-zoom-btn" data-fm-zoom="100">100%</button>' +
      '<span class="fm-zoom-sep" aria-hidden="true"></span>' +
      '<button type="button" class="fm-zoom-btn" data-fm-zoom="out" aria-label="' + esc(t('terminal.fmZoomOut', '缩小')) + '">−</button>' +
      '<span class="fm-zoom-val" id="fm-zoom-val">' + esc(t('terminal.fmZoomFitShort', '适应')) + '</span>' +
      '<button type="button" class="fm-zoom-btn" data-fm-zoom="in" aria-label="' + esc(t('terminal.fmZoomIn', '放大')) + '">+</button></div>';
    const img = document.getElementById('fm-image');
    img.onload = () => {
      if (fmState.file !== file) return;
      fmApplyImageZoom();
    };
    img.onerror = () => {
      if (fmState.file !== file) return;
      fmState.file = null;
      fmShowError(t('terminal.fmImageFail', '图片无法显示，可能不是有效的图片文件'));
      fmSyncViewControls();
    };
    img.src = url;
    fmApplyImageZoom();
  }
  function fmApplyImageZoom() {
    const img = document.getElementById('fm-image');
    if (!img) return;
    const valEl = document.getElementById('fm-zoom-val');
    if (fmState.imgZoom === 'fit') {
      img.style.width = '';
      img.style.maxWidth = '100%';
      if (valEl) valEl.textContent = t('terminal.fmZoomFitShort', '适应');
    } else {
      const z = Number(fmState.imgZoom) || 1;
      const w = img.naturalWidth ? Math.round(img.naturalWidth * z) : null;
      img.style.maxWidth = 'none';
      img.style.width = w ? w + 'px' : (z * 100) + '%';
      if (valEl) valEl.textContent = Math.round(z * 100) + '%';
    }
    fmBody.querySelectorAll('.fm-zoom-btn').forEach(b => {
      const z = b.dataset.fmZoom;
      const on = (z === 'fit' && fmState.imgZoom === 'fit') ||
        (z === '100' && fmState.imgZoom !== 'fit' && Math.abs(Number(fmState.imgZoom) - 1) < 0.001);
      b.classList.toggle('on', on);
    });
  }
  function fmSetZoom(action) {
    const cur = fmState.imgZoom === 'fit' ? 1 : Number(fmState.imgZoom) || 1;
    if (action === 'fit') fmState.imgZoom = 'fit';
    else if (action === '100') fmState.imgZoom = 1;
    else if (action === 'in') fmState.imgZoom = Math.min(4, Math.round((cur + 0.25) * 100) / 100);
    else if (action === 'out') fmState.imgZoom = Math.max(0.25, Math.round((cur - 0.25) * 100) / 100);
    fmApplyImageZoom();
  }

  function fmRenderPdf(file) {
    file.renderMode = 'rerender';
    file.copyText = '';
    fmResetBody();
    fmBody.classList.add('fm-view-fill');
    const url = authUrl('/api/terminal/' + HOST.id + '/files/blob?path=' + encodeURIComponent(file.rel));
    fmBody.innerHTML = '<iframe class="fm-pdf-frame" src="' + esc(url) + '" title="' + esc(file.name) + '"></iframe>';
  }

  function fmRenderBinary(file) {
    file.renderMode = 'rerender';
    file.copyText = '';
    fmResetBody();
    fmBody.classList.add('fm-view-state');
    fmBody.innerHTML = '<div class="fm-state fm-state-binary"><div class="fm-state-mark fm-state-mark-soft" aria-hidden="true">' +
      FM_SVG_FILE + '</div><b>' + esc(t('terminal.fmBinaryTitle', '暂不支持预览此类型文件')) + '</b>' +
      '<p>' + esc(t('terminal.fmBinaryHint', '这是一个二进制或未支持预览的文件格式，可下载后用本地应用打开。')) + '</p>' +
      '<div class="fm-state-meta">' + esc(file.name) + ' · ' + esc(fmt.bytes(file.size || 0)) + '</div>' +
      '<div class="fm-state-actions"><button type="button" class="btn sm" data-fm-download>' +
      esc(t('terminal.fmDownload', '下载')) + '</button></div></div>';
  }

  // ---- 轻量行内语法着色：所有内容先转义再包裹 span，不认识的语言保持纯文本 ----
  const FM_KW = {
    python: new Set('False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield match case self'.split(' ')),
    js: new Set('async await break case catch class const continue debugger default delete do else export extends finally for from function get if import in instanceof let new of return set static super switch this throw try typeof var void while with yield interface type enum implements public private protected readonly declare namespace true false null undefined'.split(' ')),
    sh: new Set('if then else elif fi for in do done case esac while until function return export local unset readonly source alias cd echo printf exit set trap break continue'.split(' ')),
    sql: new Set('select from where group by order having join left right inner outer on as insert into values update set delete create table alter drop index view limit offset distinct union all case when then else end and or not null is in like between exists'.split(' ')),
    c: new Set('auto break case char const continue default do double else enum extern float for goto if inline int long register restrict return short signed sizeof static struct switch typedef union unsigned void volatile while class public private protected virtual override template typename namespace using new delete try catch throw true false nullptr bool'.split(' ')),
    java: new Set('abstract assert boolean break byte case catch char class const continue default do double else enum extends final finally float for goto if implements import instanceof int interface long native new package private protected public return short static strictfp super switch synchronized this throw throws transient try void volatile while true false null var record sealed permits'.split(' ')),
    go: new Set('break default func interface select case defer go map struct chan else goto package switch const fallthrough if range type continue for import return var true false nil'.split(' ')),
    rust: new Set('as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod move mut pub ref return self Self static struct super trait true type unsafe use where while'.split(' ')),
    r: new Set('if else repeat while function for in next break return TRUE FALSE NULL NA Inf NaN library require'.split(' ')),
  };
  const FM_BUILTINS = new Set('print len range str int float bool list dict set tuple open enumerate zip map filter sum min max abs sorted reversed isinstance type super object Exception ValueError TypeError RuntimeError KeyError'.split(' '));

  function fmTokenize(line, re, classify) {
    let out = '', last = 0, m;
    re.lastIndex = 0;
    while ((m = re.exec(line))) {
      if (m[0] === '') { re.lastIndex++; continue; }
      if (m.index > last) out += esc(line.slice(last, m.index));
      const tok = classify(m);
      if (tok) out += '<span class="tok-' + tok[0] + '">' + esc(tok[1]) + '</span>';
      else out += esc(m[0]);
      last = m.index + m[0].length;
    }
    if (last < line.length) out += esc(line.slice(last));
    return out;
  }

  function fmHighlightLine(line, lang) {
    if (!line) return '';
    if (lang === 'python') {
      const re = /(#.*$)|("""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(@[A-Za-z_][\w.]*)|\b(0[xX][0-9a-fA-F]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|\b([A-Za-z_]\w*)\b/g;
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['com', m[1]];
        if (m[2] !== undefined) return ['str', m[2]];
        if (m[3] !== undefined) return ['dec', m[3]];
        if (m[4] !== undefined) return ['num', m[4]];
        if (m[5] !== undefined) {
          if (FM_KW.python.has(m[5])) return ['kw', m[5]];
          if (FM_BUILTINS.has(m[5])) return ['bi', m[5]];
          if (/^\s*\(/.test(line.slice(m.index + m[5].length))) return ['fn', m[5]];
        }
        return null;
      });
    }
    if (lang === 'js' || lang === 'c' || lang === 'java' || lang === 'go' || lang === 'rust') {
      const re = /(\/\/.*$|\/\*.*?\*\/)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|\b(0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|\b([A-Za-z_$][\w$]*)\b/g;
      const kws = FM_KW[lang] || FM_KW.js;
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['com', m[1]];
        if (m[2] !== undefined) return ['str', m[2]];
        if (m[3] !== undefined) return ['num', m[3]];
        if (m[4] !== undefined) {
          if (kws.has(m[4])) return ['kw', m[4]];
          if (/^\s*\(/.test(line.slice(m.index + m[4].length))) return ['fn', m[4]];
        }
        return null;
      });
    }
    if (lang === 'sql') {
      const re = /(--.*$)|("(?:[^"]|"")*"|'(?:''|[^'])*')|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_]\w*)\b/g;
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['com', m[1]];
        if (m[2] !== undefined) return ['str', m[2]];
        if (m[3] !== undefined) return ['num', m[3]];
        if (m[4] !== undefined && FM_KW.sql.has(m[4].toLowerCase())) return ['kw', m[4]];
        return null;
      });
    }
    if (lang === 'json' || lang === 'jsonl') {
      const re = /("(?:\\.|[^"\\])*")(?=\s*:)|("(?:\\.|[^"\\])*")|(-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b)|\b(true|false|null)\b/g;
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['key', m[1]];
        if (m[2] !== undefined) return ['str', m[2]];
        if (m[3] !== undefined) return ['num', m[3]];
        if (m[4] !== undefined) return ['kw', m[4]];
        return null;
      });
    }
    if (lang === 'sh' || lang === 'dockerfile' || lang === 'makefile') {
      const re = /(#.*$)|("(?:\\.|[^"\\])*"|'[^']*')|(\$\{?[A-Za-z_]\w*\}?|\$[0-9@#?*!$-])|\b(\d+)\b|\b([A-Za-z_][\w-]*)\b/g;
      const dockerKw = new Set('FROM RUN CMD LABEL MAINTAINER EXPOSE ENV ADD COPY ENTRYPOINT VOLUME USER WORKDIR ARG ONBUILD STOPSIGNAL HEALTHCHECK SHELL'.split(' '));
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['com', m[1]];
        if (m[2] !== undefined) return ['str', m[2]];
        if (m[3] !== undefined) return ['var', m[3]];
        if (m[4] !== undefined) return ['num', m[4]];
        if (m[5] !== undefined) {
          if (lang === 'sh' && FM_KW.sh.has(m[5])) return ['kw', m[5]];
          if (lang === 'dockerfile' && dockerKw.has(m[5])) return ['kw', m[5]];
        }
        return null;
      });
    }
    if (lang === 'yaml' || lang === 'toml' || lang === 'ini') {
      const re = /(#.*$|;.*$)|^(\s*[\w.-]+)(?=\s*[:=])|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_][\w-]*)\b/g;
      const bools = new Set(['true', 'false', 'null', 'yes', 'no', 'on', 'off']);
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['com', m[1]];
        if (m[2] !== undefined) return ['key', m[2]];
        if (m[3] !== undefined) return ['str', m[3]];
        if (m[4] !== undefined) return ['num', m[4]];
        if (m[5] !== undefined && bools.has(m[5].toLowerCase())) return ['kw', m[5]];
        return null;
      });
    }
    if (lang === 'html' || lang === 'xml') {
      const re = /(<!--.*?-->)|(<\/?[A-Za-z][\w:-]*|\/?>)|([A-Za-z_:][\w:.-]*)(?=\s*=)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(&[A-Za-z#0-9]+;)/g;
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['com', m[1]];
        if (m[2] !== undefined) return ['tag', m[2]];
        if (m[3] !== undefined) return ['attr', m[3]];
        if (m[4] !== undefined) return ['str', m[4]];
        if (m[5] !== undefined) return ['num', m[5]];
        return null;
      });
    }
    if (lang === 'css') {
      const re = /(\/\*.*?\*\/)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(#[0-9a-fA-F]{3,8}\b)|(-?\b\d+(?:\.\d+)?(?:px|em|rem|%|vh|vw|s|ms|deg)?\b)|([A-Za-z-]+)(?=\s*:)/g;
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['com', m[1]];
        if (m[2] !== undefined) return ['str', m[2]];
        if (m[3] !== undefined) return ['num', m[3]];
        if (m[4] !== undefined) return ['num', m[4]];
        if (m[5] !== undefined) return ['key', m[5]];
        return null;
      });
    }
    if (lang === 'r') {
      const re = /(#.*$)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|\b(\d+(?:\.\d+)?)\b|\b([A-Za-z_.][\w.]*)\b/g;
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['com', m[1]];
        if (m[2] !== undefined) return ['str', m[2]];
        if (m[3] !== undefined) return ['num', m[3]];
        if (m[4] !== undefined && FM_KW.r.has(m[4])) return ['kw', m[4]];
        return null;
      });
    }
    if (lang === 'markdown') {
      const re = /^(#{1,6}\s.*)$|(`[^`]*`)|(\*\*[^*]+\*\*)|(\[[^\]]+\]\([^)]+\))/g;
      return fmTokenize(line, re, m => {
        if (m[1] !== undefined) return ['kw', m[1]];
        if (m[2] !== undefined) return ['str', m[2]];
        if (m[3] !== undefined) return ['bi', m[3]];
        if (m[4] !== undefined) return ['fn', m[4]];
        return null;
      });
    }
    return esc(line);
  }

  // ---- 左侧搜索：按名称/路径搜索，替代树显示；清空后回到树 ----
  function fmHighlightMatch(text, q) {
    const s = String(text || '');
    const query = String(q || '');
    if (!query) return esc(s);
    const i = s.toLowerCase().indexOf(query.toLowerCase());
    if (i < 0) return esc(s);
    return esc(s.slice(0, i)) + '<mark>' + esc(s.slice(i, i + query.length)) + '</mark>' + esc(s.slice(i + query.length));
  }

  async function fmRunSearch() {
    const q = fmState.query.trim();
    if (!q) { fmExitSearch(); return; }
    const seq = ++fmState.searchSeq;
    fmState.searchBusy = true;
    fmSearchSpin.classList.remove('hide');
    fmSearchClear.classList.remove('hide');
    fmSearchStatus.textContent = t('terminal.fmSearching', '搜索中…');
    let d;
    try {
      d = await api('/api/terminal/' + HOST.id + '/files/search?q=' + encodeURIComponent(q) +
        '&hidden=' + (fmState.showHidden ? '1' : '0'), { fresh: true });
    } catch (e) {
      if (seq !== fmState.searchSeq) return;
      fmState.searchBusy = false;
      fmSearchSpin.classList.add('hide');
      fmTree.innerHTML = '<div class="fm-empty err">' + esc(e.message || t('terminal.fmSearchFail', '搜索失败')) + '</div>';
      fmSearchStatus.textContent = t('terminal.fmSearchFail', '搜索失败');
      return;
    }
    if (seq !== fmState.searchSeq || fmState.query.trim() !== q) return;
    fmState.searchBusy = false;
    fmSearchSpin.classList.add('hide');
    if (!d.ok) {
      fmTree.innerHTML = '<div class="fm-empty err">' + esc(d.error || t('terminal.fmSearchFail', '搜索失败')) + '</div>';
      fmSearchStatus.textContent = t('terminal.fmSearchFail', '搜索失败');
      return;
    }
    fmRenderSearchResults(d, q);
  }

  function fmRenderSearchResults(d, q) {
    const items = d.items || [];
    fmTree.classList.remove('show-hidden');
    fmTree.innerHTML = '';
    if (!items.length) {
      fmTree.innerHTML = '<div class="fm-empty">' + esc(t('terminal.fmSearchEmpty', '没有找到匹配的文件')) + '</div>';
      fmSearchStatus.textContent = d.incomplete
        ? t('terminal.fmSearchIncomplete', '没有找到匹配项，搜索已提前结束')
        : t('terminal.fmSearchEmptyShort', '无匹配项');
      return;
    }
    items.forEach(item => {
      const row = document.createElement('div');
      row.className = 'fm-row fm-result' + (item.dir ? ' dir' : '');
      row.dataset.rel = item.rel;
      if (item.hidden) row.dataset.hidden = '1';
      const parent = fmDir(item.rel);
      row.innerHTML = '<span class="fm-caret"></span>' + fmEntryIcon(item) +
        '<span class="fm-result-text"><span class="fm-name">' +
        fmHighlightMatch(item.name, q) + '</span><span class="fm-result-path">' +
        esc(fmLabel(parent)) + '</span></span>';
      row.tabIndex = 0;
      row.setAttribute('role', 'button');
      row.onclick = () => {
        if (item.dir) {
          fmExitSearch(item.rel, true).then(async () => {
            await fmExpandRel(item.rel);
            const target = fmFindRow(item.rel, true);
            if (target) {
              fmState.cwdRel = item.rel;
              fmSetCrumb(item.rel);
              agSyncCwd();
              fmTree.querySelectorAll('.fm-row.cur').forEach(x => x.classList.remove('cur'));
              target.classList.add('cur');
              if (target.scrollIntoView) target.scrollIntoView({ block: 'nearest' });
            }
          });
        } else {
          fmState.pendingReveal = item.rel;
          fmPick(row, item.rel, item.name);
        }
      };
      row.addEventListener('keydown', ev => {
        if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); row.click(); }
      });
      fmTree.appendChild(row);
    });
    let note = t('terminal.fmSearchCount', '找到 {n} 项').replace('{n}', String(d.total != null ? d.total : items.length));
    if (d.truncated) note += ' · ' + t('terminal.fmSearchShown', '显示前 {n} 项').replace('{n}', String(items.length));
    if (d.incomplete) note += ' · ' + t('terminal.fmSearchPartial', '已跳过依赖 / 缓存大目录，结果可能不完整');
    fmSearchStatus.textContent = note;
    fmTree.scrollTop = 0;
  }

  async function fmExitSearch(revealRel, dirOnly) {
    clearTimeout(fmState.searchTimer);
    fmState.searchSeq++;
    fmState.query = '';
    fmState.searchBusy = false;
    fmSearchInput.value = '';
    fmSearchClear.classList.add('hide');
    fmSearchSpin.classList.add('hide');
    fmSearchStatus.textContent = '';
    if (!fmState.loaded) return;
    await fmLoadRoot({ preserve: true });
    const target = revealRel || fmState.pendingReveal;
    if (target) {
      fmState.pendingReveal = '';
      await fmRevealPath(target, { dirOnly: !!dirOnly });
    }
  }

  function fmRefreshTree() {
    if (fmState.query) { fmRunSearch(); return; }
    fmLoadRoot({ preserve: true });
  }

  async function fmReloadDir(rel) {
    if (fmState.query) { fmRunSearch(); return; }
    if (!rel) { await fmLoadRoot({ preserve: true }); return; }
    const row = fmFindRow(rel, true);
    if (!row) { await fmLoadRoot({ preserve: true }); return; }
    const kids = row.parentElement ? row.parentElement.querySelector('.fm-children') : null;
    if (!kids) return;
    await fmExpandDir(row, kids, rel, { select: false, force: true });
  }

  function fmGoUp() {
    if (!fmState.cwdRel) return;
    const curDir = fmState.cwdRel;
    const curRow = fmFindRow(curDir, true);
    if (curRow) {
      const kids = curRow.parentElement ? curRow.parentElement.querySelector('.fm-children') : null;
      if (kids) kids.classList.add('hide');
      curRow.classList.remove('open');
    }
    fmState.expanded.delete(curDir);
    const parentRel = fmDir(curDir);
    fmState.cwdRel = parentRel;
    fmSetCrumb(parentRel);
    agSyncCwd();
    fmTree.querySelectorAll('.fm-row.cur').forEach(x => x.classList.remove('cur'));
    const row = fmFindRow(parentRel, true);
    if (row) {
      row.classList.add('cur');
      if (row.scrollIntoView) row.scrollIntoView({ block: 'nearest' });
    }
  }

  function fmContext() {
    const out = [];
    out.push('主机：' + (HOST.name || '') + '（' + (HOST.username || '') + '@' +
      (HOST.host || '') + '）');
    out.push('当前目录：' + fmLabel(fmState.cwdRel));
    if (!fmState.file) {
      // 明确写出来，避免模型把「没内容」误判成「用户没说清楚」而反问
      out.push('正在查看的文件：（用户还没有点开任何文件）');
      return out.join('\n');
    }
    const file = fmState.file;
    out.push('正在查看的文件：' + (file.path || fmAbs(file.rel)));
    if (file.kind === 'image') {
      out.push('文件内容：（图片文件 ' + file.name + '，' + fmt.bytes(file.size || 0) + '，未按文本读取）');
      return out.join('\n');
    }
    if (file.kind === 'pdf') {
      out.push('文件内容：（PDF 文件 ' + file.name + '，' + fmt.bytes(file.size || 0) + '，未按文本读取）');
      return out.join('\n');
    }
    if (file.kind === 'binary') {
      out.push('文件内容：（二进制文件 ' + file.name + '，' + fmt.bytes(file.size || 0) + '，未按文本读取）');
      return out.join('\n');
    }
    const full = String(file.text || '');
    if (!full.trim()) {
      out.push('文件内容：（空文件）');
    } else {
      const cap = 3500;
      const body = full.slice(0, cap);
      out.push('文件内容（已加载 ' + file.lines.length + ' 行' +
        (full.length > cap ? '，过长已截断，共 ' + full.length + ' 字符' : '') + '）：\n' + body);
    }
    return out.join('\n');
  }

  function fmCopyPath() {
    if (!fmState.file) return;
    const p = fmState.file.path || fmAbs(fmState.file.rel);
    return navigator.clipboard.writeText(p).then(
      () => toast(t('terminal.fmCopied', '路径已复制'), false),
      () => toast(p, false));
  }
  async function fmCopyContent() {
    const file = fmState.file;
    if (!file) return;
    const text = file.copyText != null ? file.copyText : file.text;
    try {
      await navigator.clipboard.writeText(String(text || ''));
      toast(t('terminal.fmContentCopied', '内容已复制'), false);
    } catch (e) {
      toast(t('terminal.fmCopyFail', '复制失败，请手动选择文本'), true);
    }
  }

  // 预览区内动态按钮（复制内容 / 下载 / 重试 / Markdown 本地链接 / 图片缩放）统一委托
  fmBody.addEventListener('click', ev => {
    const el = ev.target && ev.target.closest ? ev.target.closest('button, a') : null;
    if (!el) return;
    if (el.hasAttribute('data-fm-copy-content')) { fmCopyContent(); return; }
    if (el.hasAttribute('data-fm-download')) {
      if (fmState.file) fmDownload(fmState.file.rel);
      return;
    }
    if (el.hasAttribute('data-fm-retry')) {
      if (fmState.lastRel) fmOpenFile(fmState.lastRel, fmState.lastName);
      return;
    }
    if (el.hasAttribute('data-fm-local')) {
      ev.preventDefault();
      const rel = el.getAttribute('data-fm-local');
      if (rel) fmOpenFile(rel, fmBase(rel));
      return;
    }
    if (el.hasAttribute('data-fm-zoom')) {
      if (fmState.file && fmState.file.kind === 'image') fmSetZoom(el.getAttribute('data-fm-zoom'));
    }
  });

  // 资源管理器与预览区之间的拖拽分隔条；宽度记在浏览器本地
  (function fmInitResizer() {
    if (!fmResizer) return;
    const KEY = 'rekit.term.treeWidth';
    function maxWidth() {
      const total = fmBox.getBoundingClientRect().width || 1200;
      return Math.max(180, Math.min(440, total - 5 - 300 - 320));
    }
    function apply(px) {
      const w = Math.max(180, Math.min(maxWidth(), Math.round(px)));
      fmBox.style.setProperty('--fm-explorer-w', w + 'px');
      fmResizer.setAttribute('aria-valuenow', String(w));
      return w;
    }
    const saved = Number(localStorage.getItem(KEY) || 264);
    if (saved) apply(saved);
    let dragging = false, startX = 0, startW = 264;
    fmResizer.addEventListener('pointerdown', ev => {
      if (ev.button !== undefined && ev.button !== 0) return;
      dragging = true;
      startX = ev.clientX;
      startW = fmBox.getBoundingClientRect().width ? (fmExplorer.getBoundingClientRect().width || 264) : 264;
      if (fmResizer.setPointerCapture) { try { fmResizer.setPointerCapture(ev.pointerId); } catch (e) { } }
      document.body.classList.add('fm-resizing');
      ev.preventDefault();
    });
    document.addEventListener('pointermove', ev => {
      if (!dragging) return;
      apply(startW + ev.clientX - startX);
    });
    document.addEventListener('pointerup', () => {
      if (!dragging) return;
      dragging = false;
      document.body.classList.remove('fm-resizing');
      const w = parseInt(fmBox.style.getPropertyValue('--fm-explorer-w'), 10) || 264;
      try { localStorage.setItem(KEY, String(w)); } catch (e) { }
    });
    fmResizer.addEventListener('keydown', ev => {
      const cur = parseInt(fmBox.style.getPropertyValue('--fm-explorer-w'), 10) || 264;
      if (ev.key === 'ArrowLeft') { ev.preventDefault(); apply(cur - 16); }
      else if (ev.key === 'ArrowRight') { ev.preventDefault(); apply(cur + 16); }
      else if (ev.key === 'Home') { ev.preventDefault(); apply(180); }
      else if (ev.key === 'End') { ev.preventDefault(); apply(maxWidth()); }
      else return;
      try { localStorage.setItem(KEY, String(parseInt(fmBox.style.getPropertyValue('--fm-explorer-w'), 10) || 264)); } catch (e) { }
    });
    fmResizer.addEventListener('dblclick', () => {
      apply(264);
      try { localStorage.setItem(KEY, '264'); } catch (e) { }
    });
    window.addEventListener('resize', () => {
      const cur = parseInt(fmBox.style.getPropertyValue('--fm-explorer-w'), 10) || 264;
      if (cur > maxWidth()) apply(maxWidth());
    });
  })();

  function fmAppend(role, text, tagText) {
    const row = document.createElement('div');
    row.className = 'fm-msg ' + role;
    if (tagText) {
      const tag = document.createElement('span');
      tag.className = 'fm-tag';
      tag.textContent = tagText;
      row.appendChild(tag);
    }
    const bubble = document.createElement('div');
    bubble.className = 'fm-bubble';
    bubble.setAttribute('data-i18n-raw', '');
    bubble.textContent = text;
    row.appendChild(bubble);
    fmLog.appendChild(row);
    fmLog.scrollTop = fmLog.scrollHeight;
    return row;
  }

  function fmTagUser(row, text) {
    if (!row || !text) return;
    if (row.querySelector('.fm-tag')) return;
    const tag = document.createElement('span');
    tag.className = 'fm-tag';
    tag.textContent = text;
    row.insertBefore(tag, row.firstChild);
  }

  // 一个输入框走到底：后端判断是提问（卡卡直接答）还是在服务器上做事（落成任务）
  async function fmAsk(q, opts) {
    opts = opts || {};
    q = String(q || '').trim();
    if (!q || fmState.busy) return;
    // 「带着文件问」却没打开文件时直接拦下，否则会把一个没有文件内容的提问发出去，
    // 模型只能回一句「我没收到文件」。
    if (opts.needFile && !fmState.file) {
      toast(t('terminal.fmPickFirst', '先在左侧选一个文件'), true);
      return;
    }
    fmState.busy = true;
    fmSend.disabled = true;
    const hint = fmLog.querySelector('.fm-kaka-hint');
    if (hint) hint.remove();
    const userRow = fmAppend('user', q);
    const pending = fmAppend('bot', t('terminal.fmThinking', '卡卡正在看…'));
    agSyncCwd();
    try {
      const d = await api('/api/terminal/' + HOST.id + '/assistant', {
        method: 'POST',
        body: {
          message: q,
          context: fmContext(),
          cwd: ag.cwd,
          file: fmState.file ? {
            rel: fmState.file.rel,
            path: fmState.file.path || fmAbs(fmState.file.rel)
          } : null,
          read_only: READ_ONLY,
          force: opts.force || '',
          model: window.__chatModel ? window.__chatModel() : ''
        }
      });
      pending.remove();
      if (d && d.kind === 'task' && d.task && d.task.id) {
        fmTagUser(userRow, t('terminal.fmTagTask', '任务'));
        if (!ag.tasks.some(x => x.id === d.task.id)) ag.tasks.push(d.task);
        ag.expanded.add(d.task.id);
        fmAppendTask(d.task, false);      // 用户气泡刚在上一行追加过
        agStartPoll();
        agLoadDetail(d.task.id);
        toast(t('terminal.agentStarted', '任务已创建，正在规划步骤'), false);
      } else if (d && d.error) {
        fmAppend('err', d.error);
      } else {
        fmAppend('bot', (d && d.answer) || '—',
          d && d.source === 'llm' ? (d.model || 'LLM') : t('terminal.fmRule', '规则'));
      }
    } catch (e) {
      pending.remove();
      fmAppend('err', e.message || t('terminal.fmFail', '请求失败'));
    }
    fmState.busy = false;
    fmSend.disabled = false;
    fmLog.scrollTop = fmLog.scrollHeight;
  }

  document.querySelectorAll('#mode-switch .mode-btn').forEach(b => {
    b.onclick = () => setMode(b.dataset.mode);
  });
  fmRwBtn.onclick = () => fmSetWrite(!fmState.allowWrite);
  fmEditBtn.onclick = fmStartEdit;
  fmEditSave.onclick = fmSaveEdit;
  document.getElementById('fm-edit-cancel').onclick = fmEndEdit;
  fmEditor.addEventListener('keydown', ev => {
    if ((ev.ctrlKey || ev.metaKey) && (ev.key === 's' || ev.key === 'S')) {
      ev.preventDefault(); fmSaveEdit();
    } else if (ev.key === 'Escape') {
      ev.preventDefault(); fmEndEdit();
    }
  });
  document.getElementById('fm-up').onclick = fmGoUp;
  document.getElementById('fm-refresh').onclick = () => { fmState.loaded = true; fmRefreshTree(); };
  document.getElementById('fm-reload').onclick = () => {
    if (fmState.file) fmOpenFile(fmState.file.rel, fmState.file.name);
    else fmRefreshTree();
  };
  document.getElementById('fm-copy').onclick = fmCopyPath;
  fmDownloadBtn.onclick = () => { if (fmState.file) fmDownload(fmState.file.rel); };
  fmLoadMoreBtn.onclick = fmLoadMore;
  fmWrapBtn.onclick = () => {
    fmState.wrap = !fmState.wrap;
    localStorage.setItem('rekit.term.wrap', fmState.wrap ? '1' : '0');
    fmBody.classList.toggle('fm-wrap', fmState.wrap);
    fmSyncViewControls();
  };
  fmViewToggleBtn.onclick = () => {
    if (!fmState.file) return;
    fmState.view = fmState.view === 'source' ? 'preview' : 'source';
    fmRenderFile();
    const sc = fmBody.querySelector('.fm-fill-scroll');
    if (sc) sc.scrollTop = 0;
    else fmBody.scrollTop = 0;
  };
  fmHiddenBtn.onclick = () => fmSetShowHidden(!fmState.showHidden);
  fmSearchInput.addEventListener('input', () => {
    const q = fmSearchInput.value.trim();
    fmState.query = q;
    fmSearchClear.classList.toggle('hide', !fmSearchInput.value);
    clearTimeout(fmState.searchTimer);
    if (!q) { fmExitSearch(); return; }
    fmState.searchTimer = setTimeout(fmRunSearch, 260);
  });
  fmSearchInput.addEventListener('keydown', ev => {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      clearTimeout(fmState.searchTimer);
      if (fmState.query.trim()) fmRunSearch();
    } else if (ev.key === 'Escape') {
      ev.preventDefault();
      clearTimeout(fmState.searchTimer);
      if (fmSearchInput.value) { fmState.query = ''; fmExitSearch(); }
      else fmSearchInput.blur();
    } else if (ev.key === 'ArrowDown') {
      const first = fmTree.querySelector('.fm-result');
      if (first) { ev.preventDefault(); first.focus(); }
    }
  });
  fmSearchClear.onclick = () => {
    fmSearchInput.value = '';
    fmState.query = '';
    fmExitSearch();
    fmSearchInput.focus();
  };
  document.getElementById('fm-ask').onclick = () => {
    fmAsk(t('terminal.fmAskPrompt', '请分析这个文件：它在做什么，有没有明显问题？'),
      { needFile: true, force: 'answer' });
  };
  fmSend.onclick = () => { const v = fmInput.value; fmInput.value = ''; fmAsk(v); };
  fmInput.onkeydown = ev => {
    if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); fmSend.click(); }
  };
  document.getElementById('fm-kaka-clear').onclick = () => fmClearThread();
  document.getElementById('fm-kaka-refresh').onclick = () => { agLoadTasks(); };
  document.querySelectorAll('#fm-kaka-suggest button').forEach(b => {
    b.onclick = () => {
      const kind = b.dataset.q;
      const q = kind === 'summary' ? t('terminal.fmQSummary', '总结这个文件在做什么，有哪些明显问题')
        :         kind === 'error' ? t('terminal.fmQError', '文件里出现的报错 / 异常怎么修？给出具体改法')
          : t('terminal.fmQRisk', '这段代码运行前有哪些风险要注意？');
      fmAsk(q, { needFile: true, force: 'answer' });
    };
  });

  // ==================== 文件助手：问答 + 任务（合并） ====================
  // 一个面板、一条对话流：提问由卡卡直接回答；要在这台机器上做事则落成任务，
  // 拆好步骤后逐条人工放行。前端不能直接提交命令，所有命令都由后端落库后等审批。
  const ag = { tasks: [], details: {}, expanded: new Set(), prompted: new Set(),
               timer: null, cwd: '', rel: '', pending: null, loaded: false };
  const agEl = id => document.getElementById(id);

  // 文件模式当前目录 → 任务上下文（派任务时随请求带上 cwd 与当前文件）
  function agSyncCwd() {
    ag.rel = fmState.cwdRel || '';
    ag.cwd = fmState.home ? fmAbs(ag.rel) : '';
  }

  function agStatusText(s) {
    const map = {
      planning: t('terminal.agentSt_planning', '规划中'),
      running: t('terminal.agentSt_running', '执行中'),
      awaiting: t('terminal.agentSt_awaiting', '等你确认'),
      pending: t('terminal.agentSt_pending', '待执行'),
      approved: t('terminal.agentSt_approved', '已批准'),
      rejected: t('terminal.agentSt_rejected', '已拒绝'),
      skipped: t('terminal.agentSt_skipped', '已跳过'),
      done: t('terminal.agentSt_done', '完成'),
      failed: t('terminal.agentSt_failed', '失败'),
      cancelled: t('terminal.agentSt_cancelled', '已取消'),
    };
    return map[s] || s;
  }

  function agIsLive(task) {
    return !!task && !['done', 'failed', 'cancelled'].includes(task.status);
  }

  function fmHintText() {
    return t('terminal.fmKakaHint',
      '问卡卡问题，或直接交代要在这台机器上做的事。涉及服务器的操作会先拆成步骤，每条命令都要你点「执行」才会跑。');
  }

  // 消息流里的任务卡：goal 气泡（历史任务） + 状态/步骤卡；同一任务只画一次
  function fmAppendTask(task, withGoal) {
    if (!task || !task.id) return;
    if (fmLog.querySelector('.fm-task[data-task="' + task.id + '"]')) return;
    const hint = fmLog.querySelector('.fm-kaka-hint');
    if (hint) hint.remove();
    const block = document.createElement('div');
    block.className = 'fm-task';
    block.dataset.task = String(task.id);
    if (withGoal && task.goal) {
      const row = document.createElement('div');
      row.className = 'fm-msg user';
      const tag = document.createElement('span');
      tag.className = 'fm-tag';
      tag.textContent = t('terminal.fmTagTask', '任务');
      const bubble = document.createElement('div');
      bubble.className = 'fm-bubble';
      bubble.setAttribute('data-i18n-raw', '');
      bubble.textContent = task.goal;
      row.appendChild(tag);
      row.appendChild(bubble);
      block.appendChild(row);
    }
    const card = document.createElement('div');
    card.className = 'fm-task-card';
    card.dataset.taskCard = String(task.id);
    card.setAttribute('data-i18n-raw', '');
    block.appendChild(card);
    fmLog.appendChild(block);
    agRenderTaskCard(task.id);
    fmLog.scrollTop = fmLog.scrollHeight;
  }

  function agRenderTaskCard(tid) {
    const card = fmLog.querySelector('.fm-task-card[data-task-card="' + tid + '"]');
    if (!card) return;
    const entry = ag.tasks.find(x => x.id === tid) || {};
    const detail = ag.details[tid];
    const task = Object.assign({}, entry, detail && detail.task ? detail.task : {});
    const steps = (detail && detail.steps) || [];
    const live = agIsLive(task);
    const expanded = live || ag.expanded.has(tid);
    const total = task.steps_total || steps.length;
    const done = detail
      ? steps.filter(s => ['done', 'failed', 'skipped', 'rejected'].includes(s.status)).length
      : (entry.steps_done || 0);
    const prog = total ? `<span class="agent-badge">${done}/${total}</span>` : '';
    const toggle = live ? '' :
      `<button type="button" class="agent-toggle" data-toggle="${tid}" aria-expanded="${expanded ? 'true' : 'false'}">` +
      esc(expanded ? t('terminal.fmTaskFold', '收起步骤') : t('terminal.fmTaskUnfold', '展开步骤')) +
      '</button>';
    const cancel = live
      ? `<button type="button" class="agent-toggle danger" data-cancel="${tid}">` +
        esc(t('terminal.agentCancel', '取消任务')) + '</button>'
      : '';
    let html = `<div class="agent-task-head">
      <span class="agent-badge ${esc(task.status || '')}">${esc(agStatusText(task.status || ''))}</span>
      <span class="agent-task-id">#${tid}</span>${prog}
      <span class="agent-task-grow"></span>${toggle}${cancel}
    </div>`;
    if (task.summary) html += `<div class="agent-finish">${esc(task.summary)}</div>`;
    if (expanded) {
      if (!steps.length) {
        if (live) html += `<div class="tiny faint agent-task-hint">` +
          esc(t('terminal.agentPlanningHint', '正在拆解目标…')) + '</div>';
      } else {
        html += steps.map(s => {
          const risk = s.risk === 'high'
            ? `<span class="agent-badge high">${esc(t('terminal.agentHigh', '高危'))}</span>`
            : s.risk === 'medium'
              ? `<span class="agent-badge medium">${esc(t('terminal.agentMedium', '中危'))}</span>` : '';
          const meta = [`#${(s.idx || 0) + 1}`, agStatusText(s.status)];
          if (s.exit_code != null) meta.push('exit ' + s.exit_code);
          const decide = s.status === 'awaiting'
            ? `<div class="agent-btns"><button type="button" class="btn primary sm" data-decide="${s.id}">` +
              esc(t('terminal.agentDecide', '处理这一步')) + '</button></div>'
            : '';
          const out = s.output ? `<pre class="agent-out">${esc(String(s.output).slice(-1500))}</pre>` : '';
          const note = s.decision_note ? `<div class="tiny faint">${esc(s.decision_note)}</div>` : '';
          return `<div class="agent-step">
            <div class="agent-step-meta">${esc(meta.join(' · '))}${risk}</div>
            <pre class="agent-cmd">${esc(s.command)}</pre>
            ${s.intent ? `<div class="tiny faint">${esc(s.intent)}</div>` : ''}
            ${note}${decide}${out}
          </div>`;
        }).join('');
      }
    }
    card.innerHTML = html;
    const toggleBtn = card.querySelector('[data-toggle]');
    if (toggleBtn) toggleBtn.onclick = async () => {
      if (ag.expanded.has(tid)) ag.expanded.delete(tid);
      else ag.expanded.add(tid);
      if (!ag.details[tid] && ag.expanded.has(tid)) await agLoadDetail(tid);
      else agRenderTaskCard(tid);
    };
    const cancelBtn = card.querySelector('[data-cancel]');
    if (cancelBtn) cancelBtn.onclick = () => agCancelTask(tid);
    card.querySelectorAll('[data-decide]').forEach(b => {
      b.onclick = () => {
        const s = steps.find(x => String(x.id) === b.dataset.decide);
        if (s) agOpenModal(s);
      };
    });
  }

  async function agLoadTasks() {
    try {
      const d = await api('/api/terminal/' + HOST.id + '/agent/tasks', { fresh: true });
      const list = (d.tasks || []).slice().sort((a, b) => a.id - b.id);   // 旧 → 新，跟对话顺序一致
      list.forEach(x => {
        const i = ag.tasks.findIndex(y => y.id === x.id);
        if (i >= 0) ag.tasks[i] = Object.assign({}, ag.tasks[i], x);
        else ag.tasks.push(x);
        fmAppendTask(x, true);
      });
      // 进行中的任务自动展开并拉详情；等你确认的步骤会弹确认框
      for (const x of list.filter(agIsLive)) {
        ag.expanded.add(x.id);
        await agLoadDetail(x.id);
      }
      agStartPoll();
    } catch (e) { /* 任务历史加载失败不影响问答 */ }
  }

  async function agLoadDetail(tid) {
    if (!tid) return;
    try {
      const d = await api('/api/terminal/' + HOST.id + '/agent/tasks/' + tid, { fresh: true });
      const data = d.data || null;
      if (!data || !data.task) return;
      ag.details[tid] = data;
      const i = ag.tasks.findIndex(x => x.id === tid);
      if (i >= 0) ag.tasks[i] = Object.assign({}, ag.tasks[i], data.task);
      else ag.tasks.push(data.task);
      agRenderTaskCard(tid);
      agMaybePrompt();
    } catch (e) { /* 任务被删或不属于本机，安静忽略 */ }
  }

  function agMaybePrompt() {
    if (fmState.mode !== 'files' || agEl('agent-modal').style.display !== 'none') return;
    for (const x of ag.tasks) {
      const d = ag.details[x.id];
      const s = ((d && d.steps) || []).find(y => y.status === 'awaiting');
      if (s && !ag.prompted.has(s.id)) {
        ag.prompted.add(s.id);
        agOpenModal(s);
        return;
      }
    }
  }

  function agOpenModal(step) {
    ag.pending = step;
    const high = step.risk === 'high';
    const why = (step.reasons || []).join('；');
    agEl('agent-modal-cmd').textContent = step.command;
    agEl('agent-modal-intent').textContent = step.intent || '';
    agEl('agent-modal-note').value = '';
    agEl('agent-modal-risk').textContent = high
      ? t('terminal.agentRiskHigh', '高危命令：在下面输入 yes 才能执行。') + (why ? ' ' + why : '')
      : why
        ? t('terminal.agentRiskWhy', '本地扫描提示：') + why
        : t('terminal.agentRiskNone', '本地扫描没发现明显风险，仍请确认路径与后果。');
    agEl('agent-modal-approve').disabled = high;
    agEl('agent-modal').style.display = 'flex';
    (high ? agEl('agent-modal-note') : agEl('agent-modal-approve')).focus();
  }

  function agCloseModal() {
    agEl('agent-modal').style.display = 'none';
    ag.pending = null;
  }

  // T35：三态确认弹窗也要能用键盘走完——Esc 视为拒绝，Tab 不跑到背后的终端
  document.addEventListener('keydown', e => {
    const box = agEl('agent-modal');
    if (!box || box.style.display === 'none') return;
    if (e.key === 'Escape') { e.preventDefault(); agDecide('reject'); return; }
    if (typeof trapDrawerFocus === 'function') trapDrawerFocus(box, e);
  });

  async function agDecide(act) {
    const step = ag.pending;
    if (!step) return;
    if (READ_ONLY) {           // 观察模式没有任何执行入口，连放行也不行
      agCloseModal();
      return toast(t('terminal.roNotice', '只读观察模式：输入已禁用'), true);
    }
    const tid = step.task_id;
    const note = agEl('agent-modal-note').value.trim();
    agCloseModal();
    try {
      await api('/api/terminal/' + HOST.id + '/agent/steps/' + step.id + '/' + act, {
        method: 'POST',
        body: { note: act === 'approve' ? '' : note },
      });
      toast(act === 'approve' ? t('terminal.agentApproved', '已放行，正在执行')
        : act === 'reject' ? t('terminal.agentRejected', '已拒绝，智能体重新规划')
          : t('terminal.agentSkipped', '已跳过，继续下一步'), false);
    } catch (e) {
      toast(e.message || String(e), true);
    }
    if (tid) agLoadDetail(tid);
  }

  async function agCancelTask(tid) {
    if (!tid) return;
    try {
      await api('/api/terminal/' + HOST.id + '/agent/tasks/' + tid + '/cancel', { method: 'POST' });
      toast(t('terminal.agentCancelled', '任务已取消'), false);
      agLoadDetail(tid);
    } catch (e) {
      toast(e.message || String(e), true);
    }
  }

  function agStartPoll() {
    if (ag.timer) return;
    ag.timer = setInterval(() => {
      if (fmState.mode !== 'files') return;
      ag.tasks.filter(agIsLive).forEach(t => agLoadDetail(t.id));
    }, 2000);
  }

  function agStopPoll() {
    if (ag.timer) { clearInterval(ag.timer); ag.timer = null; }
  }

  // 清空：只清当前画面里的问答与任务卡；后台任务记录仍在，可用右上角 ⟳ 重新拉回
  function fmClearThread() {
    agStopPoll();
    ag.tasks = [];
    ag.details = {};
    ag.expanded.clear();
    ag.prompted.clear();
    ag.loaded = true;
    fmLog.innerHTML = '<div class="fm-kaka-hint">' + esc(fmHintText()) + '</div>';
  }

  // 只读会话：仍然可以问卡卡，但不能派任务（后端也会拒绝）
  if (READ_ONLY) {
    const ro = agEl('fm-kaka-ro');
    if (ro) ro.classList.remove('hide');
  }

  agEl('agent-modal-skip').onclick = () => agDecide('skip');
  agEl('agent-modal-reject').onclick = () => agDecide('reject');
  agEl('agent-modal-approve').onclick = () => agDecide('approve');
  agEl('agent-modal-note').oninput = () => {
    if (ag.pending && ag.pending.risk === 'high') {
      agEl('agent-modal-approve').disabled = agEl('agent-modal-note').value.trim() !== 'yes';
    }
  };
  agEl('agent-modal').onclick = e => { if (e.target.id === 'agent-modal') agCloseModal(); };
  document.addEventListener('keydown', e => {
    if (agEl('agent-modal').style.display !== 'none' && e.key === 'Escape') agCloseModal();
  });

  // ==================== 启动 ====================
  fmUpdateHiddenBtn();
  fmSetNoFileHeader();
  fmSetCrumb('');
  fmSyncViewControls();
  setSide(sb.open);
  setMode(fmState.mode, true);
  newSession({ readOnly: READ_ONLY });
})();
