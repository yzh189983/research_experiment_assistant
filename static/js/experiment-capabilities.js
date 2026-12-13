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

  /* ---------------- 入口绑定 ---------------- */
  const bind = (id, fn) => {
    const el = document.getElementById(id);
    if (el) el.onclick = fn;
  };
  bind('btn-envcheck', openEnvcheck);
  bind('btn-import-ext', openImport);
  bind('btn-regression', openRegression);
  bind('btn-humaneval', openHumaneval);
  bind('btn-metric-def', openMetricDefs);
})();
