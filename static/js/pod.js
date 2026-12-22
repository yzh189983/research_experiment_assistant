/* 底部可伸缩卡片：好友 / SuperAgent / 卡卡 三合一 + 微信式好友弹窗 */
(function initPod() {
  const pod = document.getElementById('pod');
  if (!pod) return;
  const handle = document.getElementById('pod-handle');
  const body = document.getElementById('pod-body');
  if (!handle || !body) return;

  function setOpen(open) {
    pod.classList.toggle('open', open);
    pod.dataset.open = open ? '1' : '0';
    handle.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  handle.addEventListener('click', e => {
    e.stopPropagation();
    setOpen(!pod.classList.contains('open'));
  });

  const collapse = document.getElementById('pod-collapse');
  if (collapse) collapse.addEventListener('click', e => { e.stopPropagation(); setOpen(false); });

  document.addEventListener('click', e => {
    if (pod.classList.contains('open') && !pod.contains(e.target)) setOpen(false);
  });

  /* ---------- 微信式好友弹窗 ---------- */
  const wx = document.getElementById('wx');
  const frame = document.getElementById('wx-frame');
  const mask = document.getElementById('wx-mask');
  const closeBtn = document.getElementById('wx-close');
  let frameLoaded = false;

  function openWx() {
    if (!wx || !frame) return;
    if (!frameLoaded) {
      frame.src = '/friends?embed=1';
      frameLoaded = true;
    } else {
      // 复用同一 iframe 时数据可能是旧的，通知它重新拉取好友与未读
      try { frame.contentWindow.postMessage({ type: 'reki:friends-refresh' }, location.origin); } catch (e) {}
    }
    wx.classList.add('open');
    wx.setAttribute('aria-hidden', 'false');
    document.body.classList.add('wx-open');
    setOpen(false);
    if (closeBtn) closeBtn.focus();
  }

  function closeWx() {
    if (!wx || !wx.classList.contains('open')) return;
    wx.classList.remove('open');
    wx.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('wx-open');
    if (handle) handle.focus();
    setTimeout(refreshBadge, 300);
  }

  const friendsBtn = document.getElementById('pod-friends');
  if (friendsBtn) friendsBtn.addEventListener('click', e => { e.stopPropagation(); openWx(); });
  if (closeBtn) closeBtn.addEventListener('click', closeWx);
  if (mask) mask.addEventListener('click', closeWx);

  /* ---------- 转发到原有按钮，复用 SuperAgent / 卡卡的既有逻辑 ---------- */
  const saBtn = document.getElementById('pod-sa');
  if (saBtn) saBtn.addEventListener('click', e => {
    e.stopPropagation();
    setOpen(false);
    const target = document.getElementById('sa-buddy');
    if (target) target.click();
  });

  const skinsBtn = document.getElementById('pod-skins');
  if (skinsBtn) skinsBtn.addEventListener('click', e => {
    e.stopPropagation();
    setOpen(false);
    document.dispatchEvent(new CustomEvent('kaka:open-skins'));
  });

  const kakaBtn = document.getElementById('pod-kaka');
  if (kakaBtn) kakaBtn.addEventListener('click', e => {
    e.stopPropagation();
    setOpen(false);
    const target = document.getElementById('kaka-buddy');
    if (target) target.click();
  });

  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if (wx && wx.classList.contains('open')) { closeWx(); return; }
    if (pod.classList.contains('open')) setOpen(false);
  });

  /* ---------- 好友提示：未读私信（红） + 新好友申请（琥珀） ---------- */
  const friendBadge = document.getElementById('pod-friend-badge');
  const reqBadge = document.getElementById('pod-req-badge');
  const handleBadge = document.getElementById('pod-handle-badge');
  const live = document.getElementById('pod-live');
  let lastSig = '';

  function badgeText(n) { return n > 99 ? '99+' : String(n); }

  function paint(unread, reqs) {
    const total = unread + reqs;
    /* IA5：顶部好友图标与 pod 共用同一个未读数，两处一起亮 */
    const navBadge = document.getElementById('nav-dm-badge');
    if (navBadge) { navBadge.textContent = badgeText(unread); navBadge.hidden = !unread; }
    if (friendBadge) { friendBadge.textContent = badgeText(unread); friendBadge.hidden = !unread; }
    if (reqBadge) { reqBadge.textContent = badgeText(reqs); reqBadge.hidden = !reqs; }
    if (handleBadge) { handleBadge.textContent = badgeText(total); handleBadge.hidden = !total; }
    pod.classList.toggle('has-unread', !!unread);
    pod.classList.toggle('has-request', !!reqs);
    const parts = [];
    if (unread) parts.push(unread + ' 条新消息');
    if (reqs) parts.push(reqs + ' 个新好友申请');
    if (friendsBtn) {
      friendsBtn.classList.toggle('alert', !!unread);
      friendsBtn.classList.toggle('request', !!reqs);
      friendsBtn.title = parts.length ? parts.join(' · ') : '好友';
      friendsBtn.setAttribute('aria-label', parts.length ? '好友：' + parts.join('，') : '好友');
    }
    const sig = unread + '/' + reqs;
    if (live && sig !== lastSig) {
      lastSig = sig;
      if (parts.length) live.textContent = parts.join('，');
    }
  }

  async function refreshBadge() {
    if (document.hidden) return;
    try {
      const res = await fetch('/api/pod/summary', { headers: { 'X-Requested-With': 'fetch' }, cache: 'no-store' });
      if (res.ok) {
        const data = await res.json();
        paint(Number(data.unread || 0), Number(data.requests || 0));
        return;
      }
    } catch (err) { /* 落到下面的旧接口兜底 */ }
    try {
      const res = await fetch('/api/dm/unread', { headers: { 'X-Requested-With': 'fetch' }, cache: 'no-store' });
      if (!res.ok) return;
      const data = await res.json();
      paint(Number(data.unread || 0), 0);
    } catch (err) { /* 离线时静默 */ }
  }

  refreshBadge();
  setInterval(refreshBadge, 20000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshBadge(); });
})();
