/* 第十八版实验能力扩展：环境体检 / 外部导入 / 回归看护 / 人工评估 / 指标口径 */
(function () {
  const EXP = window.__EXP__ || {};
  const EID = EXP.id;
  const modal = document.getElementById('cap-modal');
  const body = document.getElementById('cap-body');
  const titleEl = document.getElementById('cap-title');
  if (!modal || !body || !EID) return;

  function close() {
    modal.style.display = 'none';
    body.innerHTML = '';
  }
  function open(title, html, bind) {
    titleEl.textContent = title;
    body.innerHTML = html;
    modal.style.display = 'flex';
    if (bind) bind();
  }
  document.getElementById('cap-close').onclick = close;
  modal.onclick = e => { if (e.target === modal) close(); };
  document.addEventListener('keydown', e => {
    if (modal.style.display !== 'none' && e.key === 'Escape') close();
  });

  function badge(status) {
    const map = { ok: ['ok', '通过'], pass: ['ok', '通过'], improved: ['ok', '改善'],
      regressed: ['fail', '退化'], incomparable: ['warn', '不可比'],
      warn: ['warn', '提醒'], fail: ['fail', '阻塞'], error: ['fail', '失败'],
      running: ['run', '进行中'], blocked_budget: ['warn', '预算不足'] };
    const m = map[status] || ['idle', status || '—'];
    return '<span class="badge ' + m[0] + '">' + esc(m[1]) + '</span>';
  }
  function runText(r) {
    return '#' + r.id + ' · ' + (r.finished_at || r.started_at ?
      fmtTime(r.finished_at || r.started_at) : '—') + ' · ' + (r.status || '');
  }
  function fmtNum(v, digits) {
    if (v === null || v === undefined || v === '') return '—';
    const n = Number(v);
    if (!isFinite(n)) return esc(v);
    return digits ? n.toFixed(digits) : String(n);
  }

  /* ---------------- E5 环境体检 ---------------- */
  function openEnvcheck() {
    const ds = (EXP.datasets || []).map(d =>
      '<label class="tiny" style="display:flex;gap:6px;align-items:center">' +
      '<input type="checkbox" class="ec-ds" value="' + d.id + '"> ' +
      esc(d.name || ('#' + d.id)) + ' ' + esc(d.version || '') + '</label>').join('');
    open('开跑前环境体检', `
      <p class="hint" style="margin:0 0 10px">在选定主机上做一组有界检查（每项 ≤10 秒）：解释器、依赖 import、磁盘、
      显存、数据路径。体检不写审计、不建 run；失败项会阻塞启动，也可以强制跳过（写审计）。</p>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
        <label class="field"><span>预估磁盘（GB）</span><input type="number" id="ec-disk" value="1" min="0" step="0.5"></label>
        <label class="field"><span>GPU 显存需求（GB，0=不要求）</span><input type="number" id="ec-gpu" value="0" min="0" step="0.5"></label>
      </div>
      <div class="field"><span>绑定数据集（可选）</span><div style="display:flex;flex-wrap:wrap;gap:6px 14px">${ds || '<span class="tiny faint">没有可绑定的数据版本</span>'}</div></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin:10px 0">
        <button class="btn primary" id="ec-run">开始体检</button>
        <button class="btn ghost sm" id="ec-refresh">忽略缓存重跑</button>
        <span class="tiny faint" id="ec-hint"></span>
      </div>
      <div id="ec-out"></div>`, () => {
      const run = async (force) => {
        const out = document.getElementById('ec-out');
        out.innerHTML = '<div class="tiny faint">正在体检，最多约 1 分钟…</div>';
        const dsIds = Array.from(document.querySelectorAll('.ec-ds:checked')).map(x => Number(x.value));
        try {
          const r = await api('/api/experiments/' + EID + '/envcheck', {
            method: 'POST',
            body: { dataset_ids: dsIds, disk_gb: Number(document.getElementById('ec-disk').value || 0),
              gpu_gb: Number(document.getElementById('ec-gpu').value || 0), refresh: !!force }
          });
          renderEnvcheck(out, r);
          const start = document.createElement('div');
          start.style.cssText = 'display:flex;gap:8px;flex-wrap:wrap;margin-top:10px';
          start.innerHTML = r.ok
            ? '<button class="btn primary" id="ec-start">体检通过，启动运行</button>'
            : '<button class="btn danger" id="ec-force">强制跳过体检并启动（写审计）</button>';
          out.appendChild(start);
          const startBtn = document.getElementById('ec-start');
          const forceBtn = document.getElementById('ec-force');
          const launch = async (force) => {
            try {
              const res = await api('/api/experiments/' + EID + '/run', {
                method: 'POST',
                body: { dataset_ids: dsIds, skip_envcheck: true, force: !!force,
                  gpu_gb: Number(document.getElementById('ec-gpu').value || 0),
                  disk_gb: Number(document.getElementById('ec-disk').value || 0) }
              });
              if (res.queued) toast('已排队，空位后自动启动');
              else toast('已启动 run #' + res.run_id);
              close();
              setTimeout(() => location.reload(), 800);
            } catch (e) { toast(e.message, true); }
          };
          if (startBtn) startBtn.onclick = () => launch(false);
          if (forceBtn) forceBtn.onclick = () => launch(true);
        } catch (e) {
          out.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>';
        }
      };
      document.getElementById('ec-run').onclick = () => run(false);
      document.getElementById('ec-refresh').onclick = () => run(true);
    });
  }
  function renderEnvcheck(out, r) {
    if (r.error) { out.innerHTML = '<div class="tiny err">' + esc(r.error) + '</div>'; return; }
    let h = '<div class="hint" style="margin-bottom:8px">' + badge(r.ok ? 'ok' : 'fail') +
      ' ' + esc(r.summary || '') + (r.cached ? ' <span class="tiny faint">（缓存结果）</span>' : '') + '</div>';
    h += '<table class="grid-table" style="width:100%"><thead><tr><th>检查</th><th>结果</th><th>详情</th><th>怎么修</th></tr></thead><tbody>';
    (r.checks || []).forEach(c => {
      h += '<tr><td>' + esc(c.label) + '</td><td>' + badge(c.status) + '</td><td class="tiny">' +
        esc(c.detail) + '</td><td class="tiny">' + esc(c.fix || '') + '</td></tr>';
    });
    h += '</tbody></table>';
    out.innerHTML = h;
  }

  /* ---------------- E2 外部导入 ---------------- */
  function openImport() {
    open('导入外部 run', `
      <p class="hint" style="margin:0 0 10px">把 W&B / MLflow / TensorBoard / CSV 的旧实验读进同一台账。
      导入的 run 是只读记录（host_id=0、状态固定 finished），可以看曲线、进对比与台账，但不能启动 / 续跑。</p>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
        <label class="field"><span>来源格式</span>
          <select id="im-source"><option value="auto">自动识别</option>
          <option value="csv">CSV（长表 / 宽表）</option>
          <option value="json">JSON 清单</option>
          <option value="tensorboard">TensorBoard（需安装 tensorboard）</option></select></label>
        <label class="field"><span>文件</span><input type="file" id="im-file" accept=".csv,.json,.txt"></label>
      </div>
      <div class="field"><span>或直接粘贴 CSV / JSON 文本</span>
        <textarea id="im-text" rows="6" placeholder="step,acc,loss&#10;1,0.8,0.5" style="width:100%"></textarea></div>
      <details style="margin-bottom:8px"><summary class="tiny faint">字段映射（可选，CSV 列名不是标准写法时用）</summary>
        <textarea id="im-map" rows="2" style="width:100%" placeholder='{"metric":"name","value":"score","step":"epoch","run_id":"run"}'></textarea></details>
      <div style="display:flex;gap:8px;margin:8px 0">
        <button class="btn" id="im-preview">预览前 20 行</button>
        <button class="btn primary" id="im-commit" disabled>确认导入</button>
      </div>
      <div id="im-out"></div>`, () => {
      const readPayload = async () => {
        const f = document.getElementById('im-file').files[0];
        let text = document.getElementById('im-text').value;
        let filename = 'import.csv';
        if (f) {
          filename = f.name;
          try { text = await f.text(); } catch (e) { text = ''; }
        }
        let mapping = {};
        try { mapping = JSON.parse(document.getElementById('im-map').value || '{}'); } catch (e) { mapping = {}; }
        return { source: document.getElementById('im-source').value,
          filename: filename, text: text, mapping: mapping };
      };
      let previewOk = false;
      document.getElementById('im-preview').onclick = async () => {
        const out = document.getElementById('im-out');
        try {
          const p = await readPayload();
          const r = await api('/api/experiments/' + EID + '/import/preview', { method: 'POST', body: p });
          previewOk = true;
          document.getElementById('im-commit').disabled = false;
          let h = '<div class="hint">识别为 ' + esc(r.format || '') + '，共 ' + r.run_count +
            ' 条 run、' + r.metric_count + ' 个指标点。</div>';
          if ((r.warnings || []).length) h += '<div class="tiny warn-text">' + r.warnings.map(esc).join('<br>') + '</div>';
          if ((r.existing || []).length) h += '<div class="tiny warn-text">已导入过：' +
            r.existing.map(x => '#' + x.run_id + '（' + esc(x.external_id) + '）').join('、') + '</div>';
          h += '<table class="grid-table" style="width:100%;margin-top:8px"><thead><tr><th>run</th><th>指标数</th></tr></thead><tbody>' +
            (r.runs || []).map(x => '<tr><td class="tiny mono">' + esc(x.external_id) + '</td><td>' + x.metric_count + '</td></tr>').join('') +
            '</tbody></table>';
          if ((r.sample || []).length) h += '<div class="tiny faint" style="margin-top:6px">样例：' +
            r.sample.slice(0, 6).map(x => esc(x.name) + '=' + fmtNum(x.value) + '@' + (x.step == null ? '—' : x.step)).join('，') + '</div>';
          out.innerHTML = h;
        } catch (e) {
          previewOk = false;
          document.getElementById('im-commit').disabled = true;
          out.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>';
        }
      };
      document.getElementById('im-commit').onclick = async () => {
        if (!previewOk) return;
        const out = document.getElementById('im-out');
        try {
          const p = await readPayload();
          const r = await api('/api/experiments/' + EID + '/import', { method: 'POST', body: p });
          let h = '<div class="hint">已导入 ' + (r.created || []).length + ' 条 run。</div>';
          if ((r.created || []).length) h += '<div class="tiny">' +
            r.created.map(x => '<a href="/exp/' + EID + '#run-' + x.run_id + '" style="color:var(--accent)">#' +
              x.run_id + '</a>').join('、') + '</div>';
          if ((r.duplicated || []).length) h += '<div class="tiny warn-text">重复未导入：' +
            r.duplicated.map(x => '#' + x.run_id + '（' + esc(x.external_id) + '）').join('、') + '</div>';
          if ((r.failed || []).length) h += '<div class="tiny err">失败：' +
            r.failed.map(x => esc(x.external_id) + ' ' + esc(x.error)).join('<br>') + '</div>';
          out.innerHTML = h;
          setTimeout(() => location.reload(), 1800);
        } catch (e) {
          out.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>';
        }
      };
    });
  }

  /* ---------------- E1 回归看护 ---------------- */
  function openRegression() {
    open('回归看护', '<div class="tiny faint">加载中…</div>');
    api('/api/experiments/' + EID + '/regression-watch').then(d => {
      const w = d.watch || {};
      const opts = (d.finished_runs || []).map(r =>
        '<option value="' + r.id + '"' + (Number(w.baseline_run_id) === Number(r.id) ? ' selected' : '') + '>' +
        runText(r) + '</option>').join('');
      const result = w.last_result || {};
      const status = w.last_status || result.status || '';
      const metricRows = (result.metrics || []).map(m =>
        '<tr><td>' + esc(m.name) + '</td><td>' + fmtNum(m.baseline) + '</td><td>' + fmtNum(m.new) +
        '</td><td>' + fmtNum(m.delta) + '</td><td>' + badge(m.status) + '</td></tr>').join('');
      body.innerHTML = `
        <p class="hint" style="margin:0 0 10px">选定一次 run 作为基线，到点用现有队列重跑（tag=回归）。
        跑完先判「还能不能比」：不能比就报「材料已变」，能比就按容差给 通过 / 退化 / 改善。</p>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
          <label class="field" style="display:flex;align-items:center;gap:8px"><input type="checkbox" id="rg-enabled" ${w.enabled ? 'checked' : ''}> 开启回归看护</label>
          <label class="field"><span>频率</span><select id="rg-cadence">
            <option value="daily" ${w.cadence === 'daily' ? 'selected' : ''}>每天</option>
            <option value="weekly" ${!w.cadence || w.cadence === 'weekly' ? 'selected' : ''}>每周</option></select></label>
          <label class="field"><span>基线 run</span><select id="rg-baseline"><option value="">— 选一次已结束的 run —</option>${opts}</select></label>
          <label class="field"><span>下次运行</span><input type="text" disabled value="${w.next_run_at ? fmtTime(w.next_run_at) : '开启后排期'}"></label>
        </div>
        <label class="field"><span>容差（JSON，按指标名；可用 __default__ 兜底）</span>
          <textarea id="rg-tol" rows="3" style="width:100%">${esc(JSON.stringify(w.tolerance || {}, null, 2))}</textarea></label>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin:8px 0">
          <button class="btn primary" id="rg-save">保存</button>
          <button class="btn" id="rg-now">立即回归一次</button>
          <span class="tiny faint" id="rg-hint">${w.next_reason ? esc(w.next_reason) : ''}</span>
        </div>
        <div class="hint" style="margin:8px 0">${badge(status)} ${esc(result.summary || '还没有回归结果')}</div>
        ${metricRows ? '<table class="grid-table" style="width:100%"><thead><tr><th>指标</th><th>基线</th><th>本次</th><th>变化</th><th>判定</th></tr></thead><tbody>' + metricRows + '</tbody></table>' : ''}
        ${(result.changes || []).length ? '<div class="tiny warn-text" style="margin-top:6px">材料变化：' + result.changes.map(c => esc(c.kind + '·' + c.label)).join('；') + '</div>' : ''}
        <div class="tiny faint" style="margin-top:8px">回归 run：${(d.regression_runs || []).length ? d.regression_runs.map(r => '#' + r.id + '（' + r.status + '）').join('、') : '还没有'}</div>`;
      const payload = (runNow) => {
        let tol = {};
        try { tol = JSON.parse(document.getElementById('rg-tol').value || '{}'); } catch (e) { throw new Error('容差不是合法 JSON'); }
        return { enabled: document.getElementById('rg-enabled').checked,
          cadence: document.getElementById('rg-cadence').value,
          baseline_run_id: Number(document.getElementById('rg-baseline').value || 0),
          tolerance: tol, run_now: !!runNow };
      };
      document.getElementById('rg-save').onclick = async () => {
        try { await api('/api/experiments/' + EID + '/regression-watch', { method: 'POST', body: payload(false) });
          toast('回归看护已保存'); openRegression(); } catch (e) { toast(e.message, true); }
      };
      document.getElementById('rg-now').onclick = async () => {
        try { await api('/api/experiments/' + EID + '/regression-watch', { method: 'POST', body: payload(true) });
          toast('已安排立即回归，巡检线程会在 1 分钟内起跑'); openRegression(); } catch (e) { toast(e.message, true); }
      };
    }).catch(e => { body.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; });
  }

  /* ---------------- E3 人工评估 ---------------- */
  function openHumaneval() {
    open('人工评估与盲评', '<div class="tiny faint">加载中…</div>');
    Promise.all([
      api('/api/experiments/' + EID + '/eval-tasks'),
      api('/api/experiments/' + EID + '/regression-watch')
    ]).then(([tasks, watch]) => {
      const runs = (watch.finished_runs || []);
      const runOpts = runs.map(r => '<label class="tiny" style="display:flex;gap:6px;align-items:center">' +
        '<input type="checkbox" class="he-run" value="' + r.id + '"> ' + runText(r) + '</label>').join('');
      const list = (tasks.items || []).map(t => `
        <tr><td>#${t.id} ${esc(t.title)}${t.blind ? ' <span class="badge idle">盲评</span>' : ''}</td>
        <td class="tiny">${t.item_count} 题 · ${t.done_count}/${t.assignment_count} 已评</td>
        <td class="tiny">${esc(t.status)}</td>
        <td class="tiny">
          <a class="btn ghost sm" href="/eval/${t.id}" target="_blank" rel="noopener">评分页</a>
          <button class="btn ghost sm" data-he-stats="${t.id}">结果</button>
          ${t.is_creator ? `<button class="btn ghost sm" data-he-close="${t.id}">${t.status === 'closed' ? '重新开放' : '关闭'}</button>
          <button class="btn ghost sm danger" data-he-del="${t.id}">删除</button>` : ''}
        </td></tr>`).join('');
      body.innerHTML = `
        <p class="hint" style="margin:0 0 10px">从 run 的总结 / 报告抽样成题；支持 A/B 两臂或单臂多维评分。
        盲化会隐藏 run 与实验名、随机顺序，提交后锁定；创建者不能评自己的题。</p>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
          <label class="field"><span>任务标题</span><input type="text" id="he-title" placeholder="例：生成质量盲评 · 第一轮"></label>
          <label class="field"><span>评分维度（逗号分隔，默认 整体质量）</span><input type="text" id="he-dims" placeholder="整体质量,可读性,说服力"></label>
          <label class="field" style="display:flex;align-items:center;gap:10px"><input type="checkbox" id="he-blind" checked> 盲评（隐藏 run / 臂）
            <input type="checkbox" id="he-ab"> A/B 两臂</label>
          <label class="field"><span>评者 user id（逗号分隔；留空=项目成员，不含自己）</span><input type="text" id="he-raters" placeholder="留空自动分派"></label>
        </div>
        <div class="field"><span>选题（已结束 run，可多选；A/B 时按勾选顺序两两成对）</span>
          <div style="max-height:140px;overflow:auto;display:flex;flex-direction:column;gap:4px">${runOpts || '<span class="tiny faint">还没有已结束的 run</span>'}</div></div>
        <button class="btn primary" id="he-create">创建并分派</button>
        <div style="margin-top:14px"><table class="grid-table" style="width:100%"><thead><tr><th>任务</th><th>进度</th><th>状态</th><th></th></tr></thead><tbody>${list || '<tr><td colspan="4" class="tiny faint">还没有评估任务</td></tr>'}</tbody></table></div>
        <div id="he-out" style="margin-top:10px"></div>`;
      document.getElementById('he-create').onclick = async () => {
        const runIds = Array.from(document.querySelectorAll('.he-run:checked')).map(x => Number(x.value));
        const dims = (document.getElementById('he-dims').value || '').split(/[,，]/).map(s => s.trim()).filter(Boolean);
        const rubric = (dims.length ? dims : ['整体质量']).map(k => ({ key: k, label: k, min: 1, max: 5, type: 'scale' }));
        const raterIds = (document.getElementById('he-raters').value || '').split(/[,，]/).map(s => s.trim()).filter(Boolean).map(Number);
        try {
          const r = await api('/api/experiments/' + EID + '/eval-tasks', { method: 'POST', body: {
            title: document.getElementById('he-title').value.trim() || '人工评估',
            rubric: rubric, blind: document.getElementById('he-blind').checked,
            ab: document.getElementById('he-ab').checked, run_ids: runIds, rater_ids: raterIds } });
          toast('已创建，分派 ' + (r.assigned || 0) + ' 题次' + (r.warning ? '：' + r.warning : ''));
          openHumaneval();
        } catch (e) { toast(e.message, true); }
      };
      body.querySelectorAll('[data-he-stats]').forEach(btn => btn.onclick = () => loadEvalStats(Number(btn.dataset.heStats)));
      body.querySelectorAll('[data-he-close]').forEach(btn => btn.onclick = async () => {
        try { await api('/api/eval-tasks/' + btn.dataset.heClose + '/close', { method: 'POST', body: {} });
          openHumaneval(); } catch (e) { toast(e.message, true); }
      });
      body.querySelectorAll('[data-he-del]').forEach(btn => btn.onclick = async () => {
        if (!await confirmDanger({ title: '删除评估任务', level: 'warn', message: '评分与分派会一起删除，不能恢复。', confirmText: '删除' })) return;
        try { await api('/api/eval-tasks/' + btn.dataset.heDel, { method: 'DELETE' });
          openHumaneval(); } catch (e) { toast(e.message, true); }
      });
    }).catch(e => { body.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; });
  }

  async function loadEvalStats(tid) {
    const out = document.getElementById('he-out');
    try {
      const r = await api('/api/eval-tasks/' + tid + '/results', { fresh: true });
      const s = r.stats || {};
      let h = '<div class="hint">评者 ' + (s.rater_count || 0) + ' 人 · 完成 ' + (s.completed || 0) +
        '/' + (s.expected || 0) + ' 题次 · ICC(2,1) ' + (s.icc == null ? '—' : Number(s.icc).toFixed(3)) + '</div>';
      const kappas = Object.keys(s.kappas || {});
      if (kappas.length) h += '<div class="tiny">Cohen κ：' + kappas.map(k => esc(k) + '=' + Number(s.kappas[k]).toFixed(3)).join('，') + '</div>';
      const arms = s.arms || {};
      const armKeys = Object.keys(arms);
      if (armKeys.length) h += '<div class="tiny">各臂均值：' + armKeys.map(k => esc(k) + '=' +
        fmtNum(arms[k].mean, 3) + '（n=' + arms[k].n + '）').join('，') + '</div>';
      if (s.win_rate) h += '<div class="tiny">两臂胜率：' + ({ A: 'A 更好', B: 'B 更好', tie: '持平' })[s.win_rate.winner] + '</div>';
      if ((s.disagreements || []).length) {
        h += '<div class="tiny warn-text" style="margin-top:4px">分歧题（≥2 分）：' +
          s.disagreements.slice(0, 8).map(d => '#' + d.item_id + '（' + esc(d.dimension) + ' 差 ' + d.gap + '）').join('、') + '</div>';
      }
      h += '<div style="margin-top:6px"><a class="btn ghost sm" href="/eval/' + tid + '" target="_blank" rel="noopener">打开评分页</a> ' +
        '<a class="btn ghost sm" href="/api/eval-tasks/' + tid + '/ratings.csv" target="_blank" rel="noopener">导出评分 CSV</a></div>';
      out.innerHTML = h;
    } catch (e) { out.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
  }

  /* ---------------- E4 指标口径 ---------------- */
  function openMetricDefs() {
    open('指标口径', '<div class="tiny faint">加载中…</div>');
    api('/api/experiments/' + EID + '/metric-defs').then(d => {
      const rows = (d.items || []).map(m => `
        <tr><td>${esc(m.name)}</td><td class="tiny">${esc((m.aliases || []).join(', '))}</td>
        <td class="tiny">${esc(m.unit || '—')}</td><td class="tiny">${esc(m.direction || '—')}</td>
        <td class="tiny">${esc(m.agg || '—')}</td><td class="tiny">${m.decimals || 0}</td>
        <td class="tiny">${m.experiment_id ? '实验覆盖' : '项目级'}</td>
        <td><button class="btn ghost sm danger" data-md-del="${m.id}">删除</button></td></tr>`).join('');
      body.innerHTML = `
        <p class="hint" style="margin:0 0 10px">给指标登记单位、方向、别名与聚合口径。图表 / 报告 / 护栏 / 台账按同一套口径走；
        未登记的指标保持原行为，不会被迫改名。</p>
        <table class="grid-table" style="width:100%"><thead><tr><th>指标</th><th>别名</th><th>单位</th><th>方向</th><th>聚合</th><th>小数位</th><th>作用域</th><th></th></tr></thead>
        <tbody>${rows || '<tr><td colspan="8" class="tiny faint">还没有登记指标</td></tr>'}</tbody></table>
        <div class="sec-head" style="margin-top:16px"><div class="sec-title">登记 / 覆盖</div></div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
          <label class="field"><span>指标名</span><input type="text" id="md-name" placeholder="acc"></label>
          <label class="field"><span>别名（逗号分隔）</span><input type="text" id="md-aliases" placeholder="accuracy, top1"></label>
          <label class="field"><span>单位</span><input type="text" id="md-unit" placeholder="%"></label>
          <label class="field"><span>方向</span><select id="md-direction"><option value="">未设置</option><option value="higher">越高越好</option><option value="lower">越低越好</option></select></label>
          <label class="field"><span>聚合</span><select id="md-agg"><option value="">未设置</option><option value="last">最后一次</option><option value="best">最优</option><option value="mean">均值</option></select></label>
          <label class="field"><span>小数位</span><input type="number" id="md-decimals" value="0" min="0" max="8"></label>
        </div>
        <label class="field"><span>说明</span><input type="text" id="md-desc" placeholder="口径说明（可选）"></label>
        <button class="btn primary" id="md-save">保存（实验级覆盖）</button>
        <span class="tiny faint" style="margin-left:8px">项目级登记在「项目管理 → 指标口径」</span>`;
      document.getElementById('md-save').onclick = async () => {
        try {
          await api('/api/experiments/' + EID + '/metric-defs', { method: 'POST', body: {
            name: document.getElementById('md-name').value.trim(),
            aliases: document.getElementById('md-aliases').value,
            unit: document.getElementById('md-unit').value.trim(),
            direction: document.getElementById('md-direction').value,
            agg: document.getElementById('md-agg').value,
            decimals: Number(document.getElementById('md-decimals').value || 0),
            description: document.getElementById('md-desc').value.trim() } });
          toast('已保存'); openMetricDefs();
        } catch (e) { toast(e.message, true); }
      };
      body.querySelectorAll('[data-md-del]').forEach(btn => btn.onclick = async () => {
        try { await api('/api/experiments/' + EID + '/metric-defs/' + btn.dataset.mdDel,
          { method: 'DELETE' }); openMetricDefs(); } catch (e) { toast(e.message, true); }
      });
    }).catch(e => { body.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; });
  }

  /* ---------------- J2 错误分析台 ---------------- */
  let EA = { reviews: [], artifacts: [], columns: [], preview: null, rid: 0, filter: 'all', sample: 50 };

  function eaBadge(status) {
    const m = { new: ['idle', '待复核'], reviewed: ['run', '已复核'], fixed: ['ok', '已修复'], wontfix: ['warn', '不修'] }[status] || ['idle', status || '—'];
    return '<span class="badge ' + m[0] + '">' + esc(m[1]) + '</span>';
  }
  function eaFmtTime(ts) {
    if (!ts) return '—';
    try { return new Date(Number(ts) * 1000).toLocaleString(); } catch (e) { return '—'; }
  }
  function eaTagsHtml(tags) {
    return (tags || []).map(t => '<span class="badge idle">' + esc(t) + '</span>').join(' ');
  }
  function eaDatalist() {
    const tags = Array.from(new Set(EA.reviews.flatMap(r => ((r.stats || {}).all_tag_counts || []).map(x => x.tag))));
    return '<datalist id="ea-tags">' + tags.map(t => '<option value="' + esc(t) + '">').join('') + '</datalist>';
  }

  async function openErrorAnalysis() {
    open('错误分析', '<div class="tiny faint">加载中…</div>');
    try {
      const [r, a] = await Promise.all([
        api('/api/experiments/' + EID + '/error-reviews'),
        api('/api/experiments/' + EID + '/artifacts'),
      ]);
      EA.reviews = r.items || [];
      EA.artifacts = (a.items || []).filter(x => /\.(csv|jsonl|ndjson)$/i.test(x.name || x.path || ''));
      renderErrorHome();
    } catch (e) {
      body.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>';
    }
  }

  function renderErrorHome() {
    const rows = EA.reviews.map(rv => {
      const st = rv.stats || {};
      const tags = (st.tag_counts || []).map(t => esc(t.tag) + '×' + t.n).join('、') || '—';
      return `<tr>
        <td><b>#${rv.id}</b> <span class="tiny faint">${esc(rv.source_kind || '')} · ${esc(eaFmtTime(rv.created_at))}</span>
          <div>${esc(rv.source_name || '')}</div>
          <div class="tiny faint">run ${rv.run_id ? '#' + rv.run_id : '—'} · ${esc((rv.filter || {}).mode || 'wrong')} 筛选</div></td>
        <td>${rv.total} 行 / 错误 <b>${rv.wrong}</b></td>
        <td class="tiny">${tags}</td>
        <td class="tiny">
          <label style="display:block"><input type="checkbox" data-ea-attach="report" data-rid="${rv.id}" ${rv.attach_report ? 'checked' : ''}> 附到实验报告</label>
          <label style="display:block"><input type="checkbox" data-ea-attach="paper" data-rid="${rv.id}" ${rv.attach_paper_kit ? 'checked' : ''}> 附到论文素材包</label>
        </td>
        <td class="tiny" style="white-space:nowrap">
          <button class="btn ghost sm" data-ea-open="${rv.id}">打开</button>
          <a class="btn ghost sm" href="/api/error-reviews/${rv.id}/export.md" target="_blank" rel="noopener">MD</a>
          <a class="btn ghost sm" href="/api/error-reviews/${rv.id}/export.csv" target="_blank" rel="noopener">CSV</a>
          ${PERM.can_write ? `<button class="btn ghost sm danger" data-ea-del="${rv.id}">删除</button>` : ''}
        </td>
      </tr>`;
    }).join('');
    const artOpts = '<option value="">— 选择已登记的 CSV / JSONL 产物 —</option>' +
      EA.artifacts.map(x => `<option value="${x.id}">#${x.id} ${esc(x.name || x.path)}（${esc(x.kind || '')}）</option>`).join('');
    const cmpOpts = EA.reviews.map(rv => `<option value="${rv.id}">#${rv.id} · ${esc((rv.source_name || '').slice(0, 40))} · run ${rv.run_id || '—'}</option>`).join('');
    body.innerHTML = `
      <p class="hint" style="margin:0 0 10px">从预测文件（CSV / JSONL）抽样错误样本：显式选列映射、自由标签、备注与复核状态；跨 review 按 sample_id 对齐看「修好 / 新坏」。只读文件、不执行内容、不调用 LLM 生成原因。</p>
      <div class="sec-head"><div class="sec-title">已有 review</div><span class="tiny faint">${EA.reviews.length} 个</span></div>
      <table class="grid-table" style="width:100%"><thead><tr><th>来源</th><th>总数 / 错误</th><th>错误类型分布</th><th>附到报告 / 素材包</th><th></th></tr></thead>
      <tbody>${rows || '<tr><td colspan="5" class="tiny faint">还没有错误分析 review；在下方从产物或上传文件新建。</td></tr>'}</tbody></table>
      <div class="sec-head" style="margin-top:16px"><div class="sec-title">新建错误分析</div><span class="tiny faint">单文件 ≤ 32MB · 最多 20000 行 · 上传的 CSV / JSONL 不会被执行</span></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <select id="ea-artifact" aria-label="选择产物" style="min-width:280px">${artOpts}</select>
        <span class="tiny faint">或</span>
        <input type="file" id="ea-file" accept=".csv,.jsonl,.ndjson" aria-label="上传预测文件">
        <button class="btn sm" id="ea-preview-btn">读取列名</button>
      </div>
      <div class="tiny faint" style="margin-top:4px">系统不做字段猜测：读取后请显式选择 label、prediction（或 score）等列。</div>
      <div id="ea-mapping" style="margin-top:10px"></div>
      ${EA.reviews.length >= 2 ? `
      <div class="sec-head" style="margin-top:18px"><div class="sec-title">跨 run 对比</div><span class="tiny faint">按 sample_id 对齐；缺 sample_id 时明确报错，不错配</span></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <select id="ea-cmp-a" aria-label="review A" style="min-width:220px">${cmpOpts}</select>
        <span class="tiny faint">vs</span>
        <select id="ea-cmp-b" aria-label="review B" style="min-width:220px">${cmpOpts}</select>
        <button class="btn sm" id="ea-cmp-btn">对比</button>
      </div>
      <div id="ea-cmp-out" style="margin-top:8px"></div>` : ''}
      ${eaDatalist()}`;
    body.querySelectorAll('[data-ea-open]').forEach(b => b.onclick = () => openErrorReview(Number(b.dataset.eaOpen)));
    body.querySelectorAll('[data-ea-del]').forEach(b => b.onclick = async () => {
      if (!await confirmDanger({ title: '删除错误分析 review', level: 'warn', confirmText: '删除',
        message: '只删除这个 review 及其样本标签；不影响实验、原产物与报告。' })) return;
      try { await api('/api/error-reviews/' + b.dataset.eaDel, { method: 'DELETE' }); openErrorAnalysis(); }
      catch (e) { toast(e.message, true); }
    });
    body.querySelectorAll('[data-ea-attach]').forEach(cb => cb.onchange = async () => {
      const key = cb.dataset.eaAttach === 'report' ? 'attach_report' : 'attach_paper_kit';
      try {
        await api('/api/error-reviews/' + cb.dataset.rid + '/attach', { method: 'POST', body: { [key]: cb.checked } });
        toast(cb.checked ? '已勾选（报告 / 素材包会带上）' : '已取消勾选');
      } catch (e) { cb.checked = !cb.checked; toast(e.message, true); }
    });
    const pv = document.getElementById('ea-preview-btn');
    if (pv) pv.onclick = previewErrorSource;
    const cmp = document.getElementById('ea-cmp-btn');
    if (cmp) cmp.onclick = compareErrorReviews;
  }

  async function previewErrorSource() {
    const aid = Number((document.getElementById('ea-artifact') || {}).value || 0);
    const f = (document.getElementById('ea-file') || {}).files && document.getElementById('ea-file').files[0];
    const out = document.getElementById('ea-mapping');
    out.innerHTML = '<div class="tiny faint">读取中…</div>';
    try {
      let r;
      if (f) {
        const fd = new FormData();
        fd.append('file', f, f.name);
        r = await api('/api/experiments/' + EID + '/error-reviews/preview', { method: 'POST', body: fd });
      } else if (aid) {
        r = await api('/api/experiments/' + EID + '/error-reviews/preview', { method: 'POST', body: { artifact_id: aid } });
      } else {
        out.innerHTML = '<div class="tiny err">先选择产物或上传 CSV / JSONL 文件</div>'; return;
      }
      EA.preview = r;
      const opts = (sel) => '<option value="">不选择</option>' + (r.columns || []).map(c => `<option value="${esc(c)}" ${c === sel ? 'selected' : ''}>${esc(c)}</option>`).join('');
      const sample = (r.sample || []).map(row => '<tr>' + (r.columns || []).map(c => '<td class="tiny">' + esc(row[c] == null ? '' : row[c]) + '</td>').join('') + '</tr>').join('');
      out.innerHTML = `<div class="tiny faint" style="margin-bottom:6px">${esc(r.source_name || '')} · ${esc(r.format || '')} · 共 ${r.total} 行；下表为前 ${Math.min(5, r.total)} 行样例</div>
        <div style="overflow:auto;max-height:150px;margin-bottom:8px"><table class="grid-table"><thead><tr>${(r.columns || []).map(c => `<th class="tiny">${esc(c)}</th>`).join('')}</tr></thead><tbody>${sample}</tbody></table></div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:8px">
          <label class="field"><span>sample_id（对齐用）</span><select id="ea-col-sample">${opts('')}</select></label>
          <label class="field"><span>text / input（预览文本）</span><select id="ea-col-text">${opts('')}</select></label>
          <label class="field"><span>label（真值，必选）</span><select id="ea-col-label">${opts('')}</select></label>
          <label class="field"><span>prediction（预测，与 score 二选一）</span><select id="ea-col-pred">${opts('')}</select></label>
          <label class="field"><span>score（分数，可选）</span><select id="ea-col-score">${opts('')}</select></label>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:end;margin-top:8px">
          <label class="field" style="margin:0"><span>错误样本筛选</span><select id="ea-filter-mode">
            <option value="wrong">label != prediction（默认）</option>
            <option value="all">全部样本</option>
            <option value="threshold">分数阈值</option>
            <option value="topk">分数 top-k</option>
          </select></label>
          <label class="field" id="ea-thresh-box" style="margin:0;display:none"><span>score 比较</span>
            <span style="display:flex;gap:4px"><select id="ea-thresh-op"><option>&lt;=</option><option>&lt;</option><option>&gt;=</option><option>&gt;</option></select>
            <input type="number" id="ea-thresh-val" step="any" placeholder="阈值" style="width:90px"></span></label>
          <label class="field" id="ea-topk-box" style="margin:0;display:none"><span>top-k</span>
            <span style="display:flex;gap:4px"><input type="number" id="ea-topk-k" min="1" value="20" style="width:80px">
            <select id="ea-topk-dir"><option value="lowest">最低</option><option value="highest">最高</option></select></span></label>
          <button class="btn primary sm" id="ea-create-btn">生成 review</button>
        </div>`;
      const mode = document.getElementById('ea-filter-mode');
      mode.onchange = () => {
        document.getElementById('ea-thresh-box').style.display = mode.value === 'threshold' ? '' : 'none';
        document.getElementById('ea-topk-box').style.display = mode.value === 'topk' ? '' : 'none';
      };
      document.getElementById('ea-create-btn').onclick = createErrorReview;
    } catch (e) { out.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
  }

  async function createErrorReview() {
    const cols = {
      sample_id: document.getElementById('ea-col-sample').value,
      text: document.getElementById('ea-col-text').value,
      label: document.getElementById('ea-col-label').value,
      prediction: document.getElementById('ea-col-pred').value,
      score: document.getElementById('ea-col-score').value,
    };
    if (!cols.label) return toast('请显式选择 label 列', true);
    if (!cols.prediction && !cols.score) return toast('请显式选择 prediction 或 score 列', true);
    const mode = document.getElementById('ea-filter-mode').value;
    const filter = { mode };
    if (mode === 'threshold') {
      filter.op = document.getElementById('ea-thresh-op').value;
      filter.value = Number(document.getElementById('ea-thresh-val').value);
      if (!Number.isFinite(filter.value)) return toast('请填写分数阈值', true);
    } else if (mode === 'topk') {
      filter.k = Number(document.getElementById('ea-topk-k').value || 0);
      filter.direction = document.getElementById('ea-topk-dir').value;
    }
    const aid = Number((document.getElementById('ea-artifact') || {}).value || 0);
    const f = (document.getElementById('ea-file') || {}).files && document.getElementById('ea-file').files[0];
    const btn = document.getElementById('ea-create-btn');
    btn.disabled = true;
    try {
      let r;
      if (f) {
        const fd = new FormData();
        fd.append('file', f, f.name);
        fd.append('columns', JSON.stringify(cols));
        fd.append('filter', JSON.stringify(filter));
        r = await api('/api/experiments/' + EID + '/error-reviews', { method: 'POST', body: fd });
      } else if (aid) {
        r = await api('/api/experiments/' + EID + '/error-reviews', { method: 'POST', body: { artifact_id: aid, columns: cols, filter } });
      } else return toast('先选择产物或上传文件', true);
      toast(`已生成 review #${r.review.id}：共 ${r.review.total} 行，错误 ${r.review.wrong} 行`);
      openErrorReview(r.review.id);
    } catch (e) { toast(e.message, true); }
    finally { btn.disabled = false; }
  }

  async function openErrorReview(rid, filter, sample) {
    EA.rid = rid;
    if (filter) EA.filter = filter;
    if (sample) EA.sample = sample;
    open('错误分析 · review #' + rid, '<div class="tiny faint">加载中…</div>');
    try {
      const d = await api(`/api/error-reviews/${rid}/cases?filter=${encodeURIComponent(EA.filter)}&sample=${Number(EA.sample || 50)}`, { noCache: true });
      renderErrorReview(d);
    } catch (e) { body.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
  }

  function renderErrorReview(d) {
    const rv = d.review, st = d.stats || {};
    const tags = d.tags || [];
    const tagOpts = tags.map(t => `<option value="${esc(t.tag)}">${esc(t.tag)}（${t.n}）</option>`).join('');
    const dist = (st.tag_counts || []).map(t => `<span class="badge idle">${esc(t.tag)} × ${t.n}</span>`).join(' ') || '<span class="tiny faint">还没有标签</span>';
    const cards = (d.cases || []).map(c => `<div class="ea-case" style="border:1px solid var(--border);border-radius:8px;padding:8px 10px;margin-bottom:8px">
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <input type="checkbox" class="ea-pick" value="${c.id}" aria-label="选择样本 ${c.id}">
        <span class="tiny faint">row ${c.row_no} · sample ${esc(c.sample_id || '—')} · #${c.id}</span>
        ${c.is_wrong ? '<span class="badge warn">错误</span>' : '<span class="badge ok">正确</span>'}
        ${eaBadge(c.status)}
        <span class="tiny">label=<b>${esc(c.label)}</b> · prediction=<b>${esc(c.prediction || '—')}</b>${c.score != null ? ' · score=' + esc(String(c.score)) : ''}</span>
      </div>
      ${c.text ? `<div class="tiny" style="margin:6px 0;white-space:pre-wrap">${esc(String(c.text).slice(0, 600))}</div>` : ''}
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:4px">
        <input class="log-tool ea-tags-input" list="ea-tags" value="${esc((c.tags || []).join(', '))}" placeholder="标签（逗号分隔）" style="width:220px" aria-label="标签">
        <input class="log-tool ea-note-input" value="${esc(c.note || '')}" placeholder="备注" style="width:220px" aria-label="备注">
        <select class="log-tool ea-status-input" aria-label="复核状态">
          <option value="new" ${c.status === 'new' ? 'selected' : ''}>待复核</option>
          <option value="reviewed" ${c.status === 'reviewed' ? 'selected' : ''}>已复核</option>
          <option value="fixed" ${c.status === 'fixed' ? 'selected' : ''}>已修复</option>
          <option value="wontfix" ${c.status === 'wontfix' ? 'selected' : ''}>不修</option>
        </select>
        ${PERM.can_write ? `<button class="btn sm" data-ea-save="${c.id}">保存</button>` : '<span class="tiny faint">只读</span>'}
      </div>
      <div class="tiny faint" style="margin-top:4px">${eaTagsHtml(c.tags)}</div>
    </div>`).join('');
    body.innerHTML = `<datalist id="ea-tags">${tags.map(t => `<option value="${esc(t.tag)}">`).join('')}</datalist>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
        <button class="btn ghost sm" id="ea-back">← 返回列表</button>
        <span class="tiny">${esc(rv.source_name || '')} · 来源 run ${rv.run_id ? '#' + rv.run_id : '—'} · 共 ${rv.total} 行 / 错误 ${rv.wrong} 行</span>
        <a class="btn ghost sm" href="/api/error-reviews/${rv.id}/export.md" target="_blank" rel="noopener">导出 Markdown</a>
        <a class="btn ghost sm" href="/api/error-reviews/${rv.id}/export.csv" target="_blank" rel="noopener">导出 CSV</a>
        <label class="tiny"><input type="checkbox" id="ea-att-report" ${rv.attach_report ? 'checked' : ''}> 附到报告</label>
        <label class="tiny"><input type="checkbox" id="ea-att-paper" ${rv.attach_paper_kit ? 'checked' : ''}> 附到论文素材包</label>
      </div>
      <div class="tiny" style="margin-bottom:6px">错误类型分布：${dist}</div>
      <div class="tiny faint" style="margin-bottom:8px">当前匹配 ${d.matched} 条，展示 ${(d.cases || []).length} 条（服务端随机抽样 ${d.sample} 条；本页随机种子不固定，可换一批）。导出为全量样本。</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px">
        <select id="ea-view-filter" class="log-tool" aria-label="筛选">
          <option value="all" ${EA.filter === 'all' ? 'selected' : ''}>全部样本</option>
          <option value="wrong" ${EA.filter === 'wrong' ? 'selected' : ''}>只看错误</option>
          <option value="new" ${EA.filter === 'new' ? 'selected' : ''}>只看未复核</option>
          <option value="wrong_unreviewed" ${EA.filter === 'wrong_unreviewed' ? 'selected' : ''}>错误且未复核</option>
        </select>
        <label class="tiny">抽样 <input id="ea-sample" type="number" min="1" max="500" value="${d.sample}" style="width:70px"></label>
        <button class="btn ghost sm" id="ea-refresh">换一批 / 应用筛选</button>
      </div>
      ${PERM.can_write ? `<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px;padding:8px;border:1px dashed var(--border);border-radius:8px">
        <span class="tiny faint">批量操作（勾选上面的样本）：</span>
        <input id="ea-batch-tags" list="ea-tags" class="log-tool" placeholder="加标签（逗号分隔）" style="width:190px" aria-label="批量加标签">
        <select id="ea-batch-status" class="log-tool" aria-label="批量状态">
          <option value="">不改状态</option><option value="reviewed">标记已复核</option>
          <option value="fixed">标记已修复</option><option value="wontfix">标记不修</option><option value="new">改回待复核</option>
        </select>
        <button class="btn sm" id="ea-batch-apply">应用到勾选样本</button>
        <button class="btn ghost sm" id="ea-pick-all">全选当前页</button>
      </div>` : ''}
      <div>${cards || '<div class="tiny faint">当前筛选下没有样本。</div>'}</div>`;
    document.getElementById('ea-back').onclick = () => openErrorAnalysis();
    document.getElementById('ea-att-report').onchange = async (e) => {
      try { await api('/api/error-reviews/' + rv.id + '/attach', { method: 'POST', body: { attach_report: e.target.checked } }); toast(e.target.checked ? '已勾选附到报告' : '已取消'); }
      catch (err) { e.target.checked = !e.target.checked; toast(err.message, true); }
    };
    document.getElementById('ea-att-paper').onchange = async (e) => {
      try { await api('/api/error-reviews/' + rv.id + '/attach', { method: 'POST', body: { attach_paper_kit: e.target.checked } }); toast(e.target.checked ? '已勾选附到论文素材包' : '已取消'); }
      catch (err) { e.target.checked = !e.target.checked; toast(err.message, true); }
    };
    document.getElementById('ea-refresh').onclick = () => {
      EA.filter = document.getElementById('ea-view-filter').value;
      EA.sample = Math.max(1, Math.min(500, Number(document.getElementById('ea-sample').value || 50)));
      openErrorReview(rv.id, EA.filter, EA.sample);
    };
    body.querySelectorAll('[data-ea-save]').forEach(b => b.onclick = async () => {
      const card = b.closest('.ea-case');
      const tags = (card.querySelector('.ea-tags-input').value || '').split(',').map(x => x.trim()).filter(Boolean);
      try {
        await api('/api/error-reviews/' + rv.id + '/cases/' + b.dataset.eaSave, { method: 'PATCH', body: {
          tags, note: card.querySelector('.ea-note-input').value, status: card.querySelector('.ea-status-input').value } });
        toast('已保存'); openErrorReview(rv.id, EA.filter, EA.sample);
      } catch (e) { toast(e.message, true); }
    });
    const pickAll = document.getElementById('ea-pick-all');
    if (pickAll) pickAll.onclick = () => body.querySelectorAll('.ea-pick').forEach(cb => { cb.checked = true; });
    const batch = document.getElementById('ea-batch-apply');
    if (batch) batch.onclick = async () => {
      const ids = Array.from(body.querySelectorAll('.ea-pick:checked')).map(cb => Number(cb.value));
      if (!ids.length) return toast('先勾选样本', true);
      const add = (document.getElementById('ea-batch-tags').value || '').split(',').map(x => x.trim()).filter(Boolean);
      const status = document.getElementById('ea-batch-status').value || '';
      const payload = { ids, add_tags: add };
      if (status) payload.status = status;
      try {
        const rr = await api('/api/error-reviews/' + rv.id + '/batch', { method: 'POST', body: payload });
        toast(`已更新 ${rr.changed} 条`); openErrorReview(rv.id, EA.filter, EA.sample);
      } catch (e) { toast(e.message, true); }
    };
  }

  async function compareErrorReviews() {
    const a = Number(document.getElementById('ea-cmp-a').value || 0);
    const b = Number(document.getElementById('ea-cmp-b').value || 0);
    const out = document.getElementById('ea-cmp-out');
    if (!a || !b) return toast('请选择两个 review', true);
    if (a === b) return toast('请选择两个不同的 review', true);
    out.innerHTML = '<div class="tiny faint">对齐中…</div>';
    try {
      const r = await api(`/api/experiments/${EID}/error-reviews/compare?left=${a}&right=${b}`);
      const counts = r.counts || {};
      const label = r.labels || {};
      const row = k => `<tr><td>${esc(label[k] || k)}</td><td><b>${counts[k] || 0}</b></td></tr>`;
      const tagBlock = (k) => {
        const arr = (r.tags || {})[k] || [];
        return arr.length ? arr.map(t => `${esc(t.tag)}×${t.n}`).join('、') : '—';
      };
      const samples = (r.samples || {}).fixed || [];
      const newWrong = (r.samples || {}).new_wrong || [];
      const sampleHtml = (list, side) => list.slice(0, 8).map(s => {
        const x = s[side.toLowerCase()] || {};
        return `<div class="tiny" style="border-top:1px dashed var(--border);padding:4px 0">
          <b>${esc(s.sample_id)}</b> · label=${esc(x.label || '—')} · prediction=${esc(x.prediction || '—')}
          ${x.case_id ? `<button class="btn ghost sm" data-ea-jump="${x.case_id}">查看样本</button>` : ''}
          <div class="faint">${esc((x.text || '').slice(0, 160))}</div>
        </div>`;
      }).join('');
      out.innerHTML = `<table class="grid-table" style="width:100%;max-width:640px"><thead><tr><th>类别（A vs B）</th><th>条数</th></tr></thead><tbody>
          ${row('fixed')}${row('new_wrong')}${row('both_wrong')}${row('both_right')}
          <tr><td>并集大小</td><td>${r.union}（仅 A ${r.only_left} · 仅 B ${r.only_right}）</td></tr>
        </tbody></table>
        <div class="tiny" style="margin-top:6px">修好标签汇总：${tagBlock('fixed')}</div>
        <div class="tiny">新坏标签汇总：${tagBlock('new_wrong')}</div>
        <div class="tiny faint" style="margin-top:4px">${esc(r.note || '')}</div>
        <div class="sec-head" style="margin-top:10px"><div class="sec-title">修好样本（A 错 B 对）</div></div>${sampleHtml(samples, 'a') || '<div class="tiny faint">无</div>'}
        <div class="sec-head" style="margin-top:10px"><div class="sec-title">新坏样本（A 对 B 错）</div></div>${sampleHtml(newWrong, 'b') || '<div class="tiny faint">无</div>'}
        <div id="ea-sample-jump" style="margin-top:8px"></div>`;
      out.querySelectorAll('[data-ea-jump]').forEach(btn => btn.onclick = async () => {
        try {
          const d2 = await api('/api/error-cases/' + btn.dataset.eaJump);
          const c = d2.case || {};
          document.getElementById('ea-sample-jump').innerHTML = `<div style="border:1px solid var(--border);border-radius:8px;padding:8px">
            <b>样本 #${c.id}</b> · row ${c.row_no} · sample ${esc(c.sample_id || '—')} · label=${esc(c.label)} · prediction=${esc(c.prediction || '—')}
            <div class="tiny" style="margin-top:4px;white-space:pre-wrap">${esc((c.text || '').slice(0, 800))}</div>
            <div class="tiny faint">tags: ${eaTagsHtml(c.tags)} · note: ${esc(c.note || '—')}</div>
          </div>`;
        } catch (e) { toast(e.message, true); }
      });
    } catch (e) { out.innerHTML = '<div class="tiny err">' + esc(e.message) + '</div>'; }
  }

  /* ---------------- 入口绑定 ---------------- */
  const bind = (id, fn) => {
    const el = document.getElementById(id);
    if (el) el.onclick = fn;
  };
  bind('btn-envcheck', openEnvcheck);
  bind('btn-import-ext', openImport);
  bind('btn-regression', openRegression);
  bind('btn-humaneval', openHumaneval);
  bind('btn-error-analysis', openErrorAnalysis);
  bind('btn-metric-def', openMetricDefs);
})();
