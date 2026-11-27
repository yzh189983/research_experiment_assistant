/* F24 实验日历：月视图 + 计划编辑 + 完成情况记录。
 *
 * 数据流：首屏用模板注入的 #cal-boot（当月），切月/保存后走 GET /api/plans。
 * 只操作自己的计划，user_id 过滤在后端，前端不做权限判断。
 */
(function () {
  'use strict';

  const bootEl = document.getElementById('cal-boot');
  if (!bootEl) return;
  const boot = JSON.parse(bootEl.textContent || '{}');

  const grid = document.getElementById('cal-grid');
  const monthEl = document.getElementById('cal-month');
  const form = {
    id: document.getElementById('cal-f-id'),
    title: document.getElementById('cal-f-title'),
    date: document.getElementById('cal-f-date'),
    project: document.getElementById('cal-f-project'),
    exp: document.getElementById('cal-f-exp'),
    hours: document.getElementById('cal-f-hours'),
    status: document.getElementById('cal-f-status'),
    note: document.getElementById('cal-f-note'),
    shared: document.getElementById('cal-f-shared'),
    hint: document.getElementById('cal-form-hint'),
  };
  const sideTitle = document.getElementById('cal-side-title');
  const delBtn = document.getElementById('cal-delete');

  const T = (k, f) => (window.I18n && I18n.t(k, f)) || f;
  const STATUS_LABEL = () => ({
    planned: T('calendar.st.planned', '计划中'),
    doing: T('calendar.st.doing', '进行中'),
    done: T('calendar.st.done', '已完成'),
    skipped: T('calendar.st.skipped', '已跳过'),
  });

  const withSel = document.getElementById('cal-with');
  const withNote = document.getElementById('cal-with-note');

  const state = {
    month: boot.month || '',
    today: boot.today || '',
    items: boot.items || [],
    stats: boot.stats || {},
    experiments: boot.experiments || [],
    editingId: 0,
    with: 0,            // 叠加查看的好友 uid（0 = 不叠加）
    other: null,        // /api/calendar/friend 的返回，denied 时 scope='denied'
  };

  // ---------------- 小工具 ----------------
  function pad(n) { return String(n).padStart(2, '0'); }
  function dayOf(d) { return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()); }

  function shiftMonth(month, delta) {
    const y = Number(month.slice(0, 4));
    const m = Number(month.slice(5, 7)) - 1 + delta;
    const d = new Date(y, m, 1);
    return d.getFullYear() + '-' + pad(d.getMonth() + 1);
  }

  function currentMonth() { return (state.today || dayOf(new Date())).slice(0, 7); }

  function monthLabel(month) {
    return month.slice(0, 4) + ' / ' + month.slice(5, 7);
  }

  function itemsByDay() {
    const map = {};
    state.items.forEach(it => {
      (map[it.plan_date] = map[it.plan_date] || []).push(it);
    });
    return map;
  }

  function otherByDay() {
    const map = {};
    (state.other && state.other.items || []).forEach(it => {
      (map[it.plan_date] = map[it.plan_date] || []).push(it);
    });
    return map;
  }

  // 两人同一天都在「进行中」→ 算撞车（只提示，不拦）
  function clashDays() {
    const mine = itemsByDay();
    const other = otherByDay();
    return Object.keys(mine).filter(day => {
      const a = mine[day] || [];
      const b = other[day] || [];
      return a.some(x => x.status === 'doing') && b.some(x => x.status === 'doing');
    });
  }

  function otherName() {
    if (state.other && state.other.owner && state.other.owner.username) return state.other.owner.username;
    if (withSel && withSel.selectedIndex > 0) return withSel.options[withSel.selectedIndex].textContent;
    return '好友';
  }

  // ---------------- 月历渲染 ----------------
  function cellsOf(month) {
    const y = Number(month.slice(0, 4));
    const m = Number(month.slice(5, 7));
    const first = new Date(y, m - 1, 1);
    const offset = (first.getDay() + 6) % 7;          // 周一为第一列
    const cells = [];
    for (let i = 0; i < 42; i++) {
      const d = new Date(y, m - 1, 1 - offset + i);
      cells.push({
        date: dayOf(d),
        outside: d.getMonth() !== m - 1,
        weekend: d.getDay() === 0 || d.getDay() === 6,
      });
    }
    return cells;
  }

  function renderGrid() {
    const byDay = itemsByDay();
    const overlay = Number(state.with) > 0;
    const other = overlay ? otherByDay() : {};
    monthEl.textContent = monthLabel(state.month);
    grid.innerHTML = cellsOf(state.month).map(c => {
      const list = byDay[c.date] || [];
      const chips = list.slice(0, 3).map(it =>
        '<button type="button" class="cal-chip st-' + it.status + '" data-id="' + it.id +
        '" title="' + esc(it.title) + '"><i aria-hidden="true"></i>' + esc(it.title) + '</button>'
      ).join('');
      const more = list.length > 3
        ? '<span class="cal-more">+' + (list.length - 3) + '</span>' : '';
      const oList = other[c.date] || [];
      const oChips = oList.slice(0, 2).map(it =>
        '<span class="cal-chip other st-' + it.status + '" title="' + esc(it.title) +
        '（' + esc(otherName()) + '）"><i aria-hidden="true"></i>' + esc(it.title) + '</span>'
      ).join('');
      const oMore = oList.length > 2
        ? '<span class="cal-more">+' + (oList.length - 2) + '</span>' : '';
      const clash = overlay && oList.length &&
        (list.some(x => x.status === 'doing') && oList.some(x => x.status === 'doing'));
      const cls = 'cal-cell' + (c.outside ? ' outside' : '') + (c.weekend ? ' weekend' : '') +
        (c.date === state.today ? ' today' : '') + (overlay ? ' has-other' : '') +
        (clash ? ' clash' : '');
      return '<div class="' + cls + '" data-day="' + c.date + '" role="gridcell" tabindex="0" ' +
        'aria-label="' + c.date + '">' +
        '<div class="cal-daynum">' + Number(c.date.slice(8)) + '</div>' +
        '<div class="cal-items">' + chips + more + '</div>' +
        (overlay ? '<div class="cal-others">' + oChips + oMore + '</div>' : '') +
        '</div>';
    }).join('');
  }

  function renderWithNote() {
    if (!withNote) return;
    if (!Number(state.with)) { withNote.hidden = true; withNote.innerHTML = ''; return; }
    withNote.hidden = false;
    const name = otherName();
    const o = state.other;
    if (!o || o.scope === 'denied') {
      withNote.className = 'cal-with-note denied';
      withNote.innerHTML = '<b>' + esc(name) + '</b> 没有开启日历共享。' +
        '<span class="tiny faint"> 对方在日历页勾上「好友可见我的日历」后，这里会自动出现。</span>';
      return;
    }
    const n = (o.items || []).length;
    const clash = clashDays().length;
    withNote.className = 'cal-with-note' + (clash ? ' has-clash' : '');
    withNote.innerHTML = '<b>' + esc(name) + '</b> 已开启日历共享 · 本月 ' + n + ' 条' +
      (clash ? '<span class="cal-clash-tag">' + clash + ' 天撞车</span>' : '') +
      '<span class="tiny faint"> 只显示日期 / 标题 / 状态，不含完成结果</span>';
  }

  async function fetchOther() {
    const uid = Number(state.with) || 0;
    if (!uid) { state.other = null; renderGrid(); renderWithNote(); return; }
    try {
      const d = await api('/api/calendar/friend/' + uid + '?month=' + encodeURIComponent(state.month),
        { fresh: true });
      state.other = d || null;
    } catch (e) {
      state.other = { owner: { id: uid, username: otherName() }, items: [], scope: 'denied' };
    }
    renderGrid();
    renderWithNote();
  }

  async function loadFriends() {
    if (!withSel) return;
    try {
      const d = await api('/api/friends');
      const seen = new Set();
      const list = ((d && d.friends) || []).filter(f => {
        const id = Number(f.id);
        if (seen.has(id)) return false;
        seen.add(id);
        return true;
      });
      if (!list.length) {
        withSel.innerHTML = '<option value="0">还没有好友</option>';
        withSel.disabled = true;
        withSel.title = '加好友之后，可以把对方的日历叠加进来';
        return;
      }
      withSel.innerHTML = '<option value="0">不叠加</option>' + list.map(f =>
        '<option value="' + f.id + '">' + esc(f.alias || f.username) + '</option>').join('');
      // 支持 /calendar?with=<uid> 直接定位
      const want = Number(new URLSearchParams(location.search).get('with') || 0);
      if (want && list.some(f => Number(f.id) === want)) withSel.value = String(want);
      state.with = Number(withSel.value) || 0;
      if (state.with) await fetchOther();
      else renderWithNote();
    } catch (e) {
      // 好友列表拉不到不影响日历本身
    }
  }

  function renderStats() {
    const s = state.stats || {};
    const by = s.by_status || {};
    const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
    set('cal-m-total', s.total || 0);
    set('cal-m-done', s.done || 0);
    set('cal-m-rate', (s.total ? (s.rate || 0) + '%' : '—'));
    set('cal-m-hours', (s.est_hours || 0) + ' h');

    const rows = [
      ['planned', by.planned || 0],
      ['doing', by.doing || 0],
      ['done', by.done || 0],
      ['skipped', by.skipped || 0],
    ];
    document.getElementById('cal-stats').innerHTML = rows.map(([k, n]) =>
      '<div class="cal-stat"><span class="cal-dot st-' + k + '" aria-hidden="true"></span>' +
      '<span>' + esc(STATUS_LABEL()[k]) + '</span><b>' + n + '</b></div>'
    ).join('') +
      '<div class="cal-stat cal-stat-hr"><span class="cal-dot" aria-hidden="true"></span>' +
      '<span>' + T('calendar.hours', '预计工时') + '</span><b>' + (s.est_hours || 0) + ' h</b></div>';
  }

  function renderOverdue() {
    const done = new Set(['done', 'skipped']);
    const rows = state.items
      .filter(it => !done.has(it.status) && it.plan_date < state.today)
      .sort((a, b) => a.plan_date.localeCompare(b.plan_date))
      .slice(0, 6);
    const box = document.getElementById('cal-overdue');
    if (!rows.length) {
      box.innerHTML = '<div class="tiny faint">' + T('calendar.none', '没有逾期，保持住。') + '</div>';
      return;
    }
    box.innerHTML = rows.map(it =>
      '<button type="button" class="cal-over" data-id="' + it.id + '" data-day="' + it.plan_date + '">' +
      '<span class="cal-over-day">' + it.plan_date.slice(5) + '</span>' +
      '<span class="cal-over-title">' + esc(it.title) + '</span></button>'
    ).join('');
  }

  // ---------------- 表单 ----------------
  function fillExperiments(projectId, selected) {
    const keep = Number(selected || 0);
    const old = Array.from(form.exp.options).map(o => ({ id: Number(o.value), name: o.textContent }));
    const src = state.experiments.length
      ? state.experiments.map(e => ({ id: e.id, name: e.title, project: e.project_id }))
      : old.filter(o => o.id).map(o => ({ id: o.id, name: o.name, project: 0 }));
    let list = src.filter(e => !projectId || String(e.project) === String(projectId));
    // 已关联的实验若不在当前项目下（跨项目关联），仍保留在下拉里，避免编辑时被静默清空
    if (keep && !list.some(e => e.id === keep)) {
      const picked = src.find(e => e.id === keep);
      if (picked) list = list.concat([picked]);
    }
    form.exp.innerHTML = '<option value="0">' + T('calendar.f.none', '不关联') + '</option>' +
      list.map(e => '<option value="' + e.id + '">' + esc(e.name) + '</option>').join('');
    form.exp.value = list.some(e => e.id === keep) ? String(keep) : '0';
  }

  function resetForm(day) {
    state.editingId = 0;
    form.id.value = '';
    form.title.value = '';
    form.date.value = day || state.today;
    form.project.value = '0';
    fillExperiments(0, 0);
    form.hours.value = '';
    form.status.value = 'planned';
    form.note.value = '';
    if (form.shared) form.shared.checked = true;
    form.hint.textContent = day ? day : '';
    sideTitle.textContent = T('calendar.newTitle', '新建计划');
    delBtn.style.display = 'none';
    form.title.focus();
  }

  function openEdit(id) {
    const it = state.items.find(x => x.id === Number(id));
    if (!it) return;
    state.editingId = it.id;
    form.id.value = it.id;
    form.title.value = it.title || '';
    form.date.value = it.plan_date || state.today;
    form.project.value = String(it.project_id || 0);
    fillExperiments(it.project_id || 0, it.experiment_id || 0);
    form.hours.value = it.est_hours ? String(it.est_hours) : '';
    form.status.value = it.status || 'planned';
    form.note.value = it.note || '';
    if (form.shared) form.shared.checked = Number(it.shared) !== 0;
    form.hint.textContent = it.project_name || it.experiment_title || '';
    sideTitle.textContent = T('calendar.editTitle', '编辑计划');
    delBtn.style.display = '';
    form.title.focus();
  }

  async function loadMonth(month) {
    try {
      const d = await api('/api/plans?month=' + encodeURIComponent(month));
      state.month = d.month || month;
      state.items = d.items || [];
      state.stats = d.stats || {};
      renderGrid();
      renderStats();
      renderOverdue();
      if (Number(state.with)) fetchOther();   // 切月时好友那半边也要跟着换
    } catch (e) {
      toast(e.message, true);
    }
  }

  // ---------------- 事件 ----------------
  grid.addEventListener('click', e => {
    // 好友叠加的条目是只读的：点到条目本身忽略；点这块区域的空白处照常新建
    const obox = e.target.closest('.cal-others');
    if (obox && e.target !== obox) return;
    const chip = e.target.closest('.cal-chip');
    if (chip) { openEdit(chip.dataset.id); return; }
    const cell = e.target.closest('.cal-cell');
    if (cell) resetForm(cell.dataset.day);
  });

  if (withSel) {
    withSel.addEventListener('change', async () => {
      state.with = Number(withSel.value) || 0;
      state.other = null;
      renderGrid();
      renderWithNote();
      if (state.with) await fetchOther();
    });
  }

  grid.addEventListener('keydown', e => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const cell = e.target.closest('.cal-cell');
    if (!cell) return;
    e.preventDefault();
    resetForm(cell.dataset.day);
  });

  document.getElementById('cal-overdue').addEventListener('click', e => {
    const btn = e.target.closest('.cal-over');
    if (!btn) return;
    const month = btn.dataset.day.slice(0, 7);
    const go = month === state.month ? Promise.resolve() : loadMonth(month);
    go.then(() => openEdit(btn.dataset.id));
  });

  form.project.addEventListener('change', () => fillExperiments(Number(form.project.value), 0));

  document.getElementById('cal-save').onclick = async () => {
    const title = form.title.value.trim();
    if (!title) { toast(T('calendar.errTitle', '请填写计划标题'), true); return; }
    if (!form.date.value) { toast(T('calendar.errDate', '请选择日期'), true); return; }
    const body = {
      title: title,
      plan_date: form.date.value,
      project_id: Number(form.project.value) || 0,
      experiment_id: Number(form.exp.value) || 0,
      est_hours: Number(form.hours.value) || 0,
      status: form.status.value,
      note: form.note.value.trim(),
      shared: form.shared && form.shared.checked ? 1 : 0,
    };
    const btn = document.getElementById('cal-save');
    btn.disabled = true;
    try {
      if (state.editingId) {
        await api('/api/plans/' + state.editingId, { method: 'POST', body: body });
      } else {
        await api('/api/plans', { method: 'POST', body: body });
      }
      toast(T('calendar.saved', '已保存'));
      const day = body.plan_date;
      const wasNew = !state.editingId;
      await loadMonth(state.month);
      if (wasNew) resetForm(day);
      else openEdit(state.editingId);
    } catch (e) {
      toast(e.message, true);
    } finally {
      btn.disabled = false;
    }
  };

  delBtn.onclick = async () => {
    if (!state.editingId) return;
    if (!confirm(T('calendar.confirmDelete', '删除这条计划？'))) return;
    try {
      await api('/api/plans/' + state.editingId + '/delete', { method: 'POST' });
      toast(T('calendar.deleted', '已删除'));
      const day = form.date.value;
      await loadMonth(state.month);
      resetForm(day);
    } catch (e) {
      toast(e.message, true);
    }
  };

  document.getElementById('cal-reset').onclick = () => resetForm(state.today);
  document.getElementById('cal-new').onclick = () => resetForm(state.today);
  document.getElementById('cal-prev').onclick = () => loadMonth(shiftMonth(state.month, -1));
  document.getElementById('cal-next').onclick = () => loadMonth(shiftMonth(state.month, 1));
  document.getElementById('cal-today-top').onclick = () => loadMonth(currentMonth());

  window.addEventListener('i18n:change', () => {
    renderGrid();
    renderStats();
    renderOverdue();
    renderWithNote();
    sideTitle.textContent = state.editingId
      ? T('calendar.editTitle', '编辑计划')
      : T('calendar.newTitle', '新建计划');
  });

  // ---------------- 首屏 ----------------
  renderGrid();
  renderStats();
  renderOverdue();
  resetForm(state.today);
  loadFriends();
})();
