// 通用工具
function apiError(message, extra) {
  const e = new Error(message);
  if (extra) Object.assign(e, extra);
  return e;
}

const HTTP_FALLBACK = {
  400: '请求参数有误',
  401: '登录已失效，请重新登录',
  403: '没有权限执行该操作',
  404: '请求的资源不存在',
  409: '数据已被修改，请刷新后重试',
  413: '文件太大，超出上传上限',
  429: '请求太频繁，请稍后再试',
};

/* T36：GET 去重与短缓存。
   - 并发合并：同 URL 的 in-flight GET 共享一个 Promise（打开实验页时 metrics 会被
     初始化 / SSE onopen / summary 各触发一次，实际只发 1 个）
   - 短缓存：5 秒内重复 GET 直接命中，写操作成功后整体清空
   - 需要最新数据（轮询、SSE 触发的刷新）传 { fresh: true }，只合并、不吃缓存 */
const API_CACHE_TTL = 5000;
const _apiInflight = new Map();
const _apiCache = new Map();

function apiClearCache() { _apiCache.clear(); }

async function api(url, opts = {}) {
  const method = String(opts.method || 'GET').toUpperCase();
  const isGet = method === 'GET';
  const useCache = isGet && !opts.fresh && !opts.noCache;
  if (isGet) {
    if (useCache) {
      const hit = _apiCache.get(url);
      if (hit && Date.now() - hit.t < API_CACHE_TTL) return hit.data;
    }
    const waiting = _apiInflight.get(url);
    if (waiting) return waiting;
    const p = _apiFetch(url, opts);
    _apiInflight.set(url, p);
    p.then(data => {
      if (useCache) _apiCache.set(url, { t: Date.now(), data });
    }).catch(() => { /* 失败不入缓存，交给调用方 */ })
      .finally(() => { if (_apiInflight.get(url) === p) _apiInflight.delete(url); });
    return p;
  }
  // 写操作：成功后让所有读缓存失效（失败保持原状，避免把可用数据清掉）
  return _apiFetch(url, opts).then(data => { _apiCache.clear(); return data; });
}

async function _apiFetch(url, opts = {}) {
  const cfg = { headers: {}, ...opts };
  // 通过 ?token= 链接访问时（无 session），让 API 也带上 token
  const urlToken = new URLSearchParams(location.search).get('token');
  if (urlToken && !cfg.headers['Authorization']) cfg.headers['Authorization'] = 'Bearer ' + urlToken;
  // CSRF：写请求带上页面注入的 token（公开分享页没有 meta，跳过）
  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  if (csrfMeta && csrfMeta.content && !cfg.headers['X-CSRF-Token']) {
    cfg.headers['X-CSRF-Token'] = csrfMeta.content;
  }
  // FormData 必须原样交给 fetch，让浏览器自己带 multipart boundary；
  // 否则会被 JSON.stringify 成 {}，后端收到的是空文件列表。
  if (opts.body && typeof opts.body !== 'string' && !(opts.body instanceof FormData)) {
    cfg.body = JSON.stringify(opts.body);
    cfg.headers['Content-Type'] = 'application/json';
  }

  let r;
  try {
    r = await fetch(url, cfg);
  } catch (e) {
    // 断网 / 服务未启动 / 请求被中止：给可理解的文案，而不是 "Failed to fetch"
    if (e && e.name === 'AbortError') throw apiError('请求已取消', { status: 0, url, cause: e });
    throw apiError('网络请求失败，请检查网络或服务是否在运行', { status: 0, url, cause: e });
  }

  const requestId = r.headers.get('X-Request-ID') || '';
  const ct = r.headers.get('content-type') || '';
  let data = '';
  try {
    data = ct.includes('json') ? await r.json() : await r.text();
  } catch (e) {
    data = '';                                 // 空响应体 / 非法 JSON，不要因此掩盖状态码
  }

  if (r.ok) return data;

  let msg = (data && data.error) || HTTP_FALLBACK[r.status]
    || (r.status >= 500 ? '服务端出错了' : `请求失败 ${r.status}`);
  // T31：后端带稳定错误码时优先用译文，英文界面不再弹中文错误
  const code = data && data.code;
  if (code && window.I18n && typeof window.I18n.t === 'function') {
    const localized = window.I18n.t('err.' + code, '');
    if (localized && localized !== 'err.' + code) msg = localized;
  }
  let err = apiError(msg, { status: r.status, requestId, data, url });

  // 5xx：把 requestId 附在文案里，用户截图即可对到日志
  if (r.status >= 500 && requestId) {
    err = apiError(`${msg}（错误号 ${requestId.slice(0, 8)}）`,
      { status: r.status, requestId, data, url });
  }

  // 会话过期：回登录页并带上当前地址。auth 接口除外（密码错也是 401，不能跳走）
  const isAuthCall = url.indexOf('/api/auth/') === 0;
  if (r.status === 401 && !isAuthCall && !urlToken
      && !/^\/login/.test(location.pathname)) {
    location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);
  }
  throw err;
}

/* 全局兜底：没被调用方 catch 的错误至少留痕；未处理的 5xx 弹一次可定位的提示 */
(function () {
  if (window.__apiErrorBound) return;
  window.__apiErrorBound = true;

  // T26：前端错误自动上报。每次会话最多 5 条、同签名去重，避免把服务端刷爆；
  // 上报自身失败必须静默，否则会形成「错误 → 上报失败 → 再上报」的环。
  const _cliReports = new Set();
  function reportClientError(kind, message, stack, requestId) {
    try {
      const msg = String(message || '').slice(0, 300);
      if (!msg || _cliReports.size >= 5) return;
      const sig = kind + '|' + msg.slice(0, 120);
      if (_cliReports.has(sig)) return;
      _cliReports.add(sig);
      const headers = { 'Content-Type': 'application/json' };
      const meta = document.querySelector('meta[name="csrf-token"]');
      if (meta && meta.content) headers['X-CSRF-Token'] = meta.content;
      fetch('/api/client-error', {
        method: 'POST',
        headers,
        body: JSON.stringify({
          kind, message: msg,
          stack: String(stack || '').slice(0, 1200),
          request_id: requestId || '',
          url: location.pathname + location.search,
        }),
      }).catch(() => { /* 静默：上报失败不影响页面 */ });
    } catch (e) { /* 静默 */ }
  }
  window.reportClientError = reportClientError;

  window.addEventListener('unhandledrejection', (ev) => {
    const e = (ev && ev.reason) || {};
    if (typeof e.status === 'number') {
      // api() 抛出的错误：4xx 视为调用方该处理却没处理，只记日志不打扰用户
      console.error('[api] 未处理的请求错误', e.status, e.message, e.requestId || '');
      if (e.status >= 500) {
        reportClientError('api-5xx', e.message || ('HTTP ' + e.status), e.stack, e.requestId);
        if (typeof toast === 'function') {
          toast('服务端出错' + (e.requestId ? `（错误号 ${String(e.requestId).slice(0, 8)}）` : '')
            + '，请稍后重试', true);
        }
      }
      return;
    }
    console.error('[unhandledrejection]', ev && ev.reason);
    const err = (ev && ev.reason) || {};
    reportClientError('unhandledrejection', err.message || String(err), err.stack);
  });

  window.addEventListener('error', (ev) => {
    // 资源加载失败没有 message，跳过；脚本错误记一条便于排查
    if (!ev || !ev.message) return;
    console.error('[window.onerror]', ev.message, ev.filename, ev.lineno);
    reportClientError('window.onerror',
      ev.message + (ev.filename ? ` @ ${ev.filename}:${ev.lineno}` : ''), ev.error && ev.error.stack);
  });
})();

/* ---------- 通知：兼容 toast(msg, isErr)，支持队列 / 类型 / 操作按钮 ---------- */
let toastSeq = 0;
const activeToasts = new Map();
function toast(input, isErr = false) {
  const opt = (input && typeof input === 'object')
    ? input
    : { message: String(input ?? ''), type: isErr ? 'error' : 'info' };
  const host = document.getElementById('toast');
  if (!host || !opt.message) return null;
  const id = opt.id || ('t' + (++toastSeq));
  if (activeToasts.has(id)) activeToasts.get(id).dismiss();
  const type = opt.type || (isErr ? 'error' : 'info');
  const el = document.createElement('div');
  el.className = 'toast-item ' + type;
  el.setAttribute('role', type === 'error' ? 'alert' : 'status');
  const span = document.createElement('span');
  span.className = 'toast-msg';
  span.textContent = opt.message;
  el.appendChild(span);
  const item = {
    el, timer: null, dismissed: false,
    dismiss() {
      if (item.dismissed) return;
      item.dismissed = true;
      activeToasts.delete(id);
      if (item.timer) clearTimeout(item.timer);
      el.classList.remove('show');
      setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 220);
    }
  };
  if (opt.action && typeof opt.action.onClick === 'function') {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'toast-action';
    btn.textContent = opt.action.label || '操作';
    btn.onclick = () => { item.dismiss(); opt.action.onClick(); };
    el.appendChild(btn);
  }
  host.appendChild(el);
  requestAnimationFrame(() => el.classList.add('show'));
  const duration = opt.duration === undefined ? 2800 : opt.duration;
  if (duration > 0) {
    item.timer = setTimeout(item.dismiss, duration);
    el.addEventListener('mouseenter', () => { if (item.timer) clearTimeout(item.timer); });
    el.addEventListener('mouseleave', () => {
      if (!item.dismissed && duration > 0) item.timer = setTimeout(item.dismiss, 1200);
    });
  }
  activeToasts.set(id, item);
  while (host.children.length > 4) {
    const oldest = host.firstElementChild;
    const entry = Array.from(activeToasts.values()).find(x => x.el === oldest);
    if (entry) entry.dismiss(); else oldest.remove();
  }
  return item;
}

/* ---------- 保留滚动位置的刷新：避免常见操作后跳回页首 ---------- */
function reloadPreservingScroll() {
  try {
    sessionStorage.setItem('rekit-reload-scroll', String(window.scrollY || 0));
    const open = Array.from(document.querySelectorAll('[data-work-card].open')).map(c => c.dataset.workCard);
    sessionStorage.setItem('rekit-reload-open-cards', JSON.stringify(open));
  } catch (e) { /* noop */ }
  location.reload();
}
document.addEventListener('DOMContentLoaded', () => {
  try {
    const y = Number(sessionStorage.getItem('rekit-reload-scroll') || 0);
    sessionStorage.removeItem('rekit-reload-scroll');
    const raw = sessionStorage.getItem('rekit-reload-open-cards');
    sessionStorage.removeItem('rekit-reload-open-cards');
    const open = raw ? JSON.parse(raw) : [];
    if (open.length) document.dispatchEvent(new CustomEvent('rekit:restore-cards', { detail: { open } }));
    if (y > 0) requestAnimationFrame(() => window.scrollTo(0, y));
  } catch (e) { /* noop */ }
});

/* ---------- 统一危险操作确认（分级 / 后果清单 / 输入名称 / 焦点闭环） ---------- */
function confirmDanger(opts) {
  const o = typeof opts === 'string' ? { title: opts } : (opts || {});
  return new Promise(resolve => {
    const old = document.getElementById('danger-modal');
    if (old) old.remove();
    const wrap = document.createElement('div');
    wrap.id = 'danger-modal';
    wrap.className = 'danger-modal';
    wrap.setAttribute('role', 'dialog');
    wrap.setAttribute('aria-modal', 'true');
    wrap.setAttribute('aria-labelledby', 'danger-title');
    const consequences = (o.consequences || []).map(x => `<li>${esc(x)}</li>`).join('');
    // 需输入的文字用 <em> 包住：.field > span 会 text-transform:uppercase，
    // 而校验是严格匹配，大写显示会让用户照着敲却一直点不亮按钮。
    const inputHtml = o.requireText
      ? `<label class="field danger-require"><span>请输入「<em>${esc(o.requireText)}</em>」以确认</span><input type="text" id="danger-input" autocomplete="off"></label>`
      : '';
    wrap.innerHTML = `<div class="card danger-card">
      <div class="sec-head"><div class="sec-title" id="danger-title">${esc(o.title || '请确认')}</div></div>
      <div class="card-pad">
        ${o.message ? `<p class="hint">${esc(o.message)}</p>` : ''}
        ${consequences ? `<ul class="danger-list">${consequences}</ul>` : ''}
        ${inputHtml}
        <div class="danger-actions">
          <button type="button" class="btn" id="danger-cancel">${esc(o.cancelText || '取消')}</button>
          <button type="button" class="btn ${o.level === 'warn' ? '' : 'btn-danger-action'}" id="danger-ok" ${o.requireText ? 'disabled' : ''}>${esc(o.confirmText || '确认')}</button>
        </div>
      </div>
    </div>`;
    document.body.appendChild(wrap);
    window.dispatchEvent(new CustomEvent('i18n:repaint', { detail: { el: wrap } }));
    const trigger = document.activeElement;
    const okBtn = wrap.querySelector('#danger-ok');
    const input = wrap.querySelector('#danger-input');
    if (input) input.oninput = () => { okBtn.disabled = input.value.trim() !== o.requireText; };
    let done = false;
    const focusables = () => Array.from(wrap.querySelectorAll('button:not([disabled]), input:not([disabled])'));
    function finish(value) {
      if (done) return;
      done = true;
      document.removeEventListener('keydown', onKey);
      wrap.remove();
      if (trigger && document.contains(trigger) && trigger.focus) trigger.focus();
      const body = {
        action: o.auditAction ? (value ? o.auditAction : o.auditAction + '_cancel') : (value ? 'ui_confirm' : 'ui_cancel'),
        detail: { title: o.title || '', level: o.level || 'danger', requireText: o.requireText || '' }
      };
      if (o.experimentId) body.experiment_id = Number(o.experimentId);
      if (value || o.auditCancel) {
        api('/api/audit', { method: 'POST', body })
          .catch(e => console.debug('[audit] 上报失败', e && e.message));
      }
      resolve(value);
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); finish(false); return; }
      if (e.key === 'Tab') {
        const f = focusables();
        if (!f.length) return;
        if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
        else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
      }
    }
    document.addEventListener('keydown', onKey);
    wrap.addEventListener('click', e => { if (e.target === wrap) finish(false); });
    wrap.querySelector('#danger-cancel').onclick = () => finish(false);
    okBtn.onclick = () => finish(true);
    setTimeout(() => (input || okBtn).focus(), 30);
  });
}

/* ---------- 文本输入弹窗：替代 prompt，走统一焦点与 i18n 重绘 ---------- */
function askInput(opts) {
  const o = typeof opts === 'string' ? { title: opts } : (opts || {});
  return new Promise(resolve => {
    const old = document.getElementById('input-modal');
    if (old) old.remove();
    const wrap = document.createElement('div');
    wrap.id = 'input-modal';
    wrap.className = 'danger-modal';
    wrap.setAttribute('role', 'dialog');
    wrap.setAttribute('aria-modal', 'true');
    wrap.setAttribute('aria-labelledby', 'input-modal-title');
    wrap.innerHTML = `<div class="card danger-card">
      <div class="sec-head"><div class="sec-title" id="input-modal-title">${esc(o.title || '请输入')}</div></div>
      <div class="card-pad">
        ${o.message ? `<p class="hint">${esc(o.message)}</p>` : ''}
        <label class="field"><span>${esc(o.label || '内容')}</span>
          <input type="text" id="input-modal-field" value="${esc(o.value || '')}" placeholder="${esc(o.placeholder || '')}" autocomplete="off">
        </label>
        <div class="danger-actions">
          <button type="button" class="btn" id="input-modal-cancel">${esc(o.cancelText || '取消')}</button>
          <button type="button" class="btn primary" id="input-modal-ok">${esc(o.confirmText || '确认')}</button>
        </div>
      </div>
    </div>`;
    document.body.appendChild(wrap);
    const trigger = document.activeElement;
    const field = wrap.querySelector('#input-modal-field');
    const ok = wrap.querySelector('#input-modal-ok');
    let done = false;
    const focusables = () => Array.from(wrap.querySelectorAll('button:not([disabled]), input:not([disabled])'));
    function finish(value) {
      if (done) return;
      done = true;
      document.removeEventListener('keydown', onKey);
      wrap.remove();
      if (trigger && document.contains(trigger) && trigger.focus) trigger.focus();
      resolve(value);
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); finish(null); return; }
      if (e.key === 'Enter') { e.preventDefault(); finish(field.value.trim()); return; }
      if (e.key === 'Tab') {
        const f = focusables();
        if (!f.length) return;
        if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
        else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
      }
    }
    document.addEventListener('keydown', onKey);
    wrap.addEventListener('click', e => { if (e.target === wrap) finish(null); });
    wrap.querySelector('#input-modal-cancel').onclick = () => finish(null);
    ok.onclick = () => finish(field.value.trim());
    window.dispatchEvent(new CustomEvent('i18n:repaint', { detail: { el: wrap } }));
    setTimeout(() => { field.focus(); field.select(); }, 30);
  });
}

/* ---------- 可撤销执行：延迟窗口内可取消，离开页面立即执行 ---------- */
function runUndoable(message, fn, options = {}) {
  const duration = options.duration || 5000;
  let cancelled = false, finished = false;
  const handle = toast({
    message, type: 'warn', duration,
    action: {
      label: options.undoLabel || '撤销',
      onClick: () => {
        cancelled = true;
        api('/api/audit', {
          method: 'POST',
          body: { action: options.auditAction || 'ui_undo', detail: { message } }
        }).catch(e => console.debug('[audit] 上报失败', e && e.message));
        if (typeof options.onCancel === 'function') options.onCancel();
        toast(options.cancelMessage || '已取消');
      }
    }
  });
  const execute = () => {
    if (finished || cancelled) return;
    finished = true;
    if (handle) handle.dismiss();
    return Promise.resolve(fn()).catch(e => toast(e.message, true));
  };
  const timer = setTimeout(execute, duration);
  const onHide = () => {
    if (finished || cancelled) return;
    clearTimeout(timer);
    execute();
  };
  window.addEventListener('pagehide', onHide, { once: true });
  return {
    cancel() {
      cancelled = true;
      clearTimeout(timer);
      window.removeEventListener('pagehide', onHide);
      if (handle) handle.dismiss();
    }
  };
}

/* ---------- 抽屉焦点：记录触发按钮、Tab 陷阱、关闭归还焦点 ---------- */
let drawerTrigger = null;
function rememberDrawerFocus() { drawerTrigger = document.activeElement; }
function restoreDrawerFocus() {
  const t = drawerTrigger;
  drawerTrigger = null;
  if (t && document.contains(t) && t.focus) t.focus();
}
function trapDrawerFocus(panel, e) {
  if (!panel || e.key !== 'Tab') return;
  // 抽屉用 .open，弹窗用 display；两者只要不可见就不拦截
  const visible = panel.classList.contains('open')
    || (panel.offsetParent !== null && getComputedStyle(panel).display !== 'none');
  if (!visible) return;
  const f = Array.from(panel.querySelectorAll(
    'button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'
  )).filter(x => x.offsetParent !== null);
  if (!f.length) return;
  if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
  else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
}

/* I6：与 CSS prefers-reduced-motion 保持一致，JS 平滑滚动走同一判定 */
function scrollAnim() {
  try {
    return (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches)
      ? 'auto' : 'smooth';
  } catch (e) { return 'smooth'; }
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

/* T32：全站唯一的格式化入口。各页面的局部实现一律改调这里，
   避免 M/D、MM-DD、YYYY-MM-DD 三套日期格式与两套字节格式并存。 */
const fmt = {
  _toDate(ts) {
    if (ts === null || ts === undefined || ts === '') return null;
    const d = new Date(Number(ts) * 1000);
    return isNaN(d.getTime()) ? null : d;
  },
  _p: n => String(n).padStart(2, '0'),
  /** M/D HH:MM —— 列表、日志、事件时间线 */
  time(ts) {
    const d = this._toDate(ts);
    if (!d) return '—';
    return `${d.getMonth() + 1}/${this._p(d.getDate())} ${this._p(d.getHours())}:${this._p(d.getMinutes())}`;
  },
  /** YYYY-MM-DD HH:MM —— 预算、结算、审计等需要年份的场合 */
  date(ts) {
    const d = this._toDate(ts);
    if (!d) return '—';
    return `${d.getFullYear()}-${this._p(d.getMonth() + 1)}-${this._p(d.getDate())} `
      + `${this._p(d.getHours())}:${this._p(d.getMinutes())}`;
  },
  /** MM-DD HH:MM —— 窄列（进程面板等） */
  short(ts) {
    const d = this._toDate(ts);
    if (!d) return '—';
    return `${this._p(d.getMonth() + 1)}-${this._p(d.getDate())} ${this._p(d.getHours())}:${this._p(d.getMinutes())}`;
  },
  /** 时长：2h3m / 5m12s / 8s */
  dur(sec) {
    if (!sec || sec < 0) return '—';
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
    if (h > 0) return `${h}h${m}m`;
    if (m > 0) return `${m}m${s}s`;
    return `${s}s`;
  },
  /** 指标值：>=1000 取整，>=1 保留 3 位，更小的用 4 位或科学计数 */
  num(v) {
    if (v === null || v === undefined) return '—';
    const a = Math.abs(Number(v));
    if (!isFinite(a)) return String(v);
    if (a >= 1000) return Number(v).toFixed(0);
    if (a >= 1) return Number(v).toFixed(3);
    if (a >= 0.001) return Number(v).toFixed(4);
    return Number(v).toExponential(2);
  },
  /** 计数：带千分位，1,234 */
  count(n) { return Number(n || 0).toLocaleString(); },
  /** 字节：1.2M / 340K / 12B */
  bytes(n) {
    n = Number(n || 0);
    if (n >= 1048576) return (n / 1048576).toFixed(1) + 'M';
    if (n >= 1024) return Math.round(n / 1024) + 'K';
    return n + 'B';
  },
};

// 历史调用点（experiment.js / index.js 等）继续可用
function fmtTime(ts) { return fmt.time(ts); }
function fmtDuration(sec) { return fmt.dur(sec); }

/* T11：可见时才跑的轮询器。页面隐藏即停（省掉后台标签页的无效请求），
   重新可见时立刻补一次再恢复，用法与 setInterval 接近：
     const timer = everyVisible(fetchLog, 2500);
     timer.stop();  // 等价于 clearInterval
   注意：需要常驻的保活类定时器（如终端心跳）不要用它。 */
function everyVisible(fn, ms, opts = {}) {
  let id = null;
  const tick = () => { try { fn(); } catch (e) { console.error(e); } };
  const start = () => { if (id === null && !document.hidden) id = setInterval(tick, ms); };
  const stop = () => { if (id !== null) { clearInterval(id); id = null; } };
  const onVis = () => {
    if (document.hidden) { stop(); return; }
    if (opts.immediate !== false) tick();
    start();
  };
  document.addEventListener('visibilitychange', onVis);
  if (!document.hidden) {
    if (opts.immediate !== false) tick();
    start();
  }
  return { stop, start, get running() { return id !== null; } };
}

/* T13：按 key 复用的增量渲染。列表刷新时不再整段 innerHTML 重建，
   已有行就地更新（滚动位置、文本选区、焦点都不丢），只增删真正变化的行。
     renderList(box, items, it => it.id, (item, node) => node或新节点)
   - key 可以是函数，也可以是字段名
   - renderRow(item, node) 要么返回一个新节点，要么就地改 node 后原样返回
   - 返回值里带统计，便于调试 */
function renderList(container, items, key, renderRow, opts = {}) {
  const keyOf = typeof key === 'function' ? key : (it, i) => (it && it[key] != null ? it[key] : i);
  // 有数据时清掉空态占位（没有 data-key 的子节点）
  if (items && items.length) {
    Array.prototype.slice.call(container.children).forEach(n => {
      if (!n.dataset || n.dataset.key == null) n.remove();
    });
  }
  const existing = new Map();
  Array.prototype.forEach.call(container.children, node => {
    if (node.dataset && node.dataset.key != null) existing.set(node.dataset.key, node);
  });
  const keep = new Set();
  const stat = { added: 0, updated: 0, moved: 0, removed: 0 };
  let prev = null;
  (items || []).forEach((item, i) => {
    const k = String(keyOf(item, i));
    keep.add(k);
    let node = existing.get(k);
    let fresh = false;
    if (node) {
      const r = renderRow(item, node, i);
      if (r && r !== node) { container.replaceChild(r, node); node = r; }
      stat.updated++;
    } else {
      node = renderRow(item, null, i);
      if (!node) return;
      fresh = true;
      stat.added++;
    }
    node.dataset.key = k;
    const anchor = prev ? prev.nextSibling : container.firstChild;
    if (anchor !== node) { container.insertBefore(node, anchor); if (!fresh) stat.moved++; }
    prev = node;
  });
  existing.forEach((node, k) => {
    if (!keep.has(k)) { node.remove(); stat.removed++; }
  });
  if (opts.onEnd) opts.onEnd(stat);
  return stat;
}

// 状态徽章（文案走 i18n 字典，中文为默认）
const STATUS_CLASS = {
  draft: 'idle', planned: 'idle', coded: 'idle',
  running: 'run', uploading: 'run', setup: 'run', pending: 'run',
  done: 'ok', finished: 'ok', failed: 'err', lost: 'err', stopped: 'warn',
};
function statusLabel(st) {
  // done / finished 是同一终态的两种历史写法，前端统一显示为「已完成」
  if (st === 'finished') st = 'done';
  const t = (window.I18n && I18n.t) || ((k, f) => f);
  return t('status.' + (st || 'unknown'), st || t('status.unknown', '未知'));
}
function statusBadge(st) {
  const cls = STATUS_CLASS[st] || 'idle';
  return `<span class="badge ${cls}"><i class="dot"></i>${esc(statusLabel(st))}</span>`;
}

// 极简 canvas 折线图
function drawLine(canvas, pts, opts = {}) {
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth, H = opts.height || 72;
  canvas.width = W * dpr; canvas.height = H * dpr;
  canvas.style.height = H + 'px';
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);
  if (!pts || pts.length < 2) return;

  const pad = { l: 2, r: 2, t: 6, b: 6 };
  const ys = pts.map(p => p.v);
  let min = Math.min(...ys), max = Math.max(...ys);
  if (max - min < 1e-9) { max += 1; min -= 1; }
  const span = max - min;
  const x = i => pad.l + (i / (pts.length - 1)) * (W - pad.l - pad.r);
  const y = v => pad.t + (1 - (v - min) / span) * (H - pad.t - pad.b);

  // 网格（发丝线，别抢曲线）
  ctx.strokeStyle = '#E9E7DE'; ctx.lineWidth = 1;
  for (let i = 0; i <= 2; i++) {
    const yy = pad.t + (i / 2) * (H - pad.t - pad.b);
    ctx.beginPath(); ctx.moveTo(pad.l, yy); ctx.lineTo(W - pad.r, yy); ctx.stroke();
  }

  // 面积
  const color = opts.color || '#0F5F46';
  const grad = ctx.createLinearGradient(0, 0, 0, H);
  grad.addColorStop(0, color + '22');
  grad.addColorStop(1, color + '00');
  ctx.beginPath();
  ctx.moveTo(x(0), y(pts[0].v));
  pts.forEach((p, i) => ctx.lineTo(x(i), y(p.v)));
  ctx.lineTo(x(pts.length - 1), H - pad.b);
  ctx.lineTo(x(0), H - pad.b);
  ctx.closePath(); ctx.fillStyle = grad; ctx.fill();

  // 线
  ctx.beginPath();
  ctx.moveTo(x(0), y(pts[0].v));
  pts.forEach((p, i) => ctx.lineTo(x(i), y(p.v)));
  ctx.strokeStyle = color; ctx.lineWidth = 1.6; ctx.lineJoin = 'round'; ctx.stroke();

  // 末点
  const last = pts[pts.length - 1];
  ctx.beginPath();
  ctx.arc(x(pts.length - 1), y(last.v), 2.6, 0, Math.PI * 2);
  ctx.fillStyle = color; ctx.fill();
}

// 刻度标签：短、可读，避免 0.912345 这种长串
function tickText(v) {
  if (!isFinite(v)) return '';
  const a = Math.abs(v);
  if (a >= 10000) return (v / 1000).toFixed(1) + 'k';
  if (a >= 100) return v.toFixed(0);
  return String(parseFloat(v.toFixed(3)));
}

function chartTipOf(canvas) {
  const host = canvas.closest('.chart-box') || canvas.parentElement;
  if (!host) return null;
  host.classList.add('has-tip');
  let tip = host.querySelector('.chart-tip');
  if (!tip) {
    tip = document.createElement('div');
    tip.className = 'chart-tip';
    tip.style.display = 'none';
    host.appendChild(tip);
  }
  return tip;
}

// A4：多序列叠加（同一指标的多次 run 共用一张画布，颜色 + 图例区分）
// 入参 series: [{label, color, points: [{x, y, run?, mid?}]}]
// opts: {height, band:{x,mean,lo,hi}, area, xUnit:'step'|'s', metricName, eid}
function drawLines(canvas, series, opts = {}) {
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth, H = opts.height || 96;
  canvas.width = W * dpr; canvas.height = H * dpr;
  canvas.style.height = H + 'px';
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);
  const list = (series || []).filter(s => (s.points || []).length);
  const band = opts.band && opts.band.x && opts.band.x.length > 1 ? opts.band : null;
  const all = list.flatMap(s => s.points || []);
  const tip = chartTipOf(canvas);
  if (tip) tip.style.display = 'none';
  if (all.length < 2) {
    canvas.onpointermove = canvas.onpointerleave = canvas.onclick = null;
    return;
  }

  const labeled = W >= 150;
  const pad = { l: labeled ? 40 : 4, r: labeled ? 12 : 4, t: 9, b: labeled ? 15 : 6 };
  const xs = all.map(p => p.x).concat(band ? band.x : []);
  const ys = all.map(p => p.y).concat(band ? band.hi.concat(band.lo) : []);
  let xmin = Math.min(...xs), xmax = Math.max(...xs);
  let ymin = Math.min(...ys), ymax = Math.max(...ys);
  if (xmax - xmin < 1e-9) xmax = xmin + 1;
  if (ymax - ymin < 1e-9) { ymax += 1; ymin -= 1; }
  const yspan = ymax - ymin;
  const px = v => pad.l + ((v - xmin) / (xmax - xmin)) * (W - pad.l - pad.r);
  const py = v => pad.t + (1 - (v - ymin) / yspan) * (H - pad.t - pad.b);

  // 网格 + Y 轴刻度
  ctx.strokeStyle = '#E9E7DE'; ctx.lineWidth = 1;
  ctx.font = '9px ui-monospace, SFMono-Regular, Menlo, monospace';
  ctx.fillStyle = '#9A9585';
  ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
  for (let i = 0; i <= 2; i++) {
    const t = i / 2;
    const yy = pad.t + t * (H - pad.t - pad.b);
    ctx.beginPath(); ctx.moveTo(pad.l, yy); ctx.lineTo(W - pad.r, yy); ctx.stroke();
    if (labeled) {
      const val = ymax - t * yspan;
      ctx.fillText(tickText(val), pad.l - 5, yy);
    }
  }
  // X 轴起止标签
  if (labeled) {
    ctx.textBaseline = 'top';
    ctx.textAlign = 'left';
    const u = opts.xUnit === 's' ? 's' : '';
    ctx.fillText(tickText(xmin) + u, pad.l, H - pad.b + 3);
    ctx.textAlign = 'right';
    ctx.fillText(tickText(xmax) + u, W - pad.r, H - pad.b + 3);
  }

  // 均值带（±1σ）：多 run 时才有
  if (band) {
    ctx.beginPath();
    band.x.forEach((xv, i) => (i ? ctx.lineTo(px(xv), py(band.hi[i])) : ctx.moveTo(px(xv), py(band.hi[i]))));
    for (let i = band.x.length - 1; i >= 0; i--) ctx.lineTo(px(band.x[i]), py(band.lo[i]));
    ctx.closePath();
    ctx.fillStyle = 'rgba(15,95,70,.10)'; ctx.fill();
    ctx.beginPath();
    band.x.forEach((xv, i) => (i ? ctx.lineTo(px(xv), py(band.mean[i])) : ctx.moveTo(px(xv), py(band.mean[i]))));
    ctx.setLineDash([3, 3]); ctx.strokeStyle = 'rgba(15,95,70,.45)'; ctx.lineWidth = 1; ctx.stroke();
    ctx.setLineDash([]);
  }

  list.forEach((s, si) => {
    const pts = s.points || [];
    if (pts.length < 2) return;
    const color = s.color || '#0F5F46';
    // 单条曲线时铺面积，多曲线时保持干净
    if (opts.area && list.length === 1) {
      const grad = ctx.createLinearGradient(0, 0, 0, H);
      grad.addColorStop(0, color + '22');
      grad.addColorStop(1, color + '00');
      ctx.beginPath();
      ctx.moveTo(px(pts[0].x), py(pts[0].y));
      pts.forEach(p => ctx.lineTo(px(p.x), py(p.y)));
      ctx.lineTo(px(pts[pts.length - 1].x), H - pad.b);
      ctx.lineTo(px(pts[0].x), H - pad.b);
      ctx.closePath(); ctx.fillStyle = grad; ctx.fill();
    }
    ctx.beginPath();
    pts.forEach((p, i) => (i ? ctx.lineTo(px(p.x), py(p.y)) : ctx.moveTo(px(p.x), py(p.y))));
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5; ctx.lineJoin = 'round'; ctx.stroke();
    const last = pts[pts.length - 1];
    ctx.beginPath(); ctx.arc(px(last.x), py(last.y), 2.2, 0, Math.PI * 2);
    ctx.fillStyle = color; ctx.fill();
  });

  // 悬停：最近点 + 浮层（带 run 号可点回运行）
  const xfmt = v => (opts.xUnit === 's' ? v.toFixed(1) + 's' : String(Math.round(v)));
  const yfmt = v => String(parseFloat(Number(v).toFixed(4)));
  let hideTimer = null;
  const hide = () => { if (tip) tip.style.display = 'none'; };
  canvas.onpointerleave = () => { hideTimer = setTimeout(hide, 160); };
  if (tip) {
    tip.onpointerenter = () => { if (hideTimer) clearTimeout(hideTimer); };
    tip.onpointerleave = () => { hideTimer = setTimeout(hide, 120); };
  }
  canvas.onpointermove = ev => {
    if (hideTimer) { clearTimeout(hideTimer); hideTimer = null; }
    const mx = ev.offsetX;
    let best = null;
    list.forEach(s => (s.points || []).forEach(p => {
      const dx = Math.abs(px(p.x) - mx);
      if (dx <= 9 && (!best || dx < best.dx)) best = { dx, p, s, cx: px(p.x), cy: py(p.y) };
    }));
    if (!best || !tip) { hide(); canvas.style.cursor = 'default'; return; }
    canvas.style.cursor = 'crosshair';
    const p = best.p;
    const label = best.s.label || opts.metricName || '值';
    const link = p.run && opts.eid
      ? `<a class="chart-tip-go" href="/exp/${opts.eid}#run-${p.run}">查看 #${esc(p.run)} →</a>`
      : '';
    tip.innerHTML = `<div class="chart-tip-x">${esc(label)} · ${opts.xUnit === 's' ? 't=' : 'step '}${xfmt(p.x)}</div>
      <div class="chart-tip-v">${esc(opts.metricName || '')} <b>${yfmt(p.y)}</b></div>${link}`;
    tip.style.display = 'block';
    const host = tip.parentElement;
    const bx = canvas.offsetLeft + mx, by = canvas.offsetTop + my;
    const maxLeft = Math.max(4, host.clientWidth - tip.offsetWidth - 6);
    tip.style.left = Math.min(maxLeft, Math.max(4, bx + 12)) + 'px';
    tip.style.top = Math.max(4, by - tip.offsetHeight - 10) + 'px';
  };

  // U9：图右上角挂一个 PNG 导出按钮。canvas 每次重绘都是新的，按钮跟着重建
  const box = canvas.closest('.chart-box');
  if (box) {
    box.querySelectorAll('.chart-exp').forEach(b => b.remove());
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chart-exp';
    btn.title = '导出这张图（PNG）';
    btn.textContent = 'PNG';
    btn.addEventListener('click', ev => {
      ev.stopPropagation();
      if (typeof window.exportCanvasPng === 'function') {
        window.exportCanvasPng(canvas, opts.metricName || 'chart');
      }
    });
    box.appendChild(btn);
  }
}

// U9：canvas 图导出 PNG。矢量图走「论文素材包」里的 figures/
function exportCanvasPng(canvas, name) {
  if (!canvas || typeof canvas.toBlob !== 'function') return;
  canvas.toBlob(blob => {
    if (!blob) { toast('导出失败：画布还是空的', true); return; }
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `${String(name || 'chart').replace(/[^\w.-]+/g, '_') || 'chart'}.png`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    toast('已导出 PNG；要矢量图请用「论文素材包」里的 figures/');
  }, 'image/png');
}

// ---------------- 卡卡助手：可爱形象 + 多轮对话抽屉 ----------------
(function initKakaBuddy() {
  const buddy = document.getElementById('kaka-buddy');
  const pop = document.getElementById('kaka-pop');
  const overlay = document.getElementById('kaka-overlay');
  if (!buddy || !pop || !overlay) return;
  const bubble = document.getElementById('kaka-bubble');
  const log = document.getElementById('kaka-chat-log');
  const input = document.getElementById('kaka-pop-input');
  const sendBtn = document.getElementById('kaka-pop-send');
  const intro = log ? log.innerHTML : '';
  const path = location.pathname;
  const expMatch = path.match(/\/exp\/(\d+)/);
  const projMatch = path.match(/\/project\/(\d+)/);
  const scope = expMatch ? `exp:${expMatch[1]}`
    : projMatch ? `project:${projMatch[1]}` : 'global';
  let bubbleTimer, loading = false, historyLoaded = false;
  let activeConvId = null;         // 当前会话（由左侧 SuperAgent 设定）
  let selectedSkills = null;       // null=全部启用；数组=本次对话指定技能
  const sessionsBox = document.getElementById('kaka-sessions');
  const skillsBox = document.getElementById('kaka-skills');
  const skillsBtn = document.getElementById('kaka-skills-btn');
  const usageBox = document.getElementById('kaka-usage');
  const usageText = document.getElementById('kaka-usage-text');
  const usageFill = document.getElementById('kaka-usage-fill');
  const usageNote = document.getElementById('kaka-usage-note');
  const topicBar = document.getElementById('kaka-topic-bar');
  const ctxPanel = document.getElementById('kaka-ctx-panel');

  // 卡卡皮肤：经典 / 圣诞 / 新年。存本机 localStorage，所有页面共用同一套。
  const SKIN_KEY = 'rekit-kaka-skin';
  const SKIN_NAMES = { classic: '经典', christmas: '圣诞', newyear: '新年' };
  const skinBtn = document.getElementById('kaka-skin-btn');
  const skinPanel = document.getElementById('kaka-skins');
  const skinOpts = skinPanel ? Array.from(skinPanel.querySelectorAll('[data-kaka-skin-opt]')) : [];

  function activeSkin() {
    const v = document.documentElement.getAttribute('data-kaka-skin');
    return SKIN_NAMES[v] ? v : 'classic';
  }
  function paintSkinChoice(name) {
    skinOpts.forEach(btn => {
      btn.setAttribute('aria-pressed', btn.getAttribute('data-kaka-skin-opt') === name ? 'true' : 'false');
    });
  }
  function applySkin(name) {
    name = SKIN_NAMES[name] ? name : 'classic';
    const changed = name !== activeSkin();
    document.documentElement.setAttribute('data-kaka-skin', name);
    try { localStorage.setItem(SKIN_KEY, name); } catch (e) { /* 隐私模式忽略 */ }
    paintSkinChoice(name);
    if (changed) toast('已切换为「' + SKIN_NAMES[name] + '」皮肤');
  }
  function toggleSkins(show) {
    if (!skinPanel) return;
    const open = show === undefined ? skinPanel.hidden : !!show;
    skinPanel.hidden = !open;
    if (skinBtn) {
      skinBtn.classList.toggle('on', open);
      skinBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    if (open) paintSkinChoice(activeSkin());
  }
  // 底部卡片 / 其它入口可直接唤出「换肤」面板，不用先找按钮
  document.addEventListener('kaka:open-skins', () => {
    setOpen(true);
    setTimeout(() => toggleSkins(true), 80);
  });
  if (skinPanel && skinBtn) {
    paintSkinChoice(activeSkin());
    skinBtn.addEventListener('click', () => {
      const willOpen = skinPanel.hidden;
      if (willOpen) {
        if (skillsBox) skillsBox.style.display = 'none';
        if (sessionsBox) sessionsBox.style.display = 'none';
      }
      toggleSkins(willOpen);
    });
    skinOpts.forEach(btn => btn.addEventListener('click', () => {
      applySkin(btn.getAttribute('data-kaka-skin-opt'));
    }));
    document.addEventListener('click', e => {
      if (skinPanel.hidden) return;
      if (skinPanel.contains(e.target) || skinBtn.contains(e.target)) return;
      toggleSkins(false);
    });
    // 多标签页同步：另一个标签换了皮肤，这里也立刻跟上
    window.addEventListener('storage', e => {
      if (e.key !== SKIN_KEY) return;
      const next = SKIN_NAMES[e.newValue] ? e.newValue : 'classic';
      document.documentElement.setAttribute('data-kaka-skin', next);
      paintSkinChoice(next);
    });
  }

  function say(text) {
    bubble.textContent = text;
    buddy.classList.add('speaking');
    clearTimeout(bubbleTimer);
    bubbleTimer = setTimeout(() => buddy.classList.remove('speaking'), 2400);
  }

  function setOpen(open) {
    const wasOpen = pop.classList.contains('open');
    if (open && !wasOpen) rememberDrawerFocus();
    if (!open && wasOpen) restoreDrawerFocus();
    pop.classList.toggle('open', open);
    overlay.classList.toggle('open', open);
    buddy.setAttribute('aria-expanded', open ? 'true' : 'false');
    pop.setAttribute('aria-hidden', open ? 'false' : 'true');
    buddy.classList.toggle('active', open);
    if (!open) toggleSkins(false);
    // 与左侧 SuperAgent 互斥：打开卡卡时隐藏 SA 入口，关闭时恢复
    const saBuddy = document.getElementById('sa-buddy');
    if (saBuddy) { saBuddy.classList.toggle('inactive', open); saBuddy.inert = open; saBuddy.title = open ? '已切换到卡卡对话' : 'SuperAgent · 会话管理'; }
    const mainEl = document.getElementById('main-content');
    if (mainEl) mainEl.inert = open;
    document.querySelectorAll('.nav,.foot').forEach(el => { el.inert = open; });
    const sp = document.getElementById('sa-panel');
    const so = document.getElementById('sa-overlay');
    if (sp) sp.inert = open;
    if (open) {
      if (sp) { if (sp.classList.contains('open')) toast({ message: '已切换到卡卡对话', type: 'info', duration: 1800 }); sp.classList.remove('open'); sp.setAttribute('aria-hidden', 'true'); }
      if (so) so.classList.remove('open');
      say(scope === 'global' ? '有什么想聊的？' : '我在这儿，随时听你差遣。');
      if (!historyLoaded) loadHistory();
      loadUsage();
      if (window.__growComposers) window.__growComposers();
      setTimeout(() => { if (pop.classList.contains('open')) input.focus(); }, 220);
    }
  }

  function addMsg(role, text, msgMeta) {
    const div = document.createElement('div');
    div.className = 'kaka-msg ' + role;
    const body = document.createElement('span');
    body.setAttribute('data-i18n-raw', '');
    body.textContent = text;
    div.appendChild(body);
    // 57 上下文：助手消息附加「看依据」按钮；56 反馈：有用/需纠正
    if (role === 'assistant' && msgMeta && msgMeta.id) {
      const tools = document.createElement('div');
      tools.className = 'kaka-msg-tools';
      const ctxBtn = document.createElement('button');
      ctxBtn.className = 'kaka-mini'; ctxBtn.textContent = '看依据';
      ctxBtn.onclick = () => showContext(msgMeta.id);
      tools.appendChild(ctxBtn);
      ['useful', 'corrected'].forEach(fb => {
        const b = document.createElement('button');
        b.className = 'kaka-mini';
        b.textContent = fb === 'useful' ? '有用' : '需纠正';
        b.onclick = async () => {
          try {
            await api(`/api/kaka/message/${msgMeta.id}/feedback`, { method: 'POST', body: { feedback: fb } });
            tools.querySelectorAll('.kaka-mini').forEach(x => x.disabled = true);
            b.textContent = fb === 'useful' ? '✓ 已记下' : '✓ 已记录纠正';
          } catch (e) { toast(e.message, true); }
        };
        tools.appendChild(b);
      });
      div.appendChild(tools);
    }
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
  }

  function setTopic(topic, routed) {
    if (!topicBar) return;
    if (!topic) { topicBar.style.display = 'none'; return; }
    topicBar.style.display = '';
    const detail = routed === 'existing' ? '⌁ 续接话题' : routed === 'new' ? '＋ 新话题' : '会话';
    topicBar.innerHTML = `<span class="kaka-sa-mark">⬡ SuperAgent</span> <span class="kaka-topic-tag">${esc(detail)}</span> <b>${esc(topic)}</b> <button class="kaka-sa-back" id="kaka-open-sa" title="打开左侧 SuperAgent 会话管理">会话管理</button>`;
    const openSa = document.getElementById('kaka-open-sa');
    if (openSa) openSa.onclick = () => {
      const saBuddy = document.getElementById('sa-buddy');
      if (saBuddy && window.__saSetOpen) window.__saSetOpen(true);
    };
  }

  function setUsage(u) {
    if (!usageBox || !u) return;
    usageBox.style.display = '';
    const pct = Math.max(0, Math.min(100, Number(u.percent) || 0));
    if (usageText) usageText.textContent = u.label || (u.used + ' / ' + u.limit);
    if (usageFill) {
      usageFill.style.width = pct + '%';
      usageFill.classList.toggle('warn', pct >= 60 && pct < 85);
      usageFill.classList.toggle('danger', pct >= 85);
    }
    if (usageNote) {
      const src = u.source === 'api' ? '模型实际用量' : '本地估算';
      usageNote.textContent = src + ' · ' + pct.toFixed(1) + '% · ' + (u.model || '当前模型');
    }
  }

  async function loadUsage() {
    if (!usageBox) return;
    const cid = activeConvId ? '&conversation_id=' + activeConvId : '';
    try {
      setUsage(await api('/api/kaka/context-usage?scope=' + encodeURIComponent(scope) + cid));
    } catch (e) { /* 用量条获取失败不影响对话 */ }
  }

  async function showContext(messageId) {
    if (!ctxPanel) return;
    ctxPanel.style.display = '';
    ctxPanel.innerHTML = '<div class="tiny faint">加载依据…</div>';
    try {
      const r = await api(`/api/kaka/message/${messageId}/context`);
      const c = r.context || {};
      const parts = [];
      parts.push('<div class="kaka-ctx-head">卡卡这次看到了什么 <button class="kaka-pop-close" id="kaka-ctx-close">×</button></div>');
      if (c.system) parts.push(`<div class="kaka-ctx-row"><b>提示体系</b><span>${esc(c.system)}</span></div>`);
      if (c.experiment) parts.push(`<div class="kaka-ctx-row"><b>实验</b><span>${esc(c.experiment.title || '')} · ${esc(c.experiment.status || '')}</span></div>`);
      if (c.project) parts.push(`<div class="kaka-ctx-row"><b>项目</b><span>${esc(c.project.name || '')}</span></div>`);
      if ((c.metrics || []).length) parts.push('<div class="kaka-ctx-row"><b>指标</b><span>' + c.metrics.map(m => `${esc(m.name)}=${m.last == null ? '—' : esc(String(m.last))}（${m.points}点）`).join('；') + '</span></div>');
      if ((c.log_lines || []).length) parts.push('<div class="kaka-ctx-row"><b>日志尾行</b><pre>' + esc(c.log_lines.map(l => l.replace(/&/g,'&amp;').replace(/</g,'&lt;')).join('\n')) + '</pre></div>');
      if (c.context) parts.push(`<div class="kaka-ctx-row"><b>上下文摘要</b><pre>${esc(String(c.context).slice(0, 600))}</pre></div>`);
      const meta = r.meta || {};
      if ((meta.skills || []).length) parts.push(`<div class="kaka-ctx-row"><b>启用技能</b><span>${meta.skills.map(esc).join('、')}</span></div>`);
      if (meta.context_usage) parts.push(`<div class="kaka-ctx-row"><b>上下文用量</b><span>${esc(meta.context_usage.label)}（${meta.context_usage.source === 'api' ? '模型实际用量' : '本地估算'}）</span></div>`);
      parts.push('<div class="kaka-ctx-note">以上均为可核验来源；AI 推断会单独标注，不等同实测。</div>');
      ctxPanel.innerHTML = parts.join('');
      document.getElementById('kaka-ctx-close').onclick = () => ctxPanel.style.display = 'none';
    } catch (e) { ctxPanel.innerHTML = '<div class="tiny" style="color:var(--err)">' + esc(e.message) + '</div>'; }
  }

  async function loadHistory() {
    historyLoaded = true;
    try {
      const url = '/api/kaka/history?scope=' + encodeURIComponent(scope) +
        (activeConvId ? '&conversation_id=' + activeConvId : '');
      const r = await api(url);
      const items = r.items || [];
      if (!items.length) return;
      log.innerHTML = '';
      items.forEach(m => addMsg(m.role, m.content, m.meta ? { id: m.id } : null));
    } catch (e) { /* 历史加载失败不挡新对话 */ }
  }

  // performSend：mode='auto' 让 SuperAgent 自动路由话题；'session' 在指定会话内问
  async function performSend(q, mode) {
    q = String(q || '').trim();
    if (!q || loading) return;
    loading = true;
    sendBtn.disabled = true;
    addMsg('user', q);
    input.value = '';
    const saSend = document.getElementById('sa-send');
    if (saSend) saSend.disabled = true;
    const saInput = document.getElementById('sa-input');
    if (saInput) saInput.value = '';
    if (window.__growComposers) window.__growComposers();
    const thinking = document.createElement('div');
    thinking.className = 'kaka-thinking';
    thinking.textContent = mode === 'auto' ? 'SuperAgent 正在归类话题并思考…' : '卡卡正在想…';
    log.appendChild(thinking);
    log.scrollTop = log.scrollHeight;
    try {
      const body = { message: q, scope };
      if (mode !== 'auto' && activeConvId) body.conversation_id = activeConvId;
      if (selectedSkills) body.skill_keys = selectedSkills;
      // 对话窗口里选过的模型（卡卡 / SuperAgent 共用同一份选择）
      const pickedModel = window.__chatModel && window.__chatModel();
      if (pickedModel) body.model = pickedModel;
      const r = await api('/api/kaka/chat', { method: 'POST', body });
      thinking.remove();
      // auto 模式：SuperAgent 路由到哪个会话就进入哪个会话
      if (mode === 'auto' && r.conversation_id) activeConvId = r.conversation_id;
      if (input) input.placeholder = activeConvId
        ? `在会话「${r.topic || '当前话题'}」中继续问…`
        : '问卡卡… 比如「这批 run 的 loss 为什么抖」';
      setTopic(r.topic, r.routed);
      if (r.context_usage) setUsage(r.context_usage);
      addMsg('assistant', r.answer || r.error || '（没有回复）', { id: r.message_id });
      say(mode === 'auto' ? '话题已归类，答复来啦' : '我找到答案啦');
      if (window.__saRefresh) window.__saRefresh();
      buddy.classList.add('nod');
      setTimeout(() => buddy.classList.remove('nod'), 700);
    } catch (err) {
      thinking.remove();
      addMsg('assistant', '抱歉，刚才没连上：' + err.message);
    } finally {
      loading = false;
      sendBtn.disabled = false;
      if (saSend) saSend.disabled = false;
      input.focus();
    }
  }

  async function send() {
    await performSend(input.value, activeConvId ? 'session' : 'auto');
  }

  // 暴露给左侧 SuperAgent 面板的桥接：直问（自动路由）/ 进入会话 / 打开卡卡
  window.__kakaBridge = {
    sendAuto: q => { setOpen(true); performSend(q, 'auto'); },
    enterConversation: (cid, topic) => {
      activeConvId = Number(cid);
      setTopic(topic, 'explicit');
      historyLoaded = false;
      loadHistory();
      loadUsage();
      if (input) input.placeholder = `在会话「${topic}」中提问…（Enter 发送）`;
      setOpen(true);
    },
    exitConversation: () => {
      activeConvId = null;
      setTopic('', '');
      if (input) input.placeholder = '问卡卡…（Enter 发送，Shift+Enter 换行）';
      loadUsage();
    },
    getConvId: () => activeConvId,
    open: () => setOpen(true),
    scope: () => scope,
  };

  // 55 对话技能选择：本次聊天用哪些技能
  async function renderSkillsPanel() {
    if (!skillsBox) return;
    skillsBox.innerHTML = '<div class="tiny faint">加载技能…</div>';
    try {
      const d = await api('/api/kaka/skills');
      const items = (d.installed || []).filter(s => s.enabled !== false);
      skillsBox.innerHTML = `
        <div class="kaka-skills-head">
          <span>本次对话使用的技能</span>
          <button class="kaka-mini" id="kaka-skills-all">全选</button>
          <button class="kaka-mini" id="kaka-skills-none">清空</button>
        </div>
        <div class="kaka-skills-hint">不选（清空）= 使用你已启用的全部技能</div>
        <div class="kaka-skills-list">
          ${items.length ? items.map(s => `
            <label class="kaka-skill-opt">
              <input type="checkbox" value="${esc(s.key)}" ${selectedSkills ? (selectedSkills.includes(s.key) ? 'checked' : '') : 'checked'}>
              <span>${esc(s.name)}</span>
              ${s.source === 'clawhub' ? '<em>ClawHub</em>' : ''}
            </label>`).join('') : '<div class="tiny faint">还没有启用的技能，去「设置 → 卡卡技能」添加。</div>'}
        </div>
        <div class="kaka-skills-foot"><button class="btn primary sm" id="kaka-skills-done">完成</button></div>`;
      skillsBox.querySelectorAll('input[type=checkbox]').forEach(cb => cb.onchange = () => {
        const boxes = Array.from(skillsBox.querySelectorAll('input[type=checkbox]'));
        const checked = boxes.filter(b => b.checked).map(b => b.value);
        selectedSkills = checked.length === boxes.length ? null : checked; // 全选等同默认全部
      });
      document.getElementById('kaka-skills-all').onclick = () => {
        skillsBox.querySelectorAll('input[type=checkbox]').forEach(b => b.checked = true);
        selectedSkills = null;
      };
      document.getElementById('kaka-skills-none').onclick = () => {
        skillsBox.querySelectorAll('input[type=checkbox]').forEach(b => b.checked = false);
        selectedSkills = [];
      };
      document.getElementById('kaka-skills-done').onclick = () => { skillsBox.style.display = 'none'; };
    } catch (e) { skillsBox.innerHTML = '<div class="tiny" style="color:var(--err)">' + esc(e.message) + '</div>'; }
  }
  if (skillsBtn) skillsBtn.addEventListener('click', () => {
    toggleSkins(false);
    if (sessionsBox) sessionsBox.style.display = 'none';
    skillsBox.style.display = skillsBox.style.display === 'none' ? '' : 'none';
    if (skillsBox.style.display !== 'none') renderSkillsPanel();
  });

  buddy.addEventListener('click', () => setOpen(!pop.classList.contains('open')));
  overlay.addEventListener('click', () => setOpen(false));
  document.getElementById('kaka-pop-close').addEventListener('click', () => setOpen(false));
  document.getElementById('kaka-clear').addEventListener('click', async () => {
    if (!await confirmDanger({ title: '清空对话', level: 'warn', message: '清空当前对话记录？此操作无法撤销。', confirmText: '清空' })) return;
    try {
      await api('/api/kaka/history?scope=' + encodeURIComponent(scope), { method: 'DELETE' });
      log.innerHTML = intro;
      toast('对话已清空');
    } catch (e) { toast(e.message, true); }
  });
  document.addEventListener('keydown', e => {
    trapDrawerFocus(pop, e);
    if (e.key === 'Escape' && skinPanel && !skinPanel.hidden) {
      toggleSkins(false);
      if (skinBtn) skinBtn.focus();
      return;
    }
    if (e.key === 'Escape' && pop.classList.contains('open')) setOpen(false);
  });
  sendBtn.addEventListener('click', send);
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
  });
  document.addEventListener('kaka:open', () => setOpen(true));

  // 眼睛跟着鼠标走：rAF 节流，位移限制在脸内，眨眼动画会保留这个偏移
  let eyeFrame = 0;
  document.addEventListener('mousemove', e => {
    if (eyeFrame) return;
    eyeFrame = requestAnimationFrame(() => {
      eyeFrame = 0;
      const face = buddy.querySelector('.kaka-face');
      if (!face) return;
      const r = face.getBoundingClientRect();
      const dx = e.clientX - (r.left + r.width / 2);
      const dy = e.clientY - (r.top + r.height / 2);
      const dist = Math.hypot(dx, dy) || 1;
      const reach = Math.min(3.2, dist / 45);
      const root = document.documentElement.style;
      root.setProperty('--kx', ((dx / dist) * reach).toFixed(2) + 'px');
      root.setProperty('--ky', ((dy / dist) * reach).toFixed(2) + 'px');
    });
  });

  // 实验页 SSE 收到运行事件时，让卡卡点头提醒
  document.addEventListener('kaka:alert', () => {
    say('有实验动静，快看卡卡工作台');
    buddy.classList.add('nod');
    setTimeout(() => buddy.classList.remove('nod'), 700);
  });
})();

// ---------------- SuperAgent：左侧独立侧边栏 ----------------
(function initSuperAgent() {
  const buddy = document.getElementById('sa-buddy');
  const panel = document.getElementById('sa-panel');
  const overlay = document.getElementById('sa-overlay');
  if (!buddy || !panel || !overlay) return;
  const input = document.getElementById('sa-input');
  const sendBtn = document.getElementById('sa-send');
  const listBox = document.getElementById('sa-list');
  const topicBar = document.getElementById('sa-topic');
  const closeBtn = document.getElementById('sa-close');
  const trashBtn = document.getElementById('sa-trash-btn');
  const sectionTitle = document.getElementById('sa-section-title');
  const boxBack = document.getElementById('sa-box-back');
  const sessionsBtn = document.getElementById('sa-sessions-btn');
  const sessionsBox = document.getElementById('sa-sessions');
  const sessionsClose = document.getElementById('sa-sessions-close');
  const sessionsCount = document.getElementById('sa-sessions-count');
  const dialogBox = panel.querySelector('.sa-dialog');
  let trashMode = false;

  // 最近一周会话默认收起：标题栏按钮弹出 / 收回，问答区因此能占满整个抽屉
  function setSessionsOpen(open) {
    if (!sessionsBox || !sessionsBtn) return;
    const wasOpen = !sessionsBox.hidden;
    sessionsBox.hidden = !open;
    sessionsBtn.classList.toggle('on', open);
    sessionsBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    // 列表盖住问答区时，把底下的输入框移出 Tab 顺序与读屏
    if (dialogBox) dialogBox.inert = !!open;
    if (open) {
      loadSessions();
      if (sessionsClose) setTimeout(() => { if (!sessionsBox.hidden) sessionsClose.focus(); }, 40);
    } else if (wasOpen) {
      // 收起来下次还是先看最近一周会话，不带上次的垃圾箱状态
      trashMode = false;
      if (sessionsBtn && panel.classList.contains('open')
          && (document.activeElement === sessionsClose
              || (sessionsBox && sessionsBox.contains(document.activeElement)))) {
        sessionsBtn.focus();
      }
    }
  }

  function setOpen(open) {
    const wasOpen = panel.classList.contains('open');
    if (open && !wasOpen) rememberDrawerFocus();
    if (!open && wasOpen) restoreDrawerFocus();
    panel.classList.toggle('open', open);
    overlay.classList.toggle('open', open);
    buddy.setAttribute('aria-expanded', open ? 'true' : 'false');
    panel.setAttribute('aria-hidden', open ? 'false' : 'true');
    buddy.classList.toggle('active', open);
    // 与右侧卡卡互斥：打开 SA 时隐藏卡卡入口，关闭时恢复
    const kakaBuddy = document.getElementById('kaka-buddy');
    if (kakaBuddy) { kakaBuddy.classList.toggle('inactive', open); kakaBuddy.inert = open; kakaBuddy.title = open ? '已切换到 SuperAgent' : '卡卡 · 科研副驾'; }
    const mainEl = document.getElementById('main-content');
    if (mainEl) mainEl.inert = open;
    document.querySelectorAll('.nav,.foot').forEach(el => { el.inert = open; });
    const kp = document.getElementById('kaka-pop');
    const ko = document.getElementById('kaka-overlay');
    if (kp) kp.inert = open;
    if (open) {
      if (kp) { if (kp.classList.contains('open')) toast({ message: '已切换到 SuperAgent · 会话管理', type: 'info', duration: 1800 }); kp.classList.remove('open'); kp.setAttribute('aria-hidden', 'true'); }
      if (ko) ko.classList.remove('open');
      loadSessions();
      if (window.__growComposers) window.__growComposers();
      setTimeout(() => { if (panel.classList.contains('open') && input) input.focus(); }, 200);
    } else {
      // 关抽屉时把弹出的会话列表一起收回，下次打开回到问答为主的状态
      setSessionsOpen(false);
      trashMode = false;
    }
  }

  function setTopicBar(topic, detail) {
    if (!topicBar) return;
    if (!topic) { topicBar.style.display = 'none'; return; }
    topicBar.style.display = '';
    topicBar.innerHTML = `<span class="sa-topic-mark">已选会话</span> <b>${esc(topic)}</b> <span class="sa-topic-hint">${esc(detail || '')}</span> <button class="sa-topic-back" id="sa-topic-back">返回全局</button>`;
    const back = document.getElementById('sa-topic-back');
    if (back) back.onclick = () => {
      if (window.__kakaBridge) window.__kakaBridge.exitConversation();
      setTopicBar('', '');
      markActive(null);
      loadSessions();
    };
  }

  function markActive(cid) {
    if (!listBox) return;
    listBox.querySelectorAll('.sa-session').forEach(el =>
      el.classList.toggle('active', Number(el.dataset.id) === Number(cid)));
  }

  async function loadSessions() {
    if (!listBox) return;
    listBox.innerHTML = '<div class="tiny faint">加载会话…</div>';
    if (trashBtn) trashBtn.classList.toggle('on', trashMode);
    if (sectionTitle) sectionTitle.textContent = trashMode ? '垃圾箱' : '最近一周会话';
    if (boxBack) boxBack.style.display = trashMode ? '' : 'none';
    try {
      const r = await api('/api/kaka/conversations?days=7' + (trashMode ? '&status=trash' : ''));
      const items = r.items || [];
      // 标题栏按钮上的数量：垃圾箱模式下不显示（那个数字只代表最近一周会话）
      if (sessionsCount) {
        sessionsCount.textContent = String(items.length);
        sessionsCount.hidden = trashMode || !items.length;
      }
      if (!items.length) {
        listBox.innerHTML = '<div class="tiny faint">' + (trashMode
          ? '垃圾箱是空的。会话移到垃圾箱后可以在这里恢复或彻底删除。'
          : '最近一周还没有会话。上面直接问一句，SuperAgent 会自动建会话。') + '</div>';
        return;
      }
      const current = window.__kakaBridge ? window.__kakaBridge.getConvId() : null;
      listBox.innerHTML = items.map(s => `
        <div class="sa-session ${!trashMode && current === s.id ? 'active' : ''}" data-id="${s.id}">
          <div class="sa-session-topic">${esc(s.topic)}</div>
          <div class="sa-session-preview">${esc(s.preview || '')}</div>
          <div class="sa-session-ops">${trashMode
            ? '<button type="button" class="sa-mini" data-op="restore">恢复</button><button type="button" class="sa-mini danger" data-op="delete">彻底删除</button>'
            : '<button type="button" class="sa-mini" data-op="trash">移到垃圾箱</button>'}</div>
        </div>`).join('');
      listBox.querySelectorAll('.sa-session').forEach(el => {
        if (trashMode) {
          const restoreBtn = el.querySelector('[data-op=restore]');
          const delBtn = el.querySelector('[data-op=delete]');
          if (restoreBtn) restoreBtn.onclick = e => {
            e.stopPropagation(); sessionOp(el.dataset.id, '/restore', '会话已恢复');
          };
          if (delBtn) delBtn.onclick = e => {
            e.stopPropagation(); hardDelete(el.dataset.id);
          };
          return;
        }
        el.onclick = () => {
          const topic = el.querySelector('.sa-session-topic').textContent;
          if (window.__kakaBridge) window.__kakaBridge.enterConversation(el.dataset.id, topic);
          markActive(el.dataset.id);
          setTopicBar(topic, '在卡卡对话里继续提问');
          setOpen(false);
          toast('已进入会话「' + topic + '」，在卡卡里继续提问');
        };
        const tBtn = el.querySelector('[data-op=trash]');
        if (tBtn) tBtn.onclick = e => {
          e.stopPropagation(); sessionOp(el.dataset.id, '/trash', '会话已移到垃圾箱');
        };
      });
    } catch (e) { listBox.innerHTML = '<div class="tiny" style="color:var(--err)">' + esc(e.message) + '</div>'; }
  }

  async function sessionOp(cid, path, msg) {
    try {
      const r = await api(`/api/kaka/conversations/${cid}${path}`, { method: 'POST' });
      if (!r.ok) throw new Error(r.error || '操作失败');
      toast(msg);
      const bridge = window.__kakaBridge;
      if (path === '/trash' && bridge && Number(bridge.getConvId()) === Number(cid)) {
        bridge.exitConversation();
        setTopicBar('', '');
        markActive(null);
      }
      await loadSessions();
    } catch (e) { toast(e.message, true); }
  }

  async function hardDelete(cid) {
    if (!await confirmDanger({
      title: '彻底删除会话',
      message: '此操作不可恢复。',
      consequences: ['会话与其中的全部消息'],
      confirmText: '彻底删除'
    })) return;
    try {
      await api(`/api/kaka/conversations/${cid}`, { method: 'DELETE' });
      toast('会话已彻底删除');
      await loadSessions();
    } catch (e) { toast(e.message, true); }
  }

  if (trashBtn) trashBtn.onclick = () => { trashMode = !trashMode; loadSessions(); };
  if (boxBack) boxBack.onclick = () => { trashMode = false; loadSessions(); };
  if (sessionsBtn) sessionsBtn.addEventListener('click', () => setSessionsOpen(sessionsBox ? sessionsBox.hidden : true));
  if (sessionsClose) sessionsClose.addEventListener('click', () => setSessionsOpen(false));

  async function ask() {
    const q = String(input ? input.value : '').trim();
    if (!q) return;
    if (sendBtn) sendBtn.disabled = true;
    if (input) input.value = '';
    if (window.__growComposers) window.__growComposers();
    if (window.__kakaBridge) {
      window.__kakaBridge.sendAuto(q);   // 自动路由话题，回答显示在卡卡对话
      setTopicBar('', '');
      markActive(null);
      setTimeout(loadSessions, 1500);
      setOpen(false);
      toast('SuperAgent 已归类话题，答复在卡卡对话中');
    }
    if (sendBtn) sendBtn.disabled = false;
  }

  if (sendBtn) sendBtn.addEventListener('click', ask);
  // 提问框改成了 textarea：Enter 直接发，Shift+Enter 换行
  if (input) input.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(); }
  });
  buddy.addEventListener('click', () => setOpen(!panel.classList.contains('open')));
  if (closeBtn) closeBtn.addEventListener('click', () => setOpen(false));
  overlay.addEventListener('click', () => setOpen(false));
  document.addEventListener('keydown', e => {
    trapDrawerFocus(panel, e);
    if (e.key !== 'Escape' || !panel.classList.contains('open')) return;
    // 会话列表弹出时，Esc 先收列表，再按一次才关抽屉
    if (sessionsBox && !sessionsBox.hidden) setSessionsOpen(false);
    else setOpen(false);
  });
  window.__saRefresh = () => { if (panel.classList.contains('open')) loadSessions(); };
  window.__saSetOpen = setOpen;
})();

/* ---------- 助手 dock：卡卡 / SuperAgent 共用入口 ---------- */
(function initAssistDock() {
  const dock = document.getElementById('assist-dock');
  const toggle = document.getElementById('assist-toggle');
  if (!dock || !toggle) return;
  function close() {
    dock.classList.remove('open');
    toggle.setAttribute('aria-expanded', 'false');
    toggle.textContent = '⋯';
  }
  toggle.addEventListener('click', e => {
    e.stopPropagation();
    const open = dock.classList.toggle('open');
    toggle.setAttribute('aria-expanded', String(open));
    toggle.textContent = open ? '×' : '⋯';
  });
  ['sa-buddy', 'kaka-buddy'].forEach(id => {
    const btn = document.getElementById(id);
    if (btn) btn.addEventListener('click', close);
  });
  document.addEventListener('click', e => { if (!dock.contains(e.target)) close(); });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
})();

/* ---------- 对话模型选择：卡卡 / SuperAgent / 终端问答共用同一份选择 ----------
   设置页勾了多个模型时，这里才出现选择器；只有一个（或没配置）就不显示，
   免得占地方还让人以为必须选。选择存 localStorage，三处窗口互相同步。 */
(function initChatModelPicker() {
  const picks = () => Array.prototype.slice.call(document.querySelectorAll('[data-model-pick]'));
  if (!picks().length) return;

  const KEY = 'rekit.chat.model';
  const esc = s => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  const store = {
    get() { try { return localStorage.getItem(KEY) || ''; } catch (e) { return ''; } },
    set(v) {
      try { if (v) localStorage.setItem(KEY, v); else localStorage.removeItem(KEY); } catch (e) { /* 隐私模式忽略 */ }
    },
  };

  let models = [];
  // 先用上次的选择：接口还没回来就发消息时也能带上，不用等下拉渲染
  let current = store.get();

  const show = (el, on) => {
    const bar = el.closest ? el.closest('[data-model-bar]') : null;
    (bar || el).style.display = on ? '' : 'none';
  };

  const sync = () => {
    picks().forEach(sel => {
      sel.innerHTML = models.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
      sel.value = models.indexOf(current) >= 0 ? current : (models[0] || '');
      show(sel, models.length > 1);
    });
  };

  picks().forEach(sel => {
    sel.addEventListener('change', () => {
      current = sel.value;
      store.set(current);
      picks().forEach(other => { if (other !== sel && models.indexOf(current) >= 0) other.value = current; });
    });
  });

  api('/api/llm/chat-models').then(r => {
    models = (r.models || []).filter(Boolean);
    const saved = store.get();
    current = models.indexOf(saved) >= 0 ? saved : (r.default || models[0] || '');
    if (models.length <= 1) {
      // 只有一个模型时没有选择可言，清掉旧选择免得带到别的会话上
      store.set('');
      current = models[0] || '';
    }
    sync();
  }).catch(() => {
    picks().forEach(sel => show(sel, false));
  });

  // 发送消息时读：选中的模型名，没选就返回空（后端回落到主模型）
  window.__chatModel = () => current || '';
})();

/* ---------- composer 自动高度：随内容长高，最多约 5 行 ----------
   textarea 高度不会自己缩回（发送后 value 被清空也不触发 input 事件），
   所以暴露 __growComposers()，发送清空后手动调一次。 */
(function initComposers() {
  const MAX = 132;
  // data-no-grow：抽屉里的主提问框由 CSS 撑满剩余高度，不参与「最多 5 行」的自动高度
  const boxes = Array.prototype.slice.call(
    document.querySelectorAll('.composer textarea:not([data-no-grow])'));
  if (!boxes.length) return;
  const grow = ta => {
    ta.style.height = 'auto';
    const h = Math.min(ta.scrollHeight, MAX);
    ta.style.height = h + 'px';
    ta.style.overflowY = ta.scrollHeight > MAX ? 'auto' : 'hidden';
  };
  boxes.forEach(ta => ta.addEventListener('input', () => grow(ta)));
  window.__growComposers = () => boxes.forEach(grow);
  window.__growComposers();
})();

/* ---------- 小图案的眼睛跟着鼠标转（卡卡 / SuperAgent 共用） ----------
   每个 [data-eye-track] 各自算「鼠标 - 头像中心」的单位向量，位移按头像尺寸缩放，
   rAF 节流；抽屉关着时头像在视口外，此时跳过，眼睛就停在最后的位置不乱瞟。 */
(function initEyeTrackers() {
  const avatars = Array.prototype.slice.call(document.querySelectorAll('[data-eye-track]'));
  if (!avatars.length) return;
  const calm = window.matchMedia('(prefers-reduced-motion: reduce)');
  let frame = 0;
  let px = 0, py = 0, hasPointer = false;

  const paint = () => {
    frame = 0;
    if (!hasPointer) return;
    avatars.forEach(av => {
      const r = av.getBoundingClientRect();
      if (!r.width) return;
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      if (cx < -20 || cy < -20 || cx > window.innerWidth + 20 || cy > window.innerHeight + 20) return;
      const dx = px - cx;
      const dy = py - cy;
      const dist = Math.hypot(dx, dy) || 1;
      const reach = Math.min(r.width * 0.072, dist / 40);
      av.style.setProperty('--ex', ((dx / dist) * reach).toFixed(2) + 'px');
      av.style.setProperty('--ey', ((dy / dist) * reach).toFixed(2) + 'px');
    });
  };

  document.addEventListener('pointermove', e => {
    if (calm.matches) return;
    px = e.clientX; py = e.clientY; hasPointer = true;
    if (!frame) frame = requestAnimationFrame(paint);
  }, { passive: true });
})();

/* ---------- 可视化目录选择器（服务器上的父目录） ----------
 * openFolderPicker({hostId, local, startPath, title, previewSuffix})
 * 返回 Promise<string|null>：选中目录的绝对路径，取消为 null。
 * 目录浏览走后端 SFTP/本机，前端只负责逐级展示与选择。
 */
function openFolderPicker(opts = {}) {
  return new Promise(resolve => {
    const state = { path: opts.startPath || '', data: null, busy: false, closed: false };
    const hostQuery = opts.local ? 'local=1' : ('host_id=' + encodeURIComponent(opts.hostId || 0));
    const wrap = document.createElement('div');
    wrap.className = 'dirpick-backdrop';
    wrap.innerHTML = `
      <div class="dirpick" role="dialog" aria-modal="true" aria-label="选择服务器目录">
        <div class="dirpick-head">
          <b>${esc(opts.title || '选择代码在服务器上的文件夹')}</b>
          <button type="button" class="dirpick-x" aria-label="关闭">×</button>
        </div>
        <div class="dirpick-roots" data-dirpick-roots></div>
        <div class="dirpick-path mono" data-dirpick-path>—</div>
        <div class="dirpick-body" data-dirpick-body><div class="dirpick-empty">正在读取目录…</div></div>
        <div class="dirpick-tip">代码会放在：<span class="mono" data-dirpick-preview>—</span></div>
        <div class="dirpick-foot">
          <div class="dirpick-new">
            <input type="text" data-dirpick-name placeholder="新建文件夹名" aria-label="新建文件夹名">
            <button type="button" class="btn ghost sm" data-dirpick-mkdir>新建文件夹</button>
          </div>
          <div class="dirpick-err" data-dirpick-err></div>
          <div class="dirpick-actions">
            <button type="button" class="btn ghost sm" data-dirpick-cancel>取消</button>
            <button type="button" class="btn sm primary" data-dirpick-pick>选择此目录</button>
          </div>
        </div>
      </div>`;
    document.body.appendChild(wrap);
    const q = sel => wrap.querySelector(sel);

    function close(value) {
      if (state.closed) return;
      state.closed = true;
      document.removeEventListener('keydown', onKey);
      wrap.remove();
      resolve(value);
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); close(null); }
      if (e.key === 'Tab') {
        const focusables = Array.from(wrap.querySelectorAll('button, input')).filter(el => !el.disabled);
        if (!focusables.length) return;
        const first = focusables[0], last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    }
    document.addEventListener('keydown', onKey);
    wrap.addEventListener('click', e => { if (e.target === wrap) close(null); });

    function showError(msg) { q('[data-dirpick-err]').textContent = msg || ''; }

    function render(data) {
      state.data = data;
      state.path = data.path || '';
      q('[data-dirpick-path]').textContent = state.path || '—';
      q('[data-dirpick-preview]').textContent =
        (state.path ? state.path.replace(/\/$/, '') : '—') + '/' + (opts.previewSuffix || 'exp<实验号>_r<运行号>');
      const roots = q('[data-dirpick-roots]');
      roots.innerHTML = (data.roots || []).map(r =>
        `<button type="button" class="dirpick-root" data-root="${esc(r.path)}" title="${esc(r.path)}">${esc(r.name)}</button>`
      ).join('');
      roots.querySelectorAll('[data-root]').forEach(btn => {
        btn.onclick = () => load(btn.dataset.root);
      });
      const body = q('[data-dirpick-body]');
      const parent = data.parent
        ? `<button type="button" class="dirpick-row dirpick-up" data-dir="${esc(data.parent)}">↑ 上一级</button>`
        : '';
      const rows = (data.dirs || []).map(d =>
        `<button type="button" class="dirpick-row" data-dir="${esc(d.path)}" title="${esc(d.path)}">
           <span class="dirpick-ico">▸</span><span class="dirpick-name">${esc(d.name)}</span>
         </button>`).join('');
      body.innerHTML = parent + (rows || '<div class="dirpick-empty">这个目录下没有子文件夹</div>');
      body.querySelectorAll('[data-dir]').forEach(btn => {
        btn.onclick = () => load(btn.dataset.dir);
      });
      showError('');
    }

    async function load(path) {
      if (state.busy) return;
      state.busy = true;
      q('[data-dirpick-body]').innerHTML = '<div class="dirpick-empty">正在读取目录…</div>';
      showError('');
      try {
        const url = '/api/browse?' + hostQuery + '&path=' + encodeURIComponent(path || '');
        const data = await api(url, { fresh: true });
        render(data);
      } catch (e) {
        showError(e.message || '读取目录失败');
        q('[data-dirpick-body]').innerHTML = '<div class="dirpick-empty">读取失败，可点上方「主机工作目录 / 用户主目录」重新进入</div>';
        if (state.data) q('[data-dirpick-path]').textContent = state.data.path || '—';
      } finally {
        state.busy = false;
      }
    }

    q('.dirpick-x').onclick = () => close(null);
    q('[data-dirpick-cancel]').onclick = () => close(null);
    q('[data-dirpick-pick]').onclick = () => close(state.data ? state.data.path : null);
    q('[data-dirpick-mkdir]').onclick = async () => {
      const input = q('[data-dirpick-name]');
      const name = (input.value || '').trim();
      if (!name) { showError('先填文件夹名'); input.focus(); return; }
      try {
        const r = await api('/api/browse/mkdir', {
          method: 'POST',
          body: Object.assign({ path: state.data ? state.data.path : '' }, opts.local
            ? { local: 1 } : { host_id: opts.hostId || 0 }, { name })
        });
        input.value = '';
        await load(r.path);
      } catch (e) {
        showError(e.message || '新建文件夹失败');
      }
    };

    load(state.path).then(() => {
      const first = wrap.querySelector('[data-dirpick-roots] button, [data-dirpick-pick]');
      if (first) first.focus();
    });
  });
}
