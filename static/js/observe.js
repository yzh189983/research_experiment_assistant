const shareToken = window.__PAGE__.token;
const sharePwd = window.__PAGE__.pwd;
const cmtForm = document.getElementById('comment-form');
if (cmtForm) cmtForm.onsubmit = async e => {
  e.preventDefault();
  const content = document.getElementById('c-content').value.trim();
  const visitor = document.getElementById('c-visitor').value.trim();
  if (!content) return;
  try {
    await api('/api/share/' + encodeURIComponent(shareToken) + '/comment?p=' + encodeURIComponent(sharePwd),
              { method: 'POST', body: { content, visitor } });
    toast('批注已提交'); reloadPreservingScroll();
  } catch (err) { toast(err.message, true); }
};
