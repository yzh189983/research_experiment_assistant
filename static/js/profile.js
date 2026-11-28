function setProfileOpen(name, open) {
  const card = document.querySelector(`[data-work-card="${name}"]`);
  const body = document.querySelector(`[data-work-body="${name}"]`);
  const btn = document.querySelector(`[data-work-toggle="${name}"]`);
  if (!card || !body || !btn) return;
  card.classList.toggle('open', open);
  body.style.display = open ? '' : 'none';
  btn.textContent = open ? '收起 ↑' : ({ avatar: '更换 →', card: '查看 →', edit: '编辑 →', security: '修改 →' }[name] || '查看 →');
  btn.setAttribute('aria-expanded', open ? 'true' : 'false');
}
document.querySelectorAll('[data-work-toggle]').forEach(btn => {
  btn.onclick = () => {
    const card = document.querySelector(`[data-work-card="${btn.dataset.workToggle}"]`);
    setProfileOpen(btn.dataset.workToggle, !(card && card.classList.contains('open')));
  };
});
document.querySelectorAll('.work-preview').forEach(box => {
  box.onclick = () => {
    const card = box.closest('[data-work-card]');
    if (card) setProfileOpen(card.dataset.workCard, true);
  };
});
const profileExpand = document.getElementById('btn-profile-expand');
const profileCollapse = document.getElementById('btn-profile-collapse');
if (profileExpand) profileExpand.onclick = () => document.querySelectorAll('[data-work-card]').forEach(c => setProfileOpen(c.dataset.workCard, true));
if (profileCollapse) profileCollapse.onclick = () => document.querySelectorAll('[data-work-card]').forEach(c => setProfileOpen(c.dataset.workCard, false));

const profileIds = {
  name: 'pf-name', title: 'pf-title', affiliation: 'pf-affiliation',
  research_fields: 'pf-research', keywords: 'pf-keywords', bio: 'pf-bio',
  skills: 'pf-skills', education: 'pf-education', experience: 'pf-experience',
  email: 'pf-email', orcid: 'pf-orcid', scholar: 'pf-scholar',
  github: 'pf-github', website: 'pf-website',
};

const PROFILE_INITIAL = window.__PAGE__.profileInitial;
const NAV_INITIAL = window.__PAGE__.navInitial;
const URL_TOKEN = new URLSearchParams(location.search).get('token') || '';
const authHdr = () => URL_TOKEN ? { 'Authorization': 'Bearer ' + URL_TOKEN } : {};

function applyAvatar(url) {
  // url 为空表示移除
  const big = (slot, cls, initial) => {
    const box = document.querySelector(`[data-avatar-slot="${slot}"]`);
    if (!box) return;
    box.innerHTML = url
      ? `<img class="${cls} profile-avatar-img" src="${esc(url)}" alt="头像">`
      : `<div class="${cls}">${esc(initial)}</div>`;
  };
  big('summary', 'profile-avatar large', PROFILE_INITIAL);
  big('editor', 'profile-avatar large', PROFILE_INITIAL);
  const nav = document.querySelector('[data-avatar-slot="nav"]');
  if (nav) nav.innerHTML = url
    ? `<img class="nav-avatar" src="${esc(url)}" alt="头像">`
    : `<span class="nav-avatar nav-avatar-fallback">${esc(NAV_INITIAL)}</span>`;
  const previewTag = document.querySelector('[data-work-card="avatar"] .work-preview');
  if (previewTag) previewTag.innerHTML = '<span class="preview-tag">AVATAR</span>' + (url ? '已设置头像 · 点开可更换或移除' : '还没上传头像，导航栏显示姓名首字');
  const rm = document.getElementById('btn-avatar-remove');
  if (url && !rm) {
    const btn = document.createElement('button');
    btn.className = 'btn ghost sm'; btn.id = 'btn-avatar-remove'; btn.type = 'button';
    btn.textContent = '移除头像';
    btn.onclick = removeAvatar;
    const controls = document.querySelector('.avatar-controls');
    if (controls) controls.appendChild(btn);
  } else if (!url && rm) {
    rm.remove();
  }
}

const avatarFile = document.getElementById('avatar-file');
if (avatarFile) avatarFile.onchange = async () => {
  const file = avatarFile.files && avatarFile.files[0];
  if (!file) return;
  if (!/^image\/(png|jpeg|webp)$/i.test(file.type)) { toast('只支持 PNG / JPG / WEBP 图片', true); return; }
  if (file.size > 4 * 1024 * 1024) { toast('图片不能超过 4MB', true); return; }
  const fd = new FormData();
  fd.append('file', file);
  try {
    const r = await fetch('/api/profile/avatar', { method: 'POST', body: fd, headers: authHdr() });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || '上传失败');
    applyAvatar(d.avatar_url);
    toast('头像已更新');
  } catch (e) { toast(e.message, true); }
  avatarFile.value = '';
};

async function removeAvatar() {
  if (!await confirmDanger({
    title: '移除头像', level: 'warn', confirmText: '移除',
    message: '移除后导航栏与个人页会恢复显示用户名首字。'
  })) return;
  try {
    const r = await fetch('/api/profile/avatar', { method: 'DELETE', headers: authHdr() });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || '移除失败');
    applyAvatar('');
    toast('头像已移除');
  } catch (e) { toast(e.message, true); }
}
const btnAvatarRemove = document.getElementById('btn-avatar-remove');
if (btnAvatarRemove) btnAvatarRemove.onclick = removeAvatar;

document.getElementById('btn-save-profile').onclick = async () => {
  const body = {};
  Object.entries(profileIds).forEach(([key, id]) => {
    body[key] = document.getElementById(id).value.trim();
  });
  try {
    await api('/api/profile', { method: 'POST', body });
    toast('资料已保存');
    setTimeout(() => reloadPreservingScroll(), 500);
  } catch (e) { toast(e.message, true); }
};

const resourceShare = document.getElementById('pf-resource-share');
if (resourceShare) {
  resourceShare.onchange = async () => {
    try {
      await api('/api/profile/resource-share', {
        method: 'PUT',
        body: { scope: resourceShare.checked ? 'friends' : 'off' },
      });
      toast(resourceShare.checked ? '已向好友开放资源空档' : '已关闭资源空档共享');
    } catch (e) {
      resourceShare.checked = !resourceShare.checked;
      toast(e.message, true);
    }
  };
}

document.getElementById('btn-change-password').onclick = async () => {
  const oldPassword = document.getElementById('pw-old').value;
  const newPassword = document.getElementById('pw-new').value;
  const confirm = document.getElementById('pw-confirm').value;
  if (newPassword !== confirm) { toast('两次输入的新密码不一致', true); return; }
  try {
    await api('/api/users/me/password', {
      method: 'POST',
      body: { old_password: oldPassword, new_password: newPassword, confirm },
    });
    toast('密码已修改');
    ['pw-old', 'pw-new', 'pw-confirm'].forEach(id => document.getElementById(id).value = '');
  } catch (e) { toast(e.message, true); }
};
