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
      try { s.fit.fit(); } catch (e) { /* 尺寸未知时忽略 */ }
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
    n = Number(n || 0);
    if (n >= 1048576) return (n / 1048576).toFixed(1) + 'M';
    if (n >= 1024) return Math.round(n / 1024) + 'K';
    return n + 'B';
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
      if (s) { try { s.fit.fit(); } catch (e) { } }
      onTab(sb.tab);
    } else {
      setTimeout(() => { const x = active(); if (x) { try { x.fit.fit(); } catch (e) { } } }, 240);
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
    if (which === 'files') { if (!sb.filesLoaded) { sb.filesLoaded = true; loadFiles(); } }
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
  // ==================== 文件上传 ====================
  const drop = document.getElementById('upload-drop');
  const fileInput = document.getElementById('upload-file');
  const uploadList = document.getElementById('upload-list');
  const btnUpload = document.getElementById('btn-upload');
  let picked = [];

  function renderPicked() {
    uploadList.innerHTML = '';
    picked.forEach(f => {
      const item = document.createElement('div');
      item.className = 'upload-item';
      item.innerHTML = '<span class="u-name">' + esc(f.name) + '</span>' +
        '<span class="u-state">' + (f.size / 1024).toFixed(0) + ' KB</span>';
      uploadList.appendChild(item);
    });
    btnUpload.disabled = picked.length === 0 || READ_ONLY;
  }

  function pickFiles(files) {
    picked = picked.concat(Array.from(files || []));
    renderPicked();
  }
  drop.onclick = () => fileInput.click();
  fileInput.onchange = () => { pickFiles(fileInput.files); fileInput.value = ''; };
  ['dragenter', 'dragover'].forEach(ev => drop.addEventListener(ev, e => {
    e.preventDefault(); drop.classList.add('drag');
  }));
  ['dragleave', 'drop'].forEach(ev => drop.addEventListener(ev, e => {
    e.preventDefault(); drop.classList.remove('drag');
  }));
  drop.addEventListener('drop', e => pickFiles(e.dataTransfer.files));

  btnUpload.onclick = async () => {
    if (!picked.length || READ_ONLY) return;
    btnUpload.disabled = true;
    const subdir = document.getElementById('upload-path').value.trim();
    for (let i = 0; i < picked.length; i++) {
      const f = picked[i];
      const fd = new FormData();
      fd.append('target_dir', subdir);
      fd.append('file', f, f.name);
      try {
        const d = await api('/api/terminal/' + HOST.id + '/upload', { method: 'POST', body: fd });
        if (!d.ok) throw new Error(d.error || '上传失败');
        toast(f.name + ' ' + t('terminal.uploaded', '已上传'), false);
      } catch (e) {
        toast(f.name + '：' + (e.message || t('terminal.uploadFail', '上传失败')), true);
      }
    }
    picked = [];
    renderPicked();
    if (sb.tab === 'files') loadFiles();
  };

  // ==================== 文件浏览 ====================
  const fileList = document.getElementById('file-list');
  const fileCrumb = document.getElementById('file-crumb');
  const preview = document.getElementById('file-preview');
  sb.cwd = '';
  sb.home = '';

  function fmtKb(n) {
    if (n >= 1048576) return (n / 1048576).toFixed(1) + 'M';
    if (n >= 1024) return Math.round(n / 1024) + 'K';
    return n + 'B';
  }

  async function loadFiles(path) {
    if (path !== undefined) sb.cwd = path;
    fileList.innerHTML = '<div class="side-empty">' + t('terminal.loading', '加载中…') + '</div>';
    try {
      const d = await api('/api/terminal/' + HOST.id + '/files?path=' + encodeURIComponent(sb.cwd || ''));
      if (!d.ok) throw new Error(d.error || '读取失败');
      sb.home = d.home || '';
      fileCrumb.textContent = (d.path || '~').replace(sb.home || '', '~');
      fileCrumb.title = d.path || '';
      fileList.innerHTML = '';
      if (!d.entries.length) {
        fileList.innerHTML = '<div class="side-empty">' + t('terminal.emptyDir', '空目录') + '</div>';
        return;
      }
      d.entries.forEach(en => {
        const row = document.createElement('div');
        row.className = 'file-row';
        row.innerHTML = '<span class="f-ico">' + (en.dir ? '▸' : '·') + '</span>' +
          '<span class="f-name' + (en.dir ? ' dir' : '') + '" title="' + esc(en.name) + '">' +
          esc(en.name) + '</span>' +
          '<span class="f-size">' + (en.dir ? '' : fmtKb(en.size)) + '</span>' +
          '<span class="f-acts">' +
          (en.dir ? '' : '<button class="f-act" data-dl="1" title="下载">↓</button>') +
          '<button class="f-act" data-cd="1" title="在终端里 cd">cd</button>' +
          '</div>';
        row.onclick = ev => {
          const abs = (d.path || sb.home || '') + '/' + en.name;
          if (en.dir) { loadFiles(abs.replace(sb.home, '') || ''); return; }
          if (ev.target.dataset.dl) {
            const tok = new URLSearchParams(location.search).get('token');
            window.open('/api/terminal/' + HOST.id + '/files/download?path=' +
              encodeURIComponent(abs.replace(sb.home, '') || '') + (tok ? '&token=' + encodeURIComponent(tok) : ''));
            return;
          }
          if (ev.target.dataset.cd) {
            insertCmd("cd '" + abs.replace(/'/g, "'\\''") + "'");
            return;
          }
          openPreview(abs.replace(sb.home, '') || '', en.name);
        };
        fileList.appendChild(row);
      });
    } catch (e) {
      fileList.innerHTML = '<div class="side-empty err">' + esc(e.message || '读取失败') + '</div>';
    }
  }

  async function openPreview(path, name) {
    preview.classList.remove('hide');
    document.getElementById('file-preview-name').textContent = name;
    document.getElementById('file-preview-body').textContent = t('terminal.loading', '加载中…');
    try {
      const d = await api('/api/terminal/' + HOST.id + '/files/preview?path=' +
        encodeURIComponent(path) + '&lines=120');
      document.getElementById('file-preview-body').textContent = d.ok
        ? (d.lines.join('\n') || t('terminal.emptyFile', '（空文件）'))
        : (d.error || '预览失败');
    } catch (e) {
      document.getElementById('file-preview-body').textContent = e.message || '预览失败';
    }
  }

  document.getElementById('btn-file-up').onclick = () => {
    if (!sb.cwd) return;
    const parts = sb.cwd.split('/').filter(Boolean);
    parts.pop();
    loadFiles(parts.length ? '/' + parts.join('/') : '');
  };
  document.getElementById('btn-file-refresh').onclick = () => loadFiles();
  document.getElementById('btn-preview-close').onclick = () => preview.classList.add('hide');

  // ==================== 进程面板 ====================
  const procList = document.getElementById('proc-list');
  const procsTime = document.getElementById('procs-time');

  function fmtTs(ts) {
    if (ts == null || ts === '') return '—';
    const n = typeof ts === 'number' ? ts
      : (/^\d+(\.\d+)?$/.test(String(ts)) ? Number(ts) : 0);
    if (!n) return String(ts).slice(0, 16);
    const d = new Date(n * 1000);
    const p = x => String(x).padStart(2, '0');
    return (d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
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
    procList.innerHTML = '';
    items.forEach(p => {
      const row = document.createElement('div');
      row.className = 'proc-item' + (String(p.pid) === String(pendingPid) ? ' hit' : '');
      row.innerHTML = '<div class="proc-top">' +
        '<span class="proc-pid">PID ' + esc(p.pid) + '</span>' +
        '<span class="proc-stat">' + esc(p.cpu) + ' / ' + esc(p.mem) + '</span>' +
        '</div>' +
        '<div class="proc-script" title="' + esc(p.command || '') + '">' +
        esc(p.script || p.command || '') + '</div>' +
        '<div class="proc-meta"><span>' + esc(p.elapsed || '') + '</span>' +
        '<button class="proc-act" data-cmd="1">' + t('terminal.showCmd', '命令') + '</button>' +
        '<button class="proc-act danger" data-kill="1">' +
        t('terminal.kill', '终止') + '</button></div>' +
        '<pre class="proc-cmd hide">' + esc(p.command || '') + '</pre>';
      row.querySelector('[data-cmd]').onclick = () => {
        row.querySelector('.proc-cmd').classList.toggle('hide');
      };
      row.querySelector('[data-kill]').onclick = () => killProc(p);
      procList.appendChild(row);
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

  function renderCmds() {
    const bi = document.getElementById('cmd-builtin');
    bi.innerHTML = '';
    BUILTIN_CMDS.forEach(c => {
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'cmd-item';
      row.innerHTML = '<span class="cmd-label">' + esc(c.label) + '</span>' +
        '<code class="cmd-value">' + esc(c.cmd) + '</code>';
      row.onclick = () => insertCmd(c.cmd);
      bi.appendChild(row);
    });

    const cu = document.getElementById('cmd-custom');
    const list = customCmds();
    cu.innerHTML = list.length ? '' : '<div class="side-empty">' +
      t('terminal.noCustomCmd', '还没有自定义命令，下面加一条') + '</div>';
    list.forEach((c, i) => {
      const row = document.createElement('div');
      row.className = 'cmd-item custom';
      row.innerHTML = '<span class="cmd-label">' + esc(c.label) + '</span>' +
        '<code class="cmd-value">' + esc(c.cmd) + '</code>' +
        '<button class="cmd-del" title="删除">×</button>';
      row.onclick = ev => {
        if (ev.target.classList.contains('cmd-del')) {
          list.splice(i, 1); saveCustomCmds(list); renderCmds(); return;
        }
        insertCmd(c.cmd);
      };
      cu.appendChild(row);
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
        method: 'POST', body: { question: q }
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
    if (sb.logs.timer) { clearInterval(sb.logs.timer); sb.logs.timer = null; }
  }

  function startLogPoll() {
    stopLogPoll();
    if (!sb.logs.runId) return;
    fetchLog();
    sb.logs.timer = setInterval(fetchLog, 2500);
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

  // ==================== 启动 ====================
  setSide(sb.open);
  newSession({ readOnly: READ_ONLY });
})();
