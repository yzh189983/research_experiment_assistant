(function () {
  const tabs = document.querySelectorAll('[data-auth-mode]');
  const loginPane = document.getElementById('pane-login');
  const regPane = document.getElementById('pane-register');
  const title = document.getElementById('auth-title');
  const subtitle = document.getElementById('auth-subtitle');
  function switchTo(mode) {
    if (!loginPane) return;
    const reg = mode === 'register';
    loginPane.classList.toggle('on', !reg);
    if (regPane) regPane.classList.toggle('on', reg);
    tabs.forEach(t => t.classList.toggle('on', t.dataset.authMode === mode));
    title.textContent = reg ? '注册账号' : '登录工作台';
    subtitle.textContent = reg ? '创建成员账号，数据将按你的账号独立保存。' : '从创新点到实验报告，本地私有运行。';
    // 全局对象名是 I18n（见 i18n.js 末尾 global.I18n = {...}），此处原来写成 window.i18n，
    // 导致登录/注册切换后标题不会被重新翻译
    if (window.I18n && window.I18n.apply) window.I18n.apply();
  }
  tabs.forEach(t => t.onclick = () => switchTo(t.dataset.authMode));
  const initial = window.__AUTH_MODE__ === 'register' ? 'register' : 'login';
  switchTo(initial);
})();
