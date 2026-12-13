/* IA3 / IA4：头像账号菜单 —— 个人主页 / 设置 / 账号安全 / 回收站 / 运营 / 退出。
 *
 * 交互与通知面板保持一致：点击开合、点外部关闭；键盘 Tab 到按钮 → Enter 打开 →
 * 方向键选择 → Esc 关闭并把焦点还给头像按钮。
 */
(function () {
  'use strict';

  var btn = document.getElementById('account-btn');
  var menu = document.getElementById('account-menu');
  if (!btn || !menu) return;

  function items() {
    return Array.prototype.slice.call(menu.querySelectorAll('.account-item'));
  }

  function setOpen(open) {
    menu.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
  }

  function focusItem(i) {
    var list = items();
    if (!list.length) return;
    var n = (i + list.length) % list.length;
    list[n].focus();
  }

  btn.addEventListener('click', function (e) {
    e.stopPropagation();
    setOpen(menu.hidden);
    if (!menu.hidden) focusItem(0);
  });

  btn.addEventListener('keydown', function (e) {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    e.preventDefault();
    setOpen(true);
    focusItem(e.key === 'ArrowDown' ? 0 : -1);
  });

  menu.addEventListener('keydown', function (e) {
    var list = items();
    var idx = list.indexOf(document.activeElement);
    if (e.key === 'Escape') {
      e.preventDefault();
      setOpen(false);
      btn.focus();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      focusItem(idx + 1);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      focusItem(idx - 1);
    } else if (e.key === 'Home') {
      e.preventDefault();
      focusItem(0);
    } else if (e.key === 'End') {
      e.preventDefault();
      focusItem(-1);
    } else if (e.key === 'Tab') {
      setOpen(false);
    }
  });

  document.addEventListener('click', function (e) {
    if (!menu.hidden && !e.target.closest('#account')) setOpen(false);
  });

  document.addEventListener('focusin', function (e) {
    if (!menu.hidden && !e.target.closest('#account')) setOpen(false);
  });
})();
