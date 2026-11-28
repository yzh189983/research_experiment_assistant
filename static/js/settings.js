function setSettingOpen(name, open) {
  const card = document.querySelector(`[data-work-card="${name}"]`);
  const body = document.querySelector(`[data-work-body="${name}"]`);
  const btn = document.querySelector(`[data-work-toggle="${name}"]`);
  if (!card || !body || !btn) return;
  card.classList.toggle('open', open);
  body.style.display = open ? '' : 'none';
  const labels = { token: '生成 →', users: '管理 →', 'ai-eval': '评测 →', 'ai-tools': '调试 →', kaka: '配置 →', 'dataset-search': '配置 →', skills: '管理 →', rsi: '管理 →', storage: '配置 →', mail: '配置 →' };
  btn.textContent = open ? '收起 ↑' : (labels[name] || '配置 →');
  btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  if (open && name === 'skills' && typeof loadSkills === 'function') loadSkills();
  if (open && name === 'rsi' && typeof loadRsi === 'function') loadRsi();
}
document.querySelectorAll('[data-work-toggle]').forEach(btn => {
  btn.onclick = () => {
    const card = document.querySelector(`[data-work-card="${btn.dataset.workToggle}"]`);
    setSettingOpen(btn.dataset.workToggle, !(card && card.classList.contains('open')));
  };
});
document.querySelectorAll('.work-preview').forEach(box => {
  box.onclick = () => {
    const card = box.closest('[data-work-card]');
    if (card) setSettingOpen(card.dataset.workCard, true);
  };
  box.setAttribute('tabindex', '0');
  box.setAttribute('role', 'button');
  box.onkeydown = e => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); box.click(); }
  };
});
document.querySelectorAll('[data-work-card]').forEach(card => {
  if (!card.id) card.id = 'set-' + card.dataset.workCard;
});
document.querySelectorAll('.settings-toc a').forEach(a => {
  a.onclick = e => {
    e.preventDefault();
    const card = document.getElementById(a.getAttribute('href').slice(1));
    if (!card) return;
    const name = card.dataset.workCard;
    if (!card.classList.contains('open')) setSettingOpen(name, true);
    card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };
});
(function () {
  const pending = document.querySelectorAll('.settings-summary-tile .warn-text').length;
  const toolbar = document.querySelector('.work-toolbar');
  if (pending && toolbar && !toolbar.querySelector('.pending-badge')) {
    toolbar.insertAdjacentHTML('afterbegin', '<span class="badge warn pending-badge"><span data-i18n="settings.pending">待配置</span> ' + pending + ' <span data-i18n="common.items">项</span></span>');
  }
})();
const settingsExpand = document.getElementById('btn-settings-expand');
const settingsCollapse = document.getElementById('btn-settings-collapse');
if (settingsExpand) settingsExpand.onclick = () => document.querySelectorAll('[data-work-card]').forEach(c => setSettingOpen(c.dataset.workCard, true));
if (settingsCollapse) settingsCollapse.onclick = () => document.querySelectorAll('[data-work-card]').forEach(c => setSettingOpen(c.dataset.workCard, false));

// 默认展开未配置项；搜索时自动展开命中卡片并隐藏其他卡片
(function () {
  const warnMap = [null, 'llm', 'kaka', null, null, 'notify', 'ai-eval'];
  document.querySelectorAll('.settings-summary-tile').forEach((tile, i) => {
    if (tile.querySelector('.warn-text')) {
      const name = warnMap[i];
      const card = name && document.querySelector(`[data-work-card="${name}"]`);
      if (card) setSettingOpen(name, true);
    }
  });
  const search = document.getElementById('settings-search');
  if (search) search.oninput = () => {
    const q = search.value.trim().toLowerCase();
    document.querySelectorAll('[data-work-card]').forEach(card => {
      const hit = !q || (card.textContent || '').toLowerCase().includes(q);
      card.style.display = hit ? '' : 'none';
      if (q && hit && !card.classList.contains('open')) setSettingOpen(card.dataset.workCard, true);
    });
  };
  document.addEventListener('rekit:restore-cards', e => {
    (e.detail && e.detail.open || []).forEach(name => {
      if (document.querySelector(`[data-work-card="${name}"]`)) setSettingOpen(name, true);
    });
  });
})();

function kakaBody() {
  return {
    enabled: document.getElementById('k-enabled').value === '1',
    model: document.getElementById('k-model').value.trim(),
    base_url: document.getElementById('k-url').value.trim(),
    api_key: document.getElementById('k-key').value.trim(),
    temperature: Number(document.getElementById('k-temp').value),
    max_tokens: Number(document.getElementById('k-maxtokens').value),
    context_window: Number(document.getElementById('k-context-window')?.value || 0),
  };
}
function llmBody() {
  const sel = document.getElementById('s-provider');
  return {
    provider: sel ? sel.value : '',
    base_url: document.getElementById('s-url').value.trim(),
    model: document.getElementById('s-model').value.trim(),
    api_key: document.getElementById('s-key').value.trim(),
    temperature: Number(document.getElementById('s-temp').value),
  };
}
document.getElementById('btn-save').onclick = async () => {
  const body = {
    llm: llmBody(),
    monitor: {
      interval_sec: Number(document.getElementById('s-interval').value),
      stall_warn_sec: Number(document.getElementById('s-stall').value),
    },
    kaka: kakaBody(),
    dataset_search: {
      enabled: document.getElementById('ds-enabled').value === '1',
      prefer_top_venues: document.getElementById('ds-top').value === '1',
      sources: document.getElementById('ds-sources').value.split(',').map(s => s.trim()).filter(Boolean),
      timeout: Number(document.getElementById('ds-timeout').value),
      max_papers: Number(document.getElementById('ds-papers').value),
      max_links: Number(document.getElementById('ds-links').value),
      year_from: Number(document.getElementById('ds-year-from').value),
      year_to: Number(document.getElementById('ds-year-to').value),
    },
  };
  try {
    const r = await api('/api/settings', { method: 'POST', body });
    toast('已保存');
    if (r.llm_configured) setTimeout(() => reloadPreservingScroll(), 600);
  } catch (e) { toast(e.message, true); }
};

const btnKakaSave = document.getElementById('btn-kaka-save');
if (btnKakaSave) btnKakaSave.onclick = async () => {
  try {
    await api('/api/settings', { method: 'POST', body: { kaka: kakaBody() } });
    toast('卡卡配置已保存');
    setTimeout(() => reloadPreservingScroll(), 500);
  } catch (e) { toast(e.message, true); }
};

const btnKakaTest = document.getElementById('btn-kaka-test');
if (btnKakaTest) btnKakaTest.onclick = async () => {
  const el = document.getElementById('kaka-test-result');
  el.textContent = '测试中…'; el.style.color = 'var(--muted)';
  try {
    await api('/api/settings', { method: 'POST', body: { kaka: kakaBody() } });
    const r = await api('/api/kaka/test', { method: 'POST' });
    if (r.ok) { el.textContent = '✓ ' + r.model + '：' + r.reply; el.style.color = 'var(--accent)'; }
    else { el.textContent = '✕ ' + r.error; el.style.color = 'var(--err)'; }
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
};

document.getElementById('btn-test').onclick = async () => {
  const el = document.getElementById('test-result');
  el.textContent = '测试中…'; el.style.color = 'var(--muted)';
  try {
    // 先落盘再测，否则测的是磁盘上的旧配置
    await api('/api/settings', { method: 'POST', body: { llm: llmBody() } });
    const r = await api('/api/llm/test', { method: 'POST' });
    if (r.ok) { el.textContent = '✓ 可用：' + r.reply; el.style.color = 'var(--accent)'; }
    else { el.textContent = '✕ ' + r.error; el.style.color = 'var(--err)'; }
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
};

// 厂商预设：选厂商带出地址与模型建议，本地框架给一键填入
(async () => {
  const sel = document.getElementById('s-provider');
  if (!sel) return;
  const urlEl = document.getElementById('s-url');
  const modelEl = document.getElementById('s-model');
  const modelList = document.getElementById('s-model-list');
  const esc = s => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  let providers = [];
  try {
    const r = await api('/api/llm/presets');
    providers = r.providers || [];
    sel.innerHTML = providers.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
    sel.value = r.current || 'custom';
  } catch (e) { return; }
  const byId = id => providers.find(p => p.id === id) || {};
  const syncModels = p => {
    if (modelList) modelList.innerHTML = (p.models || []).map(m => `<option value="${esc(m)}"></option>`).join('');
  };
  syncModels(byId(sel.value));
  sel.onchange = () => {
    const p = byId(sel.value);
    if (p.base_url) urlEl.value = p.base_url;
    if (p.default_model) modelEl.value = p.default_model;
    syncModels(p);
  };
})();

const btnToken = document.getElementById('btn-token');
if (btnToken) btnToken.onclick = async () => {
  try {
    const r = await api('/api/users/me/token', { method: 'POST' });
    document.getElementById('token-out').textContent = r.token;
    toast('新令牌已生成，旧令牌立即失效');
  } catch (e) { toast(e.message, true); }
};

const btnAddUser = document.getElementById('btn-add-user');
if (btnAddUser) btnAddUser.onclick = async () => {
  const body = {
    username: document.getElementById('nu-name').value.trim(),
    password: document.getElementById('nu-pass').value,
    role: document.getElementById('nu-role').value,
  };
  try {
    await api('/api/users', { method: 'POST', body });
    toast('账号已创建'); reloadPreservingScroll();
  } catch (e) { toast(e.message, true); }
};

document.querySelectorAll('[data-del-user]').forEach(btn => {
  btn.onclick = async () => {
    if (!await confirmDanger({
      title: '删除账号',
      message: '此操作不可恢复。',
      consequences: ['该账号的全部实验、运行记录与审计数据', '该账号的密钥、分享链接与上传文件'],
      requireText: '删除账号',
      confirmText: '删除账号'
    })) return;
    try {
      await api('/api/users/' + btn.dataset.delUser, { method: 'DELETE' });
      toast('账号已删除'); reloadPreservingScroll();
    } catch (e) { toast(e.message, true); }
  };
});

let ghEditId = null;
const ghRowEls = document.querySelectorAll('[data-gh-row]');
ghRowEls.forEach(row => {
  row.style.cursor = 'pointer';
  row.onclick = e => {
    if (e.target.closest('[data-del-gh]')) return;
    ghEditId = Number(row.dataset.ghRow);
    document.getElementById('gh-repo').value = row.dataset.ghRepo;
    document.getElementById('gh-branch').value = row.dataset.ghBranch;
    document.getElementById('gh-token').placeholder = '留空则保持原 Token';
    document.getElementById('gh-result').textContent = '已载入，修改后点保存';
  };
});
document.querySelectorAll('[data-del-gh]').forEach(btn => {
  btn.onclick = async e => {
    e.stopPropagation();
    if (!await confirmDanger({
      title: '删除 GitHub 配置', level: 'warn', confirmText: '删除',
      message: '删除后需要重新配置才能推送代码。',
      consequences: ['已保存的仓库配置与加密令牌会被移除', '已推送的远程记录不受影响']
    })) return;
    try {
      await api('/api/github/configs/' + btn.dataset.delGh, { method: 'DELETE' });
      toast('配置已删除'); reloadPreservingScroll();
    } catch (err) { toast(err.message, true); }
  };
});
function ghBody() {
  return {
    id: ghEditId || undefined,
    repo_full_name: document.getElementById('gh-repo').value.trim(),
    token: document.getElementById('gh-token').value.trim(),
    default_branch: document.getElementById('gh-branch').value.trim() || 'main',
  };
}
const btnGhSave = document.getElementById('btn-gh-save');
if (btnGhSave) btnGhSave.onclick = async () => {
  const el = document.getElementById('gh-result');
  el.textContent = '保存中…'; el.style.color = 'var(--muted)';
  try {
    const r = await api('/api/github/configs', { method: 'POST', body: ghBody() });
    el.textContent = '✓ 已保存：' + r.config.repo_full_name; el.style.color = 'var(--accent)';
    toast('GitHub 配置已保存');
    setTimeout(() => reloadPreservingScroll(), 500);
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
};
const btnGhTest = document.getElementById('btn-gh-test');
if (btnGhTest) btnGhTest.onclick = async () => {
  const el = document.getElementById('gh-result');
  el.textContent = '测试中…'; el.style.color = 'var(--muted)';
  try {
    const r = await api('/api/github/test', { method: 'POST', body: ghBody() });
    if (r.ok) { el.textContent = '✓ 可写：' + r.repo + '（' + r.login + '）'; el.style.color = 'var(--accent)'; }
    else { el.textContent = '✕ ' + r.error; el.style.color = 'var(--err)'; }
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
};

function notifyBody() {
  return {
    enabled: document.getElementById('nt-enabled').checked,
    webhook_url: document.getElementById('nt-url').value.trim(),
    events: document.getElementById('nt-events').value.split(',').map(x => x.trim()).filter(Boolean),
    quiet_hours: document.getElementById('nt-quiet').value.trim()
  };
}
const btnNtSave = document.getElementById('btn-nt-save');
if (btnNtSave) btnNtSave.onclick = async () => {
  const el = document.getElementById('nt-result');
  el.textContent = '保存中…'; el.style.color = 'var(--muted)';
  try {
    await api('/api/settings', { method: 'POST', body: { notify: notifyBody() } });
    el.textContent = '✓ 已保存'; el.style.color = 'var(--accent)';
    toast('通知配置已保存');
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
};
const btnNtTest = document.getElementById('btn-nt-test');
if (btnNtTest) btnNtTest.onclick = async () => {
  const el = document.getElementById('nt-result');
  el.textContent = '发送中…'; el.style.color = 'var(--muted)';
  try {
    const r = await api('/api/notify/test', { method: 'POST', body: { webhook_url: notifyBody().webhook_url } });
    if (r.ok) { el.textContent = '✓ 测试消息已发送'; el.style.color = 'var(--accent)'; }
    else { el.textContent = '✕ ' + (r.error || '发送失败'); el.style.color = 'var(--err)'; }
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
};

// 个人订阅（运行事件）
const btnSubSave = document.getElementById('btn-sub-save');
if (btnSubSave) btnSubSave.onclick = async () => {
  const el = document.getElementById('sub-result');
  el.textContent = '保存中…'; el.style.color = 'var(--muted)';
  try {
    await api('/api/profile/notify', {
      method: 'POST',
      body: {
        on_finish: document.getElementById('sub-finish').checked,
        on_fail: document.getElementById('sub-fail').checked,
        on_guard: document.getElementById('sub-guard').checked,
        email: document.getElementById('sub-email').checked,
        webhook: document.getElementById('sub-webhook').value.trim()
      }
    });
    el.textContent = '✓ 已保存'; el.style.color = 'var(--accent)';
    toast('订阅已保存');
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
};

// AI 评测与工具沙箱
const btnAiEval = document.getElementById('btn-ai-eval-run');
if (btnAiEval) btnAiEval.onclick = async () => {
  const el = document.getElementById('ai-eval-result');
  btnAiEval.disabled = true; el.textContent = '运行中…'; el.style.color = 'var(--muted)';
  try {
    const r = await api('/api/ai/eval/run', { method: 'POST' });
    el.textContent = `✓ ${r.passed}/${r.total} 通过，已保存回归记录`;
    el.style.color = r.passed === r.total ? 'var(--accent)' : 'var(--warn)';
    setTimeout(() => reloadPreservingScroll(), 700);
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
  finally { btnAiEval.disabled = false; }
};

async function loadAiTools() {
  const sel = document.getElementById('ai-tool-select');
  if (!sel) return;
  try {
    const r = await api('/api/ai/tools');
    sel.innerHTML = (r.tools || []).map(t =>
      `<option value="${esc(t.name)}">${esc(t.name)} — ${esc(t.desc)}${t.write ? '（写）' : ''}</option>`).join('');
  } catch (e) { toast(e.message, true); }
}

async function loadAiToolAudit() {
  const box = document.getElementById('ai-tool-audit');
  if (!box) return;
  try {
    const r = await api('/api/ai/tools/audit');
    if (!r.items || !r.items.length) { box.innerHTML = '<div class="tiny faint">还没有调用记录。</div>'; return; }
    box.innerHTML = '<table class="grid-table" style="width:100%"><thead><tr><th>时间</th><th>工具</th><th>状态</th><th>结果</th></tr></thead><tbody>' +
      r.items.map(i => `<tr>
        <td class="mono tiny">${fmtTime(i.created_at)}</td>
        <td class="tiny mono">${esc(i.tool)}</td>
        <td class="tiny mono">${esc(i.status)}</td>
        <td class="tiny faint">${esc(JSON.stringify(i.result || {}).slice(0, 120))}</td>
      </tr>`).join('') + '</tbody></table>';
  } catch (e) { box.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
}

const btnAiTool = document.getElementById('btn-ai-tool-call');
if (btnAiTool) btnAiTool.onclick = async () => {
  const sel = document.getElementById('ai-tool-select');
  const argsEl = document.getElementById('ai-tool-args');
  const confirmEl = document.getElementById('ai-tool-confirm');
  const el = document.getElementById('ai-tool-result');
  let args;
  try { args = JSON.parse(argsEl.value.trim() || '{}'); }
  catch (e) { el.textContent = '✕ 参数不是合法 JSON'; el.style.color = 'var(--err)'; return; }
  btnAiTool.disabled = true; el.textContent = '调用中…'; el.style.color = 'var(--muted)';
  try {
    const r = await api('/api/ai/tools/call', {
      method: 'POST', body: { tool: sel.value, args, confirm: confirmEl.checked }
    });
    if (r.needs_confirm) {
      el.textContent = '⚠ 写操作需要二次确认；勾选「我已确认执行」后再调用。';
      el.style.color = 'var(--warn)';
    } else if (r.ok) {
      el.textContent = '✓ 调用成功：' + JSON.stringify(r.data || {}).slice(0, 200);
      el.style.color = 'var(--accent)';
    } else {
      el.textContent = '✕ ' + (r.error || '调用失败'); el.style.color = 'var(--err)';
    }
    loadAiToolAudit();
  } catch (e) { el.textContent = '✕ ' + e.message; el.style.color = 'var(--err)'; }
  finally { btnAiTool.disabled = false; }
};

/* ---- 55 卡卡技能市场 ---- */
async function loadSkills() {
  const box = document.getElementById('skill-list');
  if (!box) return;
  box.innerHTML = '<div class="tiny faint">加载中…</div>';
  try {
    const d = await api('/api/kaka/skills');
    const items = d.items || [];
    const active = items.filter(s => s.enabled).length;
    const pv = document.getElementById('skills-preview');
    if (pv) pv.innerHTML = `<span data-i18n="common.enabled">已启用</span> ${active} / ${items.length} <span data-i18n="common.skills">个技能</span>`;
    box.innerHTML = items.map(s => `
      <div class="skill-row" data-skill="${esc(s.key)}">
        <div class="skill-main">
          <div class="skill-name">${esc(s.name)} <span class="skill-cat">${esc(s.category)}</span></div>
          <div class="skill-desc">${esc(s.desc)}</div>
        </div>
        <div class="skill-actions">
          ${s.installed
            ? `<label class="switch"><input type="checkbox" class="skill-toggle" data-key="${esc(s.key)}" ${s.enabled ? 'checked' : ''}> 启用</label>
               <button class="btn ghost sm skill-uninstall" data-key="${esc(s.key)}">卸载</button>`
            : `<button class="btn sm skill-install" data-key="${esc(s.key)}">下载安装</button>`}
        </div>
      </div>`).join('');
    box.querySelectorAll('.skill-install').forEach(b => b.onclick = async () => {
      b.disabled = true;
      try { await api('/api/kaka/skills/install', { method: 'POST', body: { skill_key: b.dataset.key } }); toast('技能已安装'); loadSkills(); }
      catch (e) { toast(e.message, true); b.disabled = false; }
    });
    box.querySelectorAll('.skill-toggle').forEach(cb => cb.onchange = async () => {
      try { await api('/api/kaka/skills/set', { method: 'POST', body: { skill_key: cb.dataset.key, enabled: cb.checked } }); loadSkills(); }
      catch (e) { toast(e.message, true); }
    });
    box.querySelectorAll('.skill-uninstall').forEach(b => b.onclick = async () => {
      try { await api('/api/kaka/skills/' + encodeURIComponent(b.dataset.key), { method: 'DELETE' }); toast('已卸载'); loadSkills(); }
      catch (e) { toast(e.message, true); }
    });
  } catch (e) { box.innerHTML = '<div class="tiny" style="color:var(--err)">加载失败：' + esc(e.message) + '</div>'; }
}

/* ---- ClawHub 官方技能市场：搜索 / 导入 ---- */
async function hubFetch(q, sort) {
  const box = document.getElementById('hub-results');
  if (!box) return;
  box.style.display = '';
  box.innerHTML = '<div class="tiny faint">搜索 ClawHub 中…</div>';
  try {
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (!q && sort) params.set('sort', sort);
    const d = await api('/api/kaka/skills/hub/search?' + params.toString());
    if (!d.ok) throw new Error(d.error || '搜索失败');
    const items = d.items || [];
    if (!items.length) { box.innerHTML = '<div class="tiny faint">没有找到匹配的技能。</div>'; return; }
    const installedRefs = new Set((await api('/api/kaka/skills')).items
      .filter(s => s.source === 'clawhub').map(s => s.key.replace(/^clawhub:/, '')));
    box.innerHTML = '<div class="hub-head">ClawHub 官方技能市场' + (q ? ' · “' + esc(q) + '”' : ' · 热门') + '</div>' +
      items.map(s => `
        <div class="hub-item">
          <div class="hub-item-main">
            <div class="hub-item-name">${esc(s.name)} ${s.official ? '<span class="hub-badge">官方</span>' : ''}${s.featured ? '<span class="hub-badge alt">精选</span>' : ''}</div>
            <div class="hub-item-desc">${esc(s.summary || '（无简介）')}</div>
            <div class="hub-item-meta">${esc(s.ref)} · ${s.downloads} 次下载${s.version ? ' · v' + esc(s.version) : ''}</div>
          </div>
          <div class="hub-item-act">
            ${installedRefs.has(s.ref)
              ? '<span class="hub-installed">已导入</span>'
              : `<button class="btn sm hub-install" data-ref="${esc(s.ref)}">导入</button>`}
            ${s.canonical ? `<a class="hub-link" href="https://clawhub.ai${esc(s.canonical)}" target="_blank" rel="noopener">查看</a>` : ''}
          </div>
        </div>`).join('');
    box.querySelectorAll('.hub-install').forEach(b => b.onclick = async () => {
      b.disabled = true; b.textContent = '导入中…';
      try {
        const r = await api('/api/kaka/skills/hub/install', { method: 'POST', body: { ref: b.dataset.ref } });
        if (!r.ok) throw new Error(r.error || '导入失败');
        toast('已导入：' + r.name);
        // 就地更新按钮，避免重新请求整个搜索结果
        const act = b.parentElement;
        act.innerHTML = '<span class="hub-installed">已导入</span>';
        loadSkills();
      } catch (e) { toast(e.message, true); b.disabled = false; b.textContent = '导入'; }
    });
  } catch (e) { box.innerHTML = '<div class="tiny" style="color:var(--err)">' + esc(e.message) + '</div>'; }
}
const hubBtn = document.getElementById('hub-search-btn');
if (hubBtn) hubBtn.onclick = () => hubFetch((document.getElementById('hub-q').value || '').trim());
const hubTrendBtn = document.getElementById('hub-trending-btn');
if (hubTrendBtn) hubTrendBtn.onclick = () => { document.getElementById('hub-q').value = ''; hubFetch('', 'trending'); };
const hubInput = document.getElementById('hub-q');
if (hubInput) hubInput.addEventListener('keydown', e => {
  if (e.key === 'Enter') { e.preventDefault(); hubFetch((hubInput.value || '').trim()); }
});

/* ---- 56 RSI 自进化 ---- */
async function loadRsi() {
  try {
    const [cfg, props] = await Promise.all([
      api('/api/kaka/rsi/config'), api('/api/kaka/rsi/proposals')
    ]);
    document.getElementById('rsi-enabled').value = cfg.enabled ? '1' : '0';
    document.getElementById('rsi-min').value = cfg.min_samples;
    document.getElementById('rsi-window').value = cfg.window;
    const pv = document.getElementById('rsi-preview');
    if (pv) pv.innerHTML = `<span data-i18n="${cfg.enabled ? 'common.enabled' : 'common.defaultOff'}">${cfg.enabled ? '已启用' : '默认关闭'}</span> · <span data-i18n="common.proposals">提案</span> ${(props.items || []).filter(p => p.status === 'pending').length} <span data-i18n="common.pendingReview">待审</span> · 生效 ${(cfg.applied || []).length}`;
    renderRsiProposals(props.items || []);
    renderRsiApplied(cfg.applied || []);
  } catch (e) { toast(e.message, true); }
}

function bindRsiDecide(box) {
  box.querySelectorAll('.rsi-decide').forEach(b => b.onclick = async () => {
    b.disabled = true;
    try {
      const r = await api('/api/kaka/rsi/decide', { method: 'POST', body: { id: Number(b.dataset.id), decision: b.dataset.decision } });
      toast(b.dataset.decision === 'approved'
        ? `已批准并生效${r && r.applied_count ? `（当前生效 ${r.applied_count} 条）` : ''}`
        : '已' + ({ rejected: '拒绝', rolled_back: '回滚' }[b.dataset.decision] || b.dataset.decision));
      loadRsi();
    } catch (e) { toast(e.message, true); b.disabled = false; }
  });
}

function renderRsiProposals(items) {
  const box = document.getElementById('rsi-proposals');
  if (!box) return;
  const stat = document.getElementById('rsi-stat');
  if (stat) stat.textContent = items.length ? `共 ${items.length} 条提案（含历史）` : '还没有提案，回答被纠正后可点「生成提案」。';
  if (!items.length) { box.innerHTML = ''; return; }
  // T13：标题固定，提案按 id 复用节点，批准/回滚后只有涉及的那条重渲染
  let head = box.querySelector('[data-role="rsi-head"]');
  let listEl = box.querySelector('[data-role="rsi-list"]');
  if (!head || !listEl) {
    box.innerHTML = '';
    head = document.createElement('div');
    head.className = 'tiny faint';
    head.style.marginBottom = '6px';
    head.dataset.role = 'rsi-head';
    head.textContent = '最近提案';
    listEl = document.createElement('div');
    listEl.dataset.role = 'rsi-list';
    box.appendChild(head);
    box.appendChild(listEl);
  }
  renderList(listEl, items.slice(0, 8), p => p.id, (p, node) => {
    if (!node) {
      node = document.createElement('div');
      node.className = 'rsi-prop';
      node.innerHTML = '<div class="rsi-prop-head"><b></b><span class="rsi-badge"></span></div>' +
        '<div class="rsi-prop-body"></div>' +
        '<div class="rsi-prop-change"><code></code> → <code></code></div>' +
        '<div class="rsi-prop-actions"></div>';
    }
    node.dataset.pid = p.id;
    node.querySelector('.rsi-prop-head b').textContent = p.title || '';
    const badge = node.querySelector('.rsi-badge');
    badge.className = 'rsi-badge ' + (p.status || '');
    badge.textContent = p.status || '';
    node.querySelector('.rsi-prop-body').textContent = p.rationale || '';
    const codes = node.querySelectorAll('.rsi-prop-change code');
    codes[0].textContent = p.old_value == null ? '' : p.old_value;
    codes[1].textContent = p.new_value == null ? '' : p.new_value;
    node.querySelector('.rsi-prop-actions').innerHTML =
      p.status === 'pending'
        ? `<button class="btn sm rsi-decide" data-id="${p.id}" data-decision="approved">批准并生效</button>
        <button class="btn ghost sm rsi-decide" data-id="${p.id}" data-decision="rejected">拒绝</button>`
        : (p.status === 'approved'
          ? `<button class="btn ghost sm rsi-decide" data-id="${p.id}" data-decision="rolled_back">回滚</button>`
          : '');
    return node;
  });
  bindRsiDecide(listEl);
}

function renderRsiApplied(items) {
  const box = document.getElementById('rsi-applied');
  const stat = document.getElementById('rsi-applied-stat');
  if (!box) return;
  if (stat) stat.textContent = items.length
    ? `当前生效 ${items.length} 条：已注入卡卡提示词 / 技能参数，可随时停用回滚。`
    : '当前没有生效的改进：批准提案后会立刻改变卡卡的回答方式。';
  box.innerHTML = items.map(a => `
    <div class="rsi-prop">
      <div class="rsi-prop-head"><b>${esc(a.text)}</b><span class="rsi-badge approved">生效中</span></div>
      <div class="rsi-prop-body">${esc(a.target_key)}${a.category === 'skill_param' ? ' · 技能参数' : ' · 回答偏好'}</div>
      <div class="rsi-prop-actions"><button class="btn ghost sm rsi-decide" data-id="${a.proposal_id}" data-decision="rolled_back">停用</button></div>
    </div>`).join('');
  bindRsiDecide(box);
}

const btnRsiSave = document.getElementById('btn-rsi-save');
if (btnRsiSave) btnRsiSave.onclick = async () => {
  try {
    await api('/api/kaka/rsi/config', { method: 'POST', body: {
      enabled: document.getElementById('rsi-enabled').value === '1',
      min_samples: Number(document.getElementById('rsi-min').value),
      window: Number(document.getElementById('rsi-window').value)
    }});
    toast('RSI 配置已保存'); loadRsi();
  } catch (e) { toast(e.message, true); }
};
const btnRsiGen = document.getElementById('btn-rsi-generate');
if (btnRsiGen) btnRsiGen.onclick = async () => {
  btnRsiGen.disabled = true;
  try {
    const r = await api('/api/kaka/rsi/generate', { method: 'POST', body: {} });
    if (r.error) toast(r.error, true);
    else if (r.count) toast(`生成 ${r.count} 条新提案${r.llm ? '（含模型提炼）' : ''}`);
    else toast('没有新的可改进点：同类提案已在待审或已生效');
    loadRsi();
  } catch (e) { toast(e.message, true); }
  finally { btnRsiGen.disabled = false; }
};

const stBackend = document.getElementById('st-backend');
const stConnFields = document.getElementById('st-conn-fields');
if (stBackend && stConnFields) {
  stBackend.onchange = () => {
    stConnFields.style.display = stBackend.value === 'sqlite' ? 'none' : '';
  };
}
const btnStorageSave = document.getElementById('btn-storage-save');
if (btnStorageSave) btnStorageSave.onclick = async () => {
  const body = {
    backend: stBackend.value,
    host: document.getElementById('st-host').value.trim(),
    port: document.getElementById('st-port').value.trim(),
    database: document.getElementById('st-database').value.trim(),
    user: document.getElementById('st-user').value.trim(),
    password: document.getElementById('st-password').value.trim(),
    sslmode: document.getElementById('st-sslmode').value.trim(),
  };
  const result = document.getElementById('storage-result');
  btnStorageSave.disabled = true;
  try {
    const r = await api('/api/settings/storage', { method: 'POST', body });
    if (r.restart_required) {
      result.textContent = '已保存，重启服务后生效';
      setTimeout(() => reloadPreservingScroll(), 900);
    } else {
      result.textContent = '没有需要保存的改动';
    }
    document.getElementById('st-password').value = '';
  } catch (e) {
    result.textContent = e.message || '保存失败';
    if (result.classList) result.classList.add('err-text');
  } finally {
    btnStorageSave.disabled = false;
  }
};

const btnMailSave = document.getElementById('btn-mail-save');
if (btnMailSave) btnMailSave.onclick = async () => {
  const body = {
    enabled: document.getElementById('mail-enabled').value === '1',
    host: document.getElementById('mail-host').value.trim(),
    port: document.getElementById('mail-port').value.trim(),
    username: document.getElementById('mail-user').value.trim(),
    password: document.getElementById('mail-password').value.trim(),
    from_addr: document.getElementById('mail-from').value.trim(),
    use_ssl: document.getElementById('mail-ssl').value === '1',
  };
  const result = document.getElementById('mail-result');
  btnMailSave.disabled = true;
  try {
    await api('/api/settings/mail', { method: 'POST', body });
    result.textContent = '已保存，重启服务后生效';
    document.getElementById('mail-password').value = '';
    setTimeout(() => reloadPreservingScroll(), 900);
  } catch (e) {
    result.textContent = e.message || '保存失败';
  } finally {
    btnMailSave.disabled = false;
  }
};
const btnMailTest = document.getElementById('btn-mail-test');
if (btnMailTest) btnMailTest.onclick = async () => {
  const to = document.getElementById('mail-test-to').value.trim();
  const result = document.getElementById('mail-result');
  if (!to) { result.textContent = '请填写测试收件邮箱'; return; }
  btnMailTest.disabled = true;
  result.textContent = '发送中…';
  try {
    await api('/api/settings/mail/test', { method: 'POST', body: { to } });
    result.textContent = '测试邮件已发送，请查收';
  } catch (e) {
    result.textContent = e.message || '发送失败';
  } finally {
    btnMailTest.disabled = false;
  }
};

document.addEventListener('DOMContentLoaded', () => { loadAiTools(); loadAiToolAudit(); loadSkills(); loadRsi(); });
