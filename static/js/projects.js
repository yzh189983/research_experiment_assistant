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

// ---------------- 61 全组人员与项目矩阵 ----------------
async function loadPeople() {
  const list = document.getElementById('people-list');
  const count = document.getElementById('people-count');
  if (!list) return;
  try {
    const [d, m] = await Promise.all([api('/api/people/directory'), api('/api/people/matrix')]);
    const items = d.items || [];
    if (count) count.textContent = items.length;
    list.innerHTML = items.length
      ? items.map(u => `<span class="people-chip" title="${esc(u.email || '')}">${esc(u.username)}<i>${u.project_count} 个项目</i></span>`).join('')
      : '<span class="tiny faint">还没有其他成员</span>';
    const wrap = document.getElementById('people-matrix');
    if (!wrap) return;
    const projs = m.projects || [];
    const users = m.users || [];
    if (!users.length || !projs.length) {
      wrap.innerHTML = '<div class="tiny faint">暂无可展示的项目</div>';
      return;
    }
    wrap.innerHTML = '<div style="overflow:auto"><table class="grid-table"><thead><tr><th>成员</th>' +
      projs.map(p => `<th>${esc(p.name)}</th>`).join('') + '</tr></thead><tbody>' +
      users.map(u => '<tr><td class="tiny">' + esc(u.username) + '</td>' +
        projs.map(p => {
          const role = (m.cells[u.id] || {})[String(p.id)];
          return `<td class="tiny mono">${role ? esc(role) : '<span class="faint">—</span>'}</td>`;
        }).join('') + '</tr>').join('') + '</tbody></table></div>';
  } catch (e) {
    list.innerHTML = '<span class="tiny faint">人员目录暂时取不到：' + esc(e.message) + '</span>';
  }
}
loadPeople();
