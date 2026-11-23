document.getElementById('btn-project-create').onclick = async () => {
  const name = document.getElementById('new-project-name').value.trim();
  const description = document.getElementById('new-project-desc').value.trim();
  const hint = document.getElementById('project-create-hint');
  if (!name) return toast('请填写项目名称', true);
  const btn = document.getElementById('btn-project-create');
  btn.disabled = true; hint.textContent = '创建中…';
  try {
    await api('/api/projects', { method: 'POST', body: { name, description } });
    location.href = '/projects';
  } catch (e) { hint.textContent = ''; toast(e.message, true); btn.disabled = false; }
};

const projectSearch = document.getElementById('project-search');
if (projectSearch) projectSearch.oninput = () => {
  const q = projectSearch.value.trim().toLowerCase();
  document.querySelectorAll('#project-grid .project-tile').forEach(tile => {
    tile.style.display = !q || (tile.dataset.name || '').includes(q) ? '' : 'none';
  });
};
