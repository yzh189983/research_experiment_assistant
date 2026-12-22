"""实验报告导出：汇总方案、结论、核验、审计、复现配置，输出 Markdown / Word / 打印 HTML。"""
import json

from core import db

_STAGE_NAMES = {
    "experiment": "实验", "plan": "方案", "code": "代码", "criteria": "判据",
    "run": "运行", "summary": "总结", "file": "文件",
}


def _load(value, default):
    if isinstance(value, default.__class__):
        return value
    try:
        return json.loads(value or "") if default is not None else default
    except Exception:
        return default


def _commit_label(run, markdown=False):
    """commit 短 SHA；推送过则附 GitHub 链接。"""
    run = run or {}
    sha = _fmt(run.get("git_sha"))
    url = run.get("remote_url") or ""
    if not sha:
        return "—"
    if not url:
        return sha
    return f"[{sha}]({url})" if markdown else f"{sha}（{url}）"


def _comparability_lines(r):
    """A2：报告里的「可比性声明」——只在不完全可比或被排除 run 时出现。"""
    comp = r.get("comparability") or {}
    excluded = r.get("excluded_runs") or []
    if not comp:
        return []
    level = comp.get("level") or "ok"
    if level == "ok" and not excluded:
        return []
    label = {"ok": "可比", "warn": "可比但有保留",
             "blocker": "不可比"}.get(level, level)
    lines = ["**可比性声明**（%s）" % label, ""]
    if comp.get("summary"):
        lines.append("- 结论：%s" % comp["summary"])
    if excluded:
        lines.append("- 未纳入统计的 run：%s" % "、".join(
            "#%s（%s）" % (e.get("run_id"), e.get("why")) for e in excluded))
    for f in (comp.get("factors") or []):
        if not f.get("ok") and f.get("severity") in ("blocker", "warn"):
            lines.append("- %s：%s → %s" % (f.get("label"), f.get("why"),
                                            f.get("suggestion")))
    lines.append("")
    return lines


def _metric_cell(report, name, value):
    """E4：按指标字典给数值补小数位与单位；未登记时与原来完全一致。"""
    mm = (report.get("metric_meta") or {}).get(str(name)) or {}
    if value in (None, ""):
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return _fmt(value)
    decimals = int(mm.get("decimals") or 0)
    text = ("%.%df" % num) % decimals if decimals else _fmt(value)
    return text + (mm.get("unit") or "")


def _human_eval(eid, uid=None):
    try:
        from core.social import humaneval
        return humaneval.summary_for_experiment(eid, uid=uid)
    except Exception:
        return []


def _human_eval_lines(r):
    rows = r.get("human_eval") or []
    if not rows:
        return []
    out = ["**人工评估**", "",
           "| 任务 | 题数 | 评者 | 已完成 | ICC(2,1) | κ | 两臂胜率 |",
           "|---|---|---|---|---|---|---|"]
    for t in rows:
        kappa = "、".join("%s=%.2f" % (k, v) for k, v in
                         (t.get("kappas") or {}).items()) or "—"
        icc = t.get("icc")
        icc_text = "%.2f" % icc if isinstance(icc, (int, float)) else "—"
        win = (t.get("win_rate") or {}).get("winner")
        win_text = {"A": "A 更好", "B": "B 更好", "tie": "持平"}.get(win, "—")
        out.append("| %s | %s | %s | %s/%s | %s | %s | %s |" % (
            _fmt(t.get("title")), _fmt(t.get("item_count")),
            _fmt(t.get("rater_count")), _fmt(t.get("completed")),
            _fmt(t.get("expected")), icc_text, kappa, win_text))
    out.append("")
    detail = [(t.get("title"), a) for t in rows for a in (t.get("ratings") or [])
              if a.get("status") == "done"][:60]
    if detail:
        out += ["**评分明细**", "",
                "| 任务 | 评者 | 题 | 臂 | 分数 | 备注 |", "|---|---|---|---|---|---|"]
        for title, a in detail:
            out.append("| %s | %s | #%s | %s | %s | %s |" % (
                _fmt(title), _fmt(a.get("rater")), _fmt(a.get("item_id")),
                _fmt(a.get("arm") or "—"),
                _fmt(json.dumps(a.get("scores") or {}, ensure_ascii=False)),
                _fmt(a.get("comment"))))
        out.append("")
    return out


def _docx_human_eval(doc, r):
    he = r.get("human_eval") or []
    if not he:
        return
    doc.add_paragraph("人工评估：")
    t_he = doc.add_table(rows=1, cols=7)
    _docx_borders(t_he)
    for i, h in enumerate(("任务", "题数", "评者", "已完成", "ICC(2,1)", "κ",
                            "两臂胜率")):
        t_he.rows[0].cells[i].text = h
    for item in he:
        cells = t_he.add_row().cells
        kappa = "、".join("%s=%.2f" % (k, v) for k, v in
                         (item.get("kappas") or {}).items()) or "—"
        icc = item.get("icc")
        cells[0].text = _fmt(item.get("title"))
        cells[1].text = _fmt(item.get("item_count"))
        cells[2].text = _fmt(item.get("rater_count"))
        cells[3].text = "%s/%s" % (_fmt(item.get("completed")),
                                   _fmt(item.get("expected")))
        cells[4].text = ("%.2f" % icc) if isinstance(icc, (int, float)) else "—"
        cells[5].text = kappa
        cells[6].text = {"A": "A 更好", "B": "B 更好", "tie": "持平"}.get(
            (item.get("win_rate") or {}).get("winner"), "—")
    detail = [(it.get("title"), a) for it in he for a in (it.get("ratings") or [])
              if a.get("status") == "done"][:60]
    if detail:
        doc.add_paragraph("评分明细：")
        t_d = doc.add_table(rows=1, cols=6)
        _docx_borders(t_d)
        for i, h in enumerate(("任务", "评者", "题", "臂", "分数", "备注")):
            t_d.rows[0].cells[i].text = h
        for title, a in detail:
            cells = t_d.add_row().cells
            cells[0].text = _fmt(title)
            cells[1].text = _fmt(a.get("rater"))
            cells[2].text = "#%s" % _fmt(a.get("item_id"))
            cells[3].text = _fmt(a.get("arm") or "—")
            cells[4].text = json.dumps(a.get("scores") or {}, ensure_ascii=False)
            cells[5].text = _fmt(a.get("comment"))


def _data_check(dataset_json):
    """G2：报告里的数据检查摘要；异常时降级为空，不影响报告生成。"""
    try:
        from core.integration import data_manifest
        return data_manifest.report_section(dataset_json)
    except Exception:
        return []


def _experiment_refs(eid):
    """G3：实验关联文献；异常时降级为空，不影响报告生成。"""
    try:
        from core.analysis import refs as refs_mod
        return refs_mod.experiment_refs(eid)
    except Exception:
        return []


def build(eid, limit_audits=200):
    """构建完整报告数据字典（调用方已校验归属）。"""
    # 归属校验由调用方负责（见 docstring），这里直接取，
    # 免得在后台导出 / 无登录上下文的定时任务里拿不到实验。
    exp = dict(db.q1("SELECT * FROM experiments WHERE id=?", (int(eid),)) or {})
    if not exp:
        return None
    runs = db.list_runs(eid)
    latest = db.latest_run(eid)
    summary = None
    if latest and latest.get("summary_json"):
        summary = _load(latest["summary_json"], {})
    plan = _load(exp.get("plan_json"), {})
    criteria = _load(exp.get("criteria_json"), {})
    criteria_history = _load(exp.get("criteria_history_json"), [])
    audits = db.list_audits(eid, limit_audits)
    usage = db.usage_summary(eid)
    env = _load(latest.get("env_json"), {}) if latest else {}
    # A2：只把彼此可比的 run 放进统计表，其余在「可比性声明」里说明为什么被排除
    from core.analysis import comparability, metric_defs
    finished = [r for r in runs if r.get("status") == "finished"]
    split = comparability.split_comparable(
        finished, grid_whitelist=db.batch_param_keys([r["id"] for r in finished]))
    return {
        "id": eid,
        "title": exp["title"],
        "innovation": exp.get("innovation", ""),
        "status": exp.get("status", ""),
        "created_at": exp.get("created_at"),
        "mode": exp.get("mode") or "autonomous",
        "plan": plan,
        "summary": summary,
        "criteria": criteria,
        "criteria_locked": bool(exp.get("criteria_locked")),
        "criteria_locked_at": exp.get("criteria_locked_at"),
        "criteria_history": criteria_history,
        "audits": audits,
        "usage": usage,
        "env": env,
        "runs": runs,
        "latest": latest,
        "verification": (summary or {}).get("verification") or {},
        "stats": _experiment_stats(eid, runs=split["kept"]),
        "comparability": split["comparability"],
        "excluded_runs": split["excluded"],
        "review": json.loads((latest or {}).get("review_json") or "{}") if latest else {},
        "ai_outputs": db.list_ai_outputs(experiment_id=eid, limit=80),
        # F1：本次运行绑定的数据版本（含指纹），报告里要能一眼看出「用的哪版数据」
        "datasets": _load((latest or {}).get("dataset_json"), []),
        # G2：本次数据版本的重叠 / 泄漏检查结果（只汇总已生成清单的版本）
        "data_check": _data_check((latest or {}).get("dataset_json")),
        # G3：实验关联的参考文献（只列被引用的）
        "refs": _experiment_refs(eid),
        # F14：GPU 成本（按主机单价 × 时长 × 卡数）
        "cost": _experiment_cost(eid),
        "code_sha": (latest or {}).get("git_sha") or "",
        # F5：用户点「统计对比」后写进 stats_json 的组间比较（含多重校正）
        "group_stats": _load((latest or {}).get("stats_json"), {}),
        # R1：好友签署过的同行复核（只取 done，撤销/过期的都不进报告）
        "peer_reviews": _peer_reviews(eid),
        # E3：人工评估（盲评任务、评分表与一致性数字）
        "human_eval": _human_eval(eid, uid=exp.get("user_id")),
        # E4：指标字典（单位 / 方向 / 小数位），报告里的数字按这套口径渲染
        # H6：多种子重复（有复制批次时才出现）
        "replication": _replication_section(eid),
        # J3：消融表（有 ablation 批次时才出现）
        "ablation": _ablation_section(eid),
        # J2：勾选附到报告的错误分析（未勾选时为空）
        "error_analysis": _error_analysis_section(eid),
        # J5：算力与能耗（仅 GPU 功耗采样，缺采样显示 — / 无采样）
        "energy": _energy_section(eid),
        "metric_meta": metric_defs.meta(
            exp.get("project_id") or 0,
            [m.get("name") for m in ((summary or {}).get("metrics_stats") or [])
             if m.get("name")],
            experiment_id=eid),
    }


def _replication_section(eid):
    try:
        from core.analysis import replication as repl_mod
        return repl_mod.report_section(eid)
    except Exception:
        return []


def _ablation_section(eid):
    try:
        from core.analysis import ablation as ablation_mod
        return ablation_mod.report_section(eid)
    except Exception:
        return []


def _error_analysis_section(eid):
    try:
        from core.analysis import errors as errors_mod
        return errors_mod.report_section(eid)
    except Exception:
        return []


def _energy_section(eid):
    try:
        from core.analysis import energy as energy_mod
        exp = db.q1("SELECT * FROM experiments WHERE id=?", (int(eid),)) or {}
        return energy_mod.experiment_energy(eid, uid=exp.get("user_id"))
    except Exception:
        return {}


def _ablation_lines(r, markdown=True):
    """J3：报告里的消融表；没有消融批次时不输出任何内容。"""
    try:
        from core.analysis import ablation as ablation_mod
        return ablation_mod.markdown_lines(r.get("ablation") or [], fmt=_fmt)
    except Exception:
        return []


def _replication_lines(r, markdown=True):
    """报告里的「重复与不确定性」：n、均值 ± 标准差、区间与边界说明。"""
    reps = r.get("replication") or []
    if not reps:
        return []
    out = ["**重复与不确定性**", ""]
    for item in reps:
        out.append("重复组 #%s：n=%s（跑完 %s），seed 策略 %s" % (
            item.get("batch_id"), item.get("n"), item.get("finished_n"),
            item.get("seed_policy")))
        for name, st in (item.get("metrics") or {}).items():
            ci = st.get("ci95")
            ci_txt = ("，95%% CI [%s, %s]" % (ci[0], ci[1])) if ci else "，样本不足不给区间"
            out.append("- %s：均值 %s ± %s（最小 %s，最大 %s）%s" % (
                name, _fmt(st.get("mean")), _fmt(st.get("std")),
                _fmt(st.get("min")), _fmt(st.get("max")), ci_txt))
        out.append("")
    out += ["边界：%s 只给离散度与区间，不写成「显著提升」；" % reps[0].get("note", ""),
            ""]
    return out


def _peer_reviews(eid):
    """报告里的「复核签署」段：谁、看什么、结论、时间、签名前缀。"""
    rows = db.q(
        """SELECT r.id, r.scope, r.verdict, r.note, r.signature, r.done_at,
                  u.username AS reviewer_name
           FROM review_requests r JOIN users u ON u.id = r.reviewer_id
           WHERE r.experiment_id=? AND r.status='done'
           ORDER BY r.done_at, r.id""", (int(eid),))
    return [{"id": int(r["id"]), "scope": r["scope"], "verdict": r["verdict"],
             "note": r["note"] or "", "signature": r["signature"] or "",
             "done_at": r["done_at"] or 0,
             "reviewer": r["reviewer_name"] or ""} for r in rows]


def _experiment_stats(eid, runs=None):
    try:
        from core import stats as stats_mod
        return stats_mod.experiment_stats(eid, runs=runs)
    except Exception:
        return {}


def _experiment_cost(eid):
    try:
        return db.experiment_gpu_cost(eid)
    except Exception:
        return {}


def process_summary(audits):
    """把审计记录压缩成一段可放进报告的"实验过程摘要"。"""
    if not audits:
        return "本次实验未记录到过程审计。"
    ordered = list(reversed(audits))
    lines = []
    for a in ordered[:40]:
        stage = _STAGE_NAMES.get(a.get("stage"), a.get("stage", ""))
        ts = db_time(a.get("ts"))
        decision = f"（{a['decision']}）" if a.get("decision") else ""
        lines.append(f"- {ts} · {stage} · {a.get('action', '')}{decision}")
    if len(ordered) > 40:
        lines.append(f"- …… 另有 {len(ordered) - 40} 条记录")
    return "\n".join(lines)


def db_time(ts):
    if not ts:
        return "—"
    from datetime import datetime
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ts)


def _fmt(v):
    if v is None or v == "":
        return "—"
    return str(v)


def _refs_markdown(items):
    try:
        from core.analysis import refs as refs_mod
        return refs_mod.markdown_section(items)
    except Exception:
        return [], []


def markdown(r):
    """生成完整 Markdown 报告，包含核验、审计与复现配置。"""
    s = r.get("summary") or {}
    p = r.get("plan") or {}
    v = r.get("verification") or {}
    out = [
        f"# {r['title']}", "",
        f"> {_fmt(s.get('verdict'))} — {_fmt(s.get('one_liner'))}", "",
        f"实验编号 No.{r['id']}　生成时间 {db_time(db.now())}　状态 {_fmt(r.get('status'))}", "",
    ]

    out += ["## 一、创新点", "", r.get("innovation", "").strip() or "—", ""]

    out += ["## 二、实验方案", ""]
    out += [f"**核心命题**：{_fmt(p.get('core_claim') or p.get('title'))}", ""]
    if p.get("hypothesis"):
        out += ["**可检验假设**"] + [f"- {x}" for x in p["hypothesis"]] + [""]
    if p.get("metrics"):
        out += ["**指标**"]
        for m in p["metrics"]:
            if isinstance(m, dict):
                out.append(f"- {m.get('name')}（{'越高越好' if m.get('higher_better') else '越低越好'}）{m.get('desc', '')}")
            else:
                out.append(f"- {m}")
        out.append("")
    if p.get("datasets"):
        out += ["**数据集**：" + "、".join(
            d.get("name", "") if isinstance(d, dict) else str(d) for d in p["datasets"]), ""]
    if p.get("success_criteria") or p.get("failure_criteria"):
        out += ["**原定判据**",
                f"- 成功：{_fmt(p.get('success_criteria'))}",
                f"- 失败：{_fmt(p.get('failure_criteria'))}", ""]

    out += ["## 三、预注册判据与核验", ""]
    crit = r.get("criteria") or {}
    lock_txt = "已锁定" if r.get("criteria_locked") else "未锁定"
    out += [f"判据状态：{lock_txt}" +
            (f"（锁定于 {db_time(r.get('criteria_locked_at'))}）" if r.get("criteria_locked_at") else ""), ""]
    if crit.get("success") or crit.get("failure"):
        for kind, label in (("success", "成功判据"), ("failure", "失败判据")):
            if crit.get(kind):
                out += [f"**{label}**"]
                for c in crit[kind]:
                    out.append(f"- {_fmt(c) if not isinstance(c, dict) else c}")
                out.append("")
    ccheck = (v.get("criteria") or {})
    if ccheck.get("checks"):
        out += ["**判据逐条判定**（" + _fmt(ccheck.get("summary")) + "）", ""]
        out += ["| 类型 | 判据 | 实测 | 判定 |", "|---|---|---|---|"]
        for c in ccheck["checks"]:
            desc = c.get("criterion") or (
                f"{c.get('metric', '')} {c.get('op', '')} {c.get('threshold', '')}")
            out.append(f"| {c.get('kind', '')} | {_fmt(desc)} | {_fmt(c.get('observed'))} | {_fmt(c.get('status'))} |")
        out.append("")
    if r.get("criteria_history"):
        out += ["**判据变更记录**"]
        for h in r["criteria_history"]:
            out.append(f"- {db_time(h.get('changed_at'))}：{_fmt(h.get('reason')) or '未说明原因'}")
        out.append("")

    out += ["## 四、实验结果", ""]
    if r.get("summary") is None:
        out += ["本次运行尚未生成结论。", ""]
        out += _human_eval_lines(r)
    else:
        if s.get("hypothesis_results"):
            out += ["**假设检验**"]
            for h in s["hypothesis_results"]:
                out.append(f"- {_fmt(h.get('hypothesis'))} → {_fmt(h.get('verdict'))}：{_fmt(h.get('evidence'))}")
            out.append("")
        for label, key in (("关键发现", "key_findings"), ("异常", "anomalies"),
                           ("局限性", "limitations"), ("下一步", "next_steps")):
            if s.get(key):
                out += [f"**{label}**"] + [f"- {x}" for x in s[key]] + [""]
        if s.get("comparison"):
            out += ["**对比结论**", _fmt(s["comparison"]), ""]
        stats = s.get("metrics_stats") or []
        if stats:
            out += ["**指标汇总**", "", "| 指标 | 点数 | 起始 | 结束 | 最优 |", "|---|---|---|---|---|"]
            for m in stats:
                out.append(f"| {_fmt(m.get('name'))} | {_fmt(m.get('points'))} | "
                           f"{_metric_cell(r, m.get('name'), m.get('first'))} | "
                           f"{_metric_cell(r, m.get('name'), m.get('last'))} | "
                           f"{_metric_cell(r, m.get('name'), m.get('best'))} |")
            out.append("")
        out += _human_eval_lines(r)
        if s.get("paper_paragraph"):
            out += ["## 五、论文结果段落", "", s["paper_paragraph"], ""]

    # H6：重复与不确定性放在结果之后，与「本次结论」是否有总结无关
    out += _replication_lines(r)
    # J3：消融表（有批次时才出现）
    out += _ablation_lines(r)
    # J2：错误分析（仅在 review 勾选附到报告时出现）
    try:
        from core.analysis import errors as errors_mod
        out += errors_mod.report_markdown_lines(r.get("error_analysis") or [])
    except Exception:
        pass

    # F1：数据与代码快照（复现的前提）
    out += ["**数据与代码快照**", ""]
    sha = r.get("code_sha") or ""
    out += [f"- 代码版本：{'`' + sha[:12] + '`' if sha else '未记录'}"]
    ds = r.get("datasets") or []
    if ds:
        out += ["", "| 数据集 | 版本 | 指纹 | 来源 |", "|---|---|---|---|"]
        for d in ds:
            if not isinstance(d, dict):
                continue
            out.append(f"| {_fmt(d.get('name'))} | {_fmt(d.get('version'))} | "
                       f"{_fmt(d.get('hash')) or '—'} | {_fmt(d.get('url')) or '—'} |")
    else:
        out += ["- 数据集：本次运行未绑定数据版本"]
    dc = r.get("data_check") or []
    if dc:
        out += ["", "**数据检查（重叠 / 泄漏）**"]
        for x in dc:
            if x.get("external"):
                out.append(f"- {_fmt(x.get('name'))}：外部 URL，未检查重叠 / 泄漏")
            elif not x.get("checked"):
                out.append(f"- {_fmt(x.get('name'))}：未生成文件清单，未检查")
            else:
                out.append(f"- {_fmt(x.get('name'))}：{x.get('file_count', 0)} 个文件，"
                           f"跨 split 重复 {float(x.get('cross_split_ratio') or 0) * 100:.1f}%"
                           f"（{x.get('cross_split_count', 0)} 组）"
                           + (f"；{x.get('note')}" if x.get("note") else ""))
                for p in (x.get("paths") or [])[:6]:
                    out.append(f"  - 重复文件：{p}")
    out.append("")

    # F5：组间统计对比（多重比较已校正）
    gs = r.get("group_stats") or {}
    if gs.get("ok") and gs.get("comparisons"):
        method = gs.get("method") or "none"
        out += [f"**统计对比**（基线 {_fmt(gs.get('base'))}，指标 {_fmt(gs.get('metric'))}，"
                f"多重校正 {method}）", "",
                "| 组 | n | 均值±SD | p(Mann-Whitney) | p(校正) | Cohen's d | 显著 |",
                "|---|---|---|---|---|---|---|"]
        for c in gs["comparisons"]:
            if not c.get("ok"):
                out.append(f"| {_fmt(c.get('group'))} | {c.get('n_b', 0)} | 样本不足 | — | — | — | — |")
                continue
            p_adj = c.get("p_adjusted")
            sig = c.get("significant_adjusted", c.get("significant"))
            out.append(f"| {_fmt(c.get('group'))} | {c.get('n_b')} | "
                       f"{_fmt(c.get('mean_b'))}±{_fmt(c.get('std_b'))} | "
                       f"{_fmt(c.get('p_u'))} | {_fmt(p_adj) if p_adj is not None else '—'} | "
                       f"{_fmt(c.get('cohen_d'))} | {'是' if sig else '否'} |")
        out += ["", "> p 值为近似计算；样本量小时请以效应量趋势为主。", ""]

    out += ["## 六、结果核验", ""]
    if v:
        unverified = v.get("unverified_numbers") or []
        out += [f"- 实测数据点：{len(v.get('observed_claims') or [])} 条",
                f"- 未在指标中找到对应数值：{len(unverified)} 条"]
        if unverified:
            out += ["- 待人工确认的数字：" + "、".join(x.get("token", "") for x in unverified[:20])]
        out += [f"- 说明：{_fmt(v.get('interpretive_notice'))}", "",
                "**证据来源**（指标 → 原始日志行）", ""]
        for src in (v.get("evidence_sources") or [])[:12]:
            line = f"- {_fmt(src.get('metric'))} = {_fmt(src.get('value'))} @step {_fmt(src.get('step'))}"
            if src.get("lines"):
                line += "：" + "；".join(f"L{x.get('line')} {x.get('text', '')[:80]}" for x in src["lines"][:2])
            out.append(line)
        out.append("")
    else:
        out += ["尚无核验信息（结论生成后自动附带）。", ""]

    st = r.get("stats") or {}
    if st.get("metrics"):
        out += ["**多 run 统计汇总**（mean ± std，95% CI）", ""]
        out += [f"- 完成运行数 n = {st.get('n_runs', 0)}" +
                ("（" + st["warning"] + "）" if st.get("warning") else "")]
        for name, m in list(st["metrics"].items())[:12]:
            if m.get("n"):
                out.append(f"- {name}：{m['mean']} ± {m['std']}，95% CI ±{m['ci95']}，"
                           f"范围 [{m['min']}, {m['max']}]，n={m['n']}")
        out += ["- 说明：统计量为近似计算；不同参数组的显著性比较请用批量对比面板。", ""]

    out += _comparability_lines(r)

    ai_outputs = r.get("ai_outputs") or []
    out += ["### 6.1 AI 可信分级与证据", ""]
    if ai_outputs:
        tier_labels = {"verified": "实测支持", "supported": "日志/代码支持",
                       "inferred": "AI 推断", "external": "外部知识", "unverified": "待验证"}
        for o in ai_outputs[:20]:
            ev = o.get("evidence") or {}
            hints = []
            if ev.get("metrics"): hints.append(f"指标 {len(ev['metrics'])}")
            if ev.get("sources"): hints.append(f"证据 {len(ev['sources'])}")
            if ev.get("unverified_numbers"): hints.append(f"未核数字 {len(ev['unverified_numbers'])}")
            if ev.get("commit"): hints.append("commit")
            out.append(f"- {_fmt(o.get('kind'))}：{tier_labels.get(o.get('tier'), '待验证')} — "
                       f"{_fmt(o.get('summary'))}（{'、'.join(hints) or '无直接证据'}）")
        out.append("")
    else:
        out += ["尚无 AI 输出可信记录。", ""]

    env = r.get("env") or {}
    out += ["## 七、复现实验配置", ""]
    out += [f"- 随机种子（seed）：{_fmt(env.get('seed'))}",
            f"- Python：{_fmt(env.get('python'))}",
            f"- 主机：{_fmt(env.get('host'))}",
            f"- 代码快照 commit：{_commit_label(r.get('latest'), markdown=True)}",
            f"- 采集时间：{db_time(env.get('captured_at'))}"]
    if env.get("pip_freeze"):
        out += ["", "**精确依赖（pip freeze）**", "", "```", env["pip_freeze"][:6000], "```"]
    if env.get("nvidia_smi"):
        out += ["", "**硬件 / GPU（nvidia-smi）**", "", "```", env["nvidia_smi"][:4000], "```"]
    out.append("")

    u = r.get("usage") or {}
    out += ["## 八、成本与用量", "",
            f"- LLM 调用：{u.get('calls', 0)} 次　总 token：{u.get('total_tokens', 0)}　"
            f"成本：{u.get('cost', 0)}", ""]
    c = r.get("cost") or {}
    if c.get("runs"):
        out += [f"- GPU：{c.get('gpu_hours', 0)} GPU·小时　预估成本：{c.get('total', 0)}（按主机单价 × 时长 × 卡数）", ""]
        if c.get("unpriced_runs"):
            out += [f"- 其中 {c['unpriced_runs']} 次运行的主机未设单价，未计入金额。", ""]
    # J5：算力与能耗（只算 GPU 功耗采样；缺采样显示 — / 无采样，不补造）
    try:
        from core.analysis import energy as energy_mod
        out += energy_mod.markdown_lines(r.get("energy") or {})
    except Exception:
        pass

    peers = r.get("peer_reviews") or []
    if peers:
        scope_name = {"criteria": "判据", "stats": "统计", "repro": "复现"}
        verdict_name = {"pass": "通过", "minor": "有保留", "major": "不通过"}
        out += ["## 九、同行复核签署", ""]
        for p in peers:
            out += [f"- **{p['reviewer']}** 复核了{scope_name.get(p['scope'], p['scope'])}，"
                    f"结论：**{verdict_name.get(p['verdict'], p['verdict'])}**"
                    f"（{db_time(p['done_at'])}）",
                    f"  - 意见：{p['note']}",
                    f"  - 签名：{p['signature'][:16]}…（站内防篡改指纹，非第三方公证）", ""]
        out += ["复核意见在原记录签署后不可修改；如需新意见，应再发起一轮复核。", ""]

    ref_lines, _keys = _refs_markdown(r.get("refs") or [])
    out += ref_lines
    out += ["## 十、实验过程摘要（审计轨迹）", "", process_summary(r.get("audits")), ""]
    return "\n".join(out)


def _docx_borders(table):
    """三线表：上下粗线、表头下细线、无竖线。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    tbl_pr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge, val, sz in (("top", "single", "16"), ("bottom", "single", "16"),
                          ("left", "nil", "0"), ("right", "nil", "0"),
                          ("insideH", "single", "4"), ("insideV", "nil", "0")):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), val)
        el.set(qn("w:sz"), sz)
        el.set(qn("w:color"), "000000")
        borders.append(el)
    tbl_pr.append(borders)


def docx_bytes(r):
    """生成论文式 Word 文档（.docx）字节流。python-docx 未安装时抛出 ImportError。"""
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "DengXian"
    style.font.size = Pt(10.5)
    s = r.get("summary") or {}
    p = r.get("plan") or {}
    v = r.get("verification") or {}

    doc.add_heading(r["title"], 0)
    doc.add_paragraph(f"{_fmt(s.get('verdict'))} — {_fmt(s.get('one_liner'))}")
    doc.add_paragraph(f"实验编号 No.{r['id']}　状态 {_fmt(r.get('status'))}　"
                      f"报告生成 {db_time(db.now())}")

    doc.add_heading("一、创新点", level=1)
    doc.add_paragraph(r.get("innovation", "").strip() or "—")

    doc.add_heading("二、实验方案", level=1)
    doc.add_paragraph(f"核心命题：{_fmt(p.get('core_claim') or p.get('title'))}")
    for h in p.get("hypothesis") or []:
        doc.add_paragraph(str(h), style="List Bullet")
    if p.get("success_criteria") or p.get("failure_criteria"):
        doc.add_paragraph(f"原定判据 — 成功：{_fmt(p.get('success_criteria'))}；"
                          f"失败：{_fmt(p.get('failure_criteria'))}")

    doc.add_heading("三、预注册判据与核验", level=1)
    doc.add_paragraph("判据状态：" + ("已锁定" if r.get("criteria_locked") else "未锁定"))
    checks = (v.get("criteria") or {}).get("checks") or []
    if checks:
        t = doc.add_table(rows=1, cols=4)
        _docx_borders(t)
        for i, h in enumerate(("类型", "判据", "实测", "判定")):
            t.rows[0].cells[i].text = h
        for c in checks:
            cells = t.add_row().cells
            desc = c.get("criterion") or f"{c.get('metric', '')} {c.get('op', '')} {c.get('threshold', '')}"
            for i, val in enumerate((c.get("kind", ""), str(desc), c.get("observed"), c.get("status"))):
                cells[i].text = _fmt(val)

    doc.add_heading("四、实验结果", level=1)
    if not r.get("summary"):
        doc.add_paragraph("本次运行尚未生成结论。")
    else:
        for h in s.get("hypothesis_results") or []:
            doc.add_paragraph(f"{_fmt(h.get('hypothesis'))} → {_fmt(h.get('verdict'))}：{_fmt(h.get('evidence'))}",
                              style="List Bullet")
        for label, key in (("关键发现", "key_findings"), ("异常", "anomalies"),
                           ("局限性", "limitations"), ("下一步", "next_steps")):
            if s.get(key):
                doc.add_paragraph(label + "：")
                for x in s[key]:
                    doc.add_paragraph(str(x), style="List Bullet")
        stats = s.get("metrics_stats") or []
        if stats:
            doc.add_paragraph("指标汇总：")
            t = doc.add_table(rows=1, cols=5)
            _docx_borders(t)
            for i, h in enumerate(("指标", "点数", "起始", "结束", "最优")):
                t.rows[0].cells[i].text = h
            for m in stats:
                cells = t.add_row().cells
                for i, key in enumerate(("name", "points", "first", "last", "best")):
                    cells[i].text = _fmt(m.get(key)) if key in ("name", "points") \
                        else _metric_cell(r, m.get("name"), m.get(key))
        if s.get("paper_paragraph"):
            doc.add_heading("五、论文结果段落", level=1)
            doc.add_paragraph(s["paper_paragraph"])

    _docx_human_eval(doc, r)

    # A2：可比性声明（Word 版与 Markdown 同源）
    for line in _comparability_lines(r):
        doc.add_paragraph(line.replace("**", ""))

    # F1：数据与代码快照
    doc.add_paragraph("数据与代码快照：")
    sha = r.get("code_sha") or ""
    doc.add_paragraph(f"代码版本：{sha[:12] if sha else '未记录'}", style="List Bullet")
    ds = r.get("datasets") or []
    if ds:
        t = doc.add_table(rows=1, cols=4)
        _docx_borders(t)
        for i, h in enumerate(("数据集", "版本", "指纹", "来源")):
            t.rows[0].cells[i].text = h
        for d in ds:
            if not isinstance(d, dict):
                continue
            cells = t.add_row().cells
            for i, key in enumerate(("name", "version", "hash", "url")):
                cells[i].text = _fmt(d.get(key)) or "—"
    else:
        doc.add_paragraph("数据集：本次运行未绑定数据版本", style="List Bullet")
    dc = r.get("data_check") or []
    if dc:
        doc.add_paragraph("数据检查（重叠 / 泄漏）：")
        for x in dc:
            if x.get("external") or not x.get("checked"):
                doc.add_paragraph(f"{x.get('name')}：未检查（"
                                  + ("外部 URL" if x.get("external") else "未生成文件清单") + "）",
                                  style="List Bullet")
                continue
            doc.add_paragraph(
                f"{x.get('name')}：{x.get('file_count', 0)} 个文件，跨 split 重复 "
                f"{float(x.get('cross_split_ratio') or 0) * 100:.1f}%（{x.get('cross_split_count', 0)} 组）"
                + (f"；{x.get('note')}" if x.get("note") else ""), style="List Bullet")

    # F5：组间统计对比
    gs = r.get("group_stats") or {}
    if gs.get("ok") and gs.get("comparisons"):
        doc.add_paragraph(f"统计对比（基线 {_fmt(gs.get('base'))}，指标 {_fmt(gs.get('metric'))}，"
                          f"多重校正 {gs.get('method') or 'none'}）：")
        t = doc.add_table(rows=1, cols=7)
        _docx_borders(t)
        for i, h in enumerate(("组", "n", "均值±SD", "p(U)", "p(校正)", "Cohen's d", "显著")):
            t.rows[0].cells[i].text = h
        for c in gs["comparisons"]:
            cells = t.add_row().cells
            if not c.get("ok"):
                cells[0].text = _fmt(c.get("group"))
                cells[1].text = str(c.get("n_b", 0))
                cells[2].text = "样本不足"
                continue
            p_adj = c.get("p_adjusted")
            sig = c.get("significant_adjusted", c.get("significant"))
            cells[0].text = _fmt(c.get("group"))
            cells[1].text = str(c.get("n_b"))
            cells[2].text = f"{_fmt(c.get('mean_b'))}±{_fmt(c.get('std_b'))}"
            cells[3].text = _fmt(c.get("p_u"))
            cells[4].text = _fmt(p_adj) if p_adj is not None else "—"
            cells[5].text = _fmt(c.get("cohen_d"))
            cells[6].text = "是" if sig else "否"

    reps = r.get("replication") or []
    if reps:
        doc.add_heading("重复与不确定性", level=1)
        for item in reps:
            doc.add_paragraph("重复组 #%s：n=%s（跑完 %s），seed 策略 %s" % (
                item.get("batch_id"), item.get("n"), item.get("finished_n"),
                item.get("seed_policy")))
            for name, st in (item.get("metrics") or {}).items():
                ci = st.get("ci95")
                ci_txt = ("，95%% CI [%s, %s]" % (ci[0], ci[1])) if ci else "，样本不足不给区间"
                doc.add_paragraph("%s：均值 %s ± %s%s" % (
                    name, _fmt(st.get("mean")), _fmt(st.get("std")), ci_txt),
                    style="List Bullet")
        doc.add_paragraph(reps[0].get("note") or "")
    # J3：消融表（有批次时才出现）
    ablations = r.get("ablation") or []
    if ablations:
        doc.add_heading("消融表", level=1)
        for t in ablations:
            doc.add_paragraph("消融批次 #%s · 主指标 %s" % (
                t.get("batch_id"), t.get("metric") or "—"))
            tb = doc.add_table(rows=1, cols=6)
            _docx_borders(tb)
            for i, h in enumerate(("变体", "主指标", "Δ", "95% CI", "成本/耗时 Δ", "状态")):
                tb.rows[0].cells[i].text = h
            for row in (t.get("rows") or []):
                n = int(row.get("n") or 0)
                if n:
                    val = ("%s ± %s (n=%d)" % (_fmt(row.get("mean")), _fmt(row.get("std")), n)
                           if n > 1 else "%s (n=1)" % _fmt(row.get("mean")))
                else:
                    val = "—"
                if row.get("role") == "base":
                    delta = "0（基线）"
                elif not t.get("has_base"):
                    delta = "无基线"
                elif row.get("delta") is None:
                    delta = "—"
                else:
                    delta = "%+.6g" % float(row.get("delta"))
                    if row.get("within_noise") is not None:
                        delta += "（种子噪声内）" if row.get("within_noise") else "（超出种子噪声）"
                ci = row.get("ci95")
                ci_txt = ("[%s, %s]" % (_fmt(ci[0]), _fmt(ci[1]))
                          if isinstance(ci, (list, tuple)) else "样本不足")
                parts = []
                if row.get("cost_delta") is not None:
                    parts.append("成本 %+.2f" % float(row["cost_delta"]))
                if row.get("duration_delta") is not None:
                    parts.append("耗时 %+.1fs" % float(row["duration_delta"]))
                cells = tb.add_row().cells
                cells[0].text = str(row.get("variant") or "")
                cells[1].text = val
                cells[2].text = delta
                cells[3].text = ci_txt
                cells[4].text = "；".join(parts) or "—"
                cells[5].text = row.get("status_label") or row.get("status") or ""
            doc.add_paragraph(t.get("note") or "")

    # J2：错误分析（仅在 review 勾选附到报告时出现）
    errs = r.get("error_analysis") or []
    if errs:
        doc.add_heading("错误分析", level=1)
        for it in errs:
            doc.add_paragraph("review #%s · 来源 run %s · %s" % (
                it.get("id"), ("#%s" % it["run_id"]) if it.get("run_id") else "—",
                it.get("sampling_rule") or ""))
            dist = (it.get("stats") or {}).get("tag_counts") or []
            if dist:
                te = doc.add_table(rows=1, cols=2)
                _docx_borders(te)
                te.rows[0].cells[0].text = "错误类型"
                te.rows[0].cells[1].text = "条数"
                for d in dist:
                    cells = te.add_row().cells
                    cells[0].text = str(d["tag"])
                    cells[1].text = str(d["n"])
            for ex in (it.get("examples") or []):
                if ex.get("examples"):
                    doc.add_paragraph("%s（%s 条）示例：%s" % (
                        ex["tag"], ex["count"],
                        "；".join("sample=%s label=%s prediction=%s" % (
                            c.get("sample_id") or "—", c.get("label") or "—",
                            c.get("prediction") or "—") for c in ex["examples"][:3])),
                        style="List Bullet")

    doc.add_heading("六、结果核验", level=1)
    unverified = v.get("unverified_numbers") or []
    doc.add_paragraph(f"实测数据点 {len(v.get('observed_claims') or [])} 条；"
                      f"未在指标中找到对应数值 {len(unverified)} 条。")
    doc.add_paragraph(_fmt(v.get("interpretive_notice")))
    for src in (v.get("evidence_sources") or [])[:12]:
        doc.add_paragraph(f"{_fmt(src.get('metric'))} = {_fmt(src.get('value'))} @step {_fmt(src.get('step'))}",
                          style="List Bullet")

    env = r.get("env") or {}
    doc.add_heading("七、复现实验配置", level=1)
    for line in (f"随机种子 seed：{_fmt(env.get('seed'))}",
                 f"Python：{_fmt(env.get('python'))}",
                 f"主机：{_fmt(env.get('host'))}",
                 f"代码快照 commit：{_commit_label(r.get('latest'))}"):
        doc.add_paragraph(line, style="List Bullet")
    if env.get("pip_freeze"):
        doc.add_paragraph("精确依赖（pip freeze）：")
        doc.add_paragraph(env["pip_freeze"][:6000])
    if env.get("nvidia_smi"):
        doc.add_paragraph("硬件 / GPU（nvidia-smi）：")
        doc.add_paragraph(env["nvidia_smi"][:4000])

    u = r.get("usage") or {}
    doc.add_heading("八、成本与用量", level=1)
    doc.add_paragraph(f"LLM 调用 {u.get('calls', 0)} 次，总 token {u.get('total_tokens', 0)}，"
                      f"成本 {u.get('cost', 0)}。")
    c = r.get("cost") or {}
    if c.get("runs"):
        doc.add_paragraph(f"GPU {c.get('gpu_hours', 0)} GPU·小时，预估成本 {c.get('total', 0)}"
                          f"（按主机单价 × 时长 × 卡数）。")
        if c.get("unpriced_runs"):
            doc.add_paragraph(f"其中 {c['unpriced_runs']} 次运行的主机未设单价，未计入金额。")
    en = r.get("energy") or {}
    if en.get("runs"):
        doc.add_heading("算力与能耗", level=2)
        basis = en.get("primary_basis") or "—"
        ktxt = ("%s kWh（%s，按采样积分）" % (en.get("kwh"), basis)
                if (en.get("kwh") or 0) > 0 else "—（无功耗采样）")
        doc.add_paragraph("GPU %s GPU·小时，能耗 %s，成本 %s。" % (
            en.get("gpu_hours", 0), ktxt, en.get("cost", 0)))
        if en.get("carbon_kg") is not None:
            doc.add_paragraph("碳排约 %s kgCO₂e（按 %s kgCO₂e/kWh；因子来源由用户负责）。" % (
                en["carbon_kg"], en.get("factor")))
        else:
            doc.add_paragraph("未配置电力排放因子，只显示 kWh（不替用户猜因子）。")
        doc.add_paragraph("%s；外部导入 run 标「无采样」，缺功耗字段显示「—」。" %
                          (en.get("boundary") or "仅 GPU 功耗采样"))
        te = doc.add_table(rows=1, cols=6)
        _docx_borders(te)
        for i, h in enumerate(("run", "状态", "GPU·小时", "能耗", "口径", "成本")):
            te.rows[0].cells[i].text = h
        for er in en.get("runs") or []:
            cells = te.add_row().cells
            cells[0].text = "#%s" % er.get("run_id")
            cells[1].text = str(er.get("status") or "—")
            cells[2].text = str(er.get("gpu_hours", 0))
            if er.get("available"):
                cells[3].text = "%s kWh" % er.get("kwh")
            else:
                cells[3].text = "无采样" if er.get("source") == "imported" else "—"
            cells[4].text = ("估算" if er.get("estimated") else
                             ("实测" if er.get("measured") else "—"))
            cells[5].text = ("%.2f" % float(er.get("cost") or 0)
                             if er.get("billable") else "未计价")

    peers = r.get("peer_reviews") or []
    if peers:
        scope_name = {"criteria": "判据", "stats": "统计", "repro": "复现"}
        verdict_name = {"pass": "通过", "minor": "有保留", "major": "不通过"}
        doc.add_heading("九、同行复核签署", level=1)
        for p in peers:
            doc.add_paragraph(
                f"{p['reviewer']} 复核了{scope_name.get(p['scope'], p['scope'])}，"
                f"结论：{verdict_name.get(p['verdict'], p['verdict'])}"
                f"（{db_time(p['done_at'])}）", style="List Bullet")
            doc.add_paragraph(f"意见：{p['note']}")
            doc.add_paragraph(f"签名：{p['signature'][:16]}…（站内防篡改指纹，非第三方公证）")

    refs = r.get("refs") or []
    if refs:
        doc.add_heading("参考文献", level=1)
        from core.analysis import refs as refs_mod
        for i, ref in enumerate(refs, 1):
            authors = str(ref.get("authors") or "").strip() or "佚名"
            tail = "，".join(x for x in (str(ref.get("venue") or "").strip(),
                                         str(ref.get("year") or ""),
                                         str(ref.get("doi") or "")) if x)
            doc.add_paragraph(f"{i}. {authors}. {ref.get('title') or ''}. {tail}",
                              style="List Bullet")

    doc.add_heading("十、实验过程摘要（审计轨迹）", level=1)
    for line in process_summary(r.get("audits")).splitlines():
        doc.add_paragraph(line.lstrip("- "))

    import io
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
