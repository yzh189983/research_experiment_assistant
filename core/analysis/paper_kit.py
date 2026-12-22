"""A3：论文素材包。

把一个实验导出成「能直接粘进论文」的一包东西：
分节 .tex、主表、图源、主张与证据锚点、复现脚本、投稿前自查清单。

这里不追求排版漂亮，追求两件事：
1. 每个数字都能指回某个 run / 某个 metric_id；
2. 读者拿这包东西能自己重跑，而不是只看到结论。
"""
import hashlib
import io
import json
import zipfile

from core.analysis import figure, report, report_tex, series

_FIXED_TIME = (2026, 1, 1, 0, 0, 0)


def _tex_main_table(r):
    stats = r.get("stats") or {}
    rows = []
    for name, m in sorted((stats.get("metrics") or {}).items()):
        if not isinstance(m, dict) or not m.get("n"):
            continue
        ci = m.get("ci") or {}
        rows.append([report_tex.tex_escape(name), str(m.get("n")),
                     "%.4f" % float(m.get("mean") or 0),
                     "%.4f" % float(m.get("std") or 0),
                     "[%.4f, %.4f]" % (float(ci.get("lo") or 0),
                                       float(ci.get("hi") or 0))])
    if not rows:
        return "% 还没有完成的 run，暂无可统计指标\n"
    return report_tex._tex_table(["Metric", "n", "Mean", "Std", "95\\% CI"], rows,
                                 "主结果（仅统计可比 run）")


def _tex_ablation_tables(r):
    """J3：论文素材包里的消融表（固定列：变体 / 主指标 / Δ / 95% CI / 成本耗时 Δ / 状态）。"""
    tables = r.get("ablation") or []
    if not tables:
        return None
    blocks = []
    for t in tables:
        rows = []
        for row in (t.get("rows") or []):
            n = int(row.get("n") or 0)
            val = ("%.4f $\\pm$ %.4f (n=%d)" % (float(row.get("mean") or 0),
                                                float(row.get("std") or 0), n)
                   if n > 1 else ("%.4f (n=1)" % float(row.get("mean") or 0)
                                  if n else "--"))
            if row.get("role") == "base":
                delta = "0 (baseline)"
            elif not t.get("has_base"):
                delta = "no baseline"
            elif row.get("delta") is None:
                delta = "--"
            else:
                delta = "%+.6g" % float(row.get("delta"))
                if row.get("within_noise") is not None:
                    delta += (" (within seed noise)" if row.get("within_noise")
                              else " (beyond seed noise)")
            ci = row.get("ci95")
            ci_txt = ("[%.4f, %.4f]" % (float(ci[0]), float(ci[1]))
                      if isinstance(ci, (list, tuple)) else "n<3")
            parts = []
            if row.get("cost_delta") is not None:
                parts.append("cost %+.2f" % float(row["cost_delta"]))
            if row.get("duration_delta") is not None:
                parts.append("time %+.1fs" % float(row["duration_delta"]))
            rows.append([row.get("variant"), val, delta, ci_txt,
                         "; ".join(parts) or "--",
                         row.get("status_label") or row.get("status") or ""])
        blocks.append(report_tex._tex_table(
            ["Variant", "Primary metric (n / mean $\\pm$ std)", "Delta vs full model",
             "95\\% CI", "Cost / time Delta", "Status"],
            rows, "Ablation batch #%s (metric %s)" % (
                t.get("batch_id"), t.get("metric") or "--")))
        blocks.append("% " + (t.get("note") or "").replace("\n", " ") + "\n")
    return "\n".join(blocks)


def _sections(r):
    s = r.get("summary") or {}
    p = r.get("plan") or {}
    crit = r.get("criteria") or {}
    esc = report_tex.tex_escape
    claim = s.get("one_liner") or p.get("core_claim") or "（尚未生成结论）"
    method = p.get("method") or p.get("approach") or s.get("method") or ""
    verdict = s.get("verdict") or r.get("status") or ""
    metrics = sorted((r.get("stats") or {}).get("metrics", {}))
    return {
        "sections/abstract.tex": "\n".join([
            "\\begin{abstract}",
            esc(claim),
            "",
            "\\textbf{判定：}%s" % esc(verdict),
            "\\end{abstract}",
            "",
        ]),
        "sections/01_intro.tex": "\n".join([
            "\\section{问题与创新点}",
            esc(r.get("innovation") or p.get("hypothesis") or ""),
            "",
        ]),
        "sections/02_methods.tex": "\n".join([
            "\\section{方法}",
            esc(method),
            "",
            "判据：%s" % esc(json.dumps(crit, ensure_ascii=False)[:800]),
            "",
        ]),
        "sections/03_results.tex": "\n".join([
            "\\section{结果}",
            "指标：%s。" % esc("、".join(metrics) or "无"),
            "\\input{tables/tab_main.tex}",
            "",
        ]),
        "sections/04_limitations.tex": "\n".join([
            "\\section{可复现性与局限}",
            esc(_limit_text(r)),
            "",
        ]),
    }


def _limit_text(r):
    comp = r.get("comparability") or {}
    parts = []
    if comp.get("level") == "blocker":
        parts.append("注意：本次统计的 run 之间存在不可比因素（%s），"
                     "结果只作描述，不构成组间推断。" % (comp.get("summary") or "见清单"))
    elif comp.get("level") == "warn":
        parts.append("可比性有保留：%s。" % (comp.get("summary") or "见清单"))
    else:
        parts.append("统计用 run 通过可比性检查。")
    if r.get("excluded_runs"):
        parts.append("被排除的 run：%s。" % "、".join(
            "#%s（%s）" % (e.get("run_id"), e.get("why")) for e in r["excluded_runs"]))
    return "".join(parts)


def _metric_facts(r):
    """主表的数字连同「和谁比、差多少、核过没有」一起给出来。

    论文里最容易翻车的就是「涨了 2%」说不清是和谁比；
    这里把 delta 明确成「相对本实验首个 run」或「相对 plan.baseline」。
    """
    metrics = (r.get("stats") or {}).get("metrics") or {}
    plan = r.get("plan") or {}
    baseline = plan.get("baseline")
    facts = {}
    for name, m in sorted(metrics.items()):
        if not isinstance(m, dict) or not m.get("n"):
            continue
        vals = m.get("values") or []
        delta, basis = None, None
        try:
            if isinstance(baseline, dict) and baseline.get(name) is not None:
                delta = round(float(m.get("mean")) - float(baseline[name]), 6)
                basis = "plan.baseline"
            elif baseline is not None and not isinstance(baseline, (dict, list)):
                delta = round(float(m.get("mean")) - float(baseline), 6)
                basis = "plan.baseline"
            elif len(vals) >= 2:
                delta = round(float(m.get("mean")) - float(vals[0]), 6)
                basis = "首个 run（run 顺序不代表基线，请确认后再引用）"
        except (TypeError, ValueError):
            delta, basis = None, None
        facts[name] = {"mean": m.get("mean"), "std": m.get("std"), "n": m.get("n"),
                       "ci95": (m.get("ci") or {}).get("hi"), "delta": delta,
                       "delta_basis": basis, "higher_better": m.get("higher_better")}
    return facts


def _verify_tier(r):
    """把「数字核验」结果压成一个层级，供 claims.json 与自查清单引用。"""
    s = r.get("summary") or {}
    stats = (r.get("stats") or {}).get("metrics") or {}
    if not stats:
        return "unverified", [], "没有可统计的指标，结论无法自动核验"
    try:
        from core.ai import verify as verify_mod
        stats_rows = [dict(v, name=n) for n, v in stats.items() if isinstance(v, dict)]
        unverified = verify_mod.verify_numbers(s, stats_rows)
    except Exception:
        return "unverified", [], "核验模块不可用"
    if unverified:
        return "supported", unverified, "部分数字未在 metrics 中找到对应值"
    if (r.get("verification") or {}).get("ok") is False:
        return "supported", [], "历史核验记录标记为不通过"
    return "verified", [], "总结中的数字都能回查到 metrics"


def _claims(r):
    s = r.get("summary") or {}
    tier, unverified, note = _verify_tier(r)
    audit_ids = [int(a["id"]) for a in (r.get("audits") or []) if a.get("id")][-5:]
    facts = _metric_facts(r)
    run_ids = [x.get("id") for x in (r.get("runs") or [])]
    return {
        "experiment_id": r.get("id"),
        "title": r.get("title"),
        "verdict": s.get("verdict") or r.get("status"),
        "one_liner": s.get("one_liner") or "",
        "verify_tier": tier,
        "verify_note": note,
        "unverified_numbers": unverified,
        "claims": [{
            "text": s.get("one_liner") or (r.get("plan") or {}).get("core_claim") or "",
            "verify_tier": tier,
            "verify_note": note,
            "delta": facts,
            "audit_ids": audit_ids,
            "evidence": {
                "run_ids": run_ids,
                "code_sha": r.get("code_sha"),
                "datasets": r.get("datasets"),
                "stats_metrics": sorted(facts),
            },
        }],
        "comparability": r.get("comparability") or {},
        "excluded_runs": r.get("excluded_runs") or [],
    }


def _repro(r):
    latest = r.get("latest") or {}
    env = r.get("env") or {}
    sh = "\n".join([
        "#!/bin/sh",
        "# 由 REKIT 生成的复现脚本：先确认服务器、代码快照与数据版本一致",
        "set -e",
        "cd \"$(dirname \"$0\")\"",
        "echo '== 代码快照 ==' && cat code_sha.txt",
        "echo '== 环境 ==' && cat env.json",
        "echo '== 数据版本 ==' && cat datasets.json",
        "# 在目标主机上执行（命令可在 REKIT 运行页复制）",
        latest.get("command") or "python train.py",
        "",
    ])
    return {
        "repro/run.sh": sh,
        "repro/code_sha.txt": (r.get("code_sha") or "") + "\n",
        "repro/env.json": json.dumps(env, ensure_ascii=False, indent=2),
        "repro/datasets.json": json.dumps(r.get("datasets") or [], ensure_ascii=False,
                                          indent=2),
    }


def _checklist(r):
    comp = r.get("comparability") or {}
    v = r.get("verification") or {}
    lines = ["# 投稿前自查清单", "",
             "- [%s] 数据版本已固定：%s" % (
                 "x" if r.get("datasets") else " ",
                 json.dumps(r.get("datasets") or [], ensure_ascii=False)[:200]),
             "- [%s] 判据已锁定：%s" % (
                 "x" if r.get("criteria_locked") else " ", r.get("criteria_locked_at") or "未锁定"),
             "- [%s] run 之间可比：%s" % (
                 "x" if comp.get("level") in ("ok", None) else " ",
                 comp.get("summary") or "通过"),
             "- [%s] 报告数字已核验：%s" % (
                 "x" if v.get("ok") else " ", v.get("note") or "未核验"),
             "- [ ] 主表数字与 figures/ 中的图一致（改图后请重导出）",
             "- [ ] 复现脚本在干净主机上跑通",
             ""]
    if r.get("excluded_runs"):
        lines += ["## 已排除的 run", ""]
        lines += ["- #%s：%s" % (e.get("run_id"), e.get("why"))
                  for e in r["excluded_runs"]]
        lines.append("")
    return "\n".join(lines)


def checklist_items(r):
    """U8：checklist 的结构化版本，页面直接渲染成打勾列表（不必先打包）。"""
    comp = r.get("comparability") or {}
    v = r.get("verification") or {}
    ds = r.get("datasets") or []
    ds_detail = "、".join(
        "%s %s" % (d.get("name") or "数据集", d.get("version") or "") for d in ds
    ) if ds else "未绑定数据集"
    return {
        "items": [
            {"key": "datasets", "label": "数据版本已固定", "ok": bool(ds),
             "detail": ds_detail},
            {"key": "criteria", "label": "判据已锁定", "ok": bool(r.get("criteria_locked")),
             "detail": r.get("criteria_locked_at") or "未锁定"},
            {"key": "comparability", "label": "run 之间可比",
             "ok": comp.get("level") in ("ok", None),
             "detail": comp.get("summary") or "通过"},
            {"key": "verified", "label": "报告数字已核验", "ok": bool(v.get("ok")),
             "detail": v.get("note") or "未核验"},
            {"key": "figures_sync", "label": "主表数字与 figures/ 一致", "ok": False,
             "manual": True, "detail": "改图后请重新导出"},
            {"key": "repro", "label": "复现脚本在干净主机上跑通", "ok": False,
             "manual": True, "detail": "见 repro/run.sh"},
        ],
        "excluded": r.get("excluded_runs") or [],
    }


def _safe_name(name):
    """指标名 → 文件名：斜杠、空格、冒号都不适合出现在 zip / \\includegraphics 里。

    只留 ASCII：中文指标名直接进文件名，在 XeLaTeX + Overleaf 上容易找不到文件，
    中文只保留在图的标题（caption）里。
    """
    raw = str(name)
    out = "".join(c if (c.isascii() and (c.isalnum() or c in "-_.")) else "_"
                  for c in raw)
    out = out.strip("_") or "metric"
    if out != raw:
        # 原名含中文/空格等被替换过：加短哈希，避免「准确率/召回率」都变成 metric。
        out = "%s_%s" % (out, hashlib.md5(raw.encode("utf-8")).hexdigest()[:6])
    return out


def _figures(eid, r):
    """每个指标一张 SVG + 一张 PDF（期刊多半要 PDF，网页预览要 SVG）。

    返回 (文件字典, 错误说明, 供 main.tex \\includegraphics 引用的 PDF 列表)。
    """
    out = {}
    tex_figures = []
    excluded = {int(e.get("run_id")) for e in (r.get("excluded_runs") or [])
                if e.get("run_id") is not None}
    kept = [x["id"] for x in (r.get("runs") or [])
            if x.get("status") == "finished" and x.get("id") not in excluded]
    data = series.build(eid)
    names = [m.get("name") for m in (data.get("metrics") or []) if m.get("name")]
    if not names:
        return {}, "未生成图源：该实验还没有指标数据\n", []
    error = ""
    for name in names:
        try:
            one = series.build(eid, metrics=[name], run_ids=kept or None)
            if not one.get("metrics"):
                continue
            svg, _ = figure.render(one, fmt="svg", title=name)
            out["figures/fig_%s.svg" % _safe_name(name)] = svg
            try:
                pdf, _ = figure.render(one, fmt="pdf", title=name)
                out["figures/fig_%s.pdf" % _safe_name(name)] = pdf
                tex_figures.append({"path": "figures/fig_%s.pdf" % _safe_name(name),
                                    "title": name})
            except Exception:
                pass        # 没装 PDF 后端也不该让整包失败
        except Exception as e:
            error = "部分图源生成失败：%s\n" % e
    if not out:
        return {}, error or "未生成图源（需要 matplotlib，或该实验还没有指标数据）\n", []
    return out, error, tex_figures


def _readme(r):
    tier, _, note = _verify_tier(r)
    tier_label = {"verified": "已核验（数字可回查）", "supported": "部分支持（有未核验数字）",
                  "unverified": "未核验"}.get(tier, tier)
    return "\n".join([
        "# 论文素材包 · %s" % (r.get("title") or "实验"),
        "",
        "由 REKIT 按实验 #%s 生成。目的只有两个：数字能溯源、别人能重跑。" % r.get("id"),
        "",
        "## 里面有什么",
        "",
        "| 路径 | 内容 | 怎么用 |",
        "| --- | --- | --- |",
        "| `main.tex` | 汇总稿（含图表） | Overleaf 直接编译，或把段落粘进论文骨架 |",
        "| `sections/abstract.tex` | 摘要 | 结论与判定的一句话版本 |",
        "| `sections/01_intro.tex` | 问题与创新点 | 改写引言用 |",
        "| `sections/02_methods.tex` | 方法 | 含判据 JSON 原文 |",
        "| `sections/03_results.tex` | 结果 | 引用 `tables/tab_main.tex` |",
        "| `sections/04_limitations.tex` | 可复现性与局限 | 可比性声明就在这里 |",
        "| `tables/tab_main.tex` | 主结果表 | n / 均值 / 标准差 / 95% CI |",
        "| `figures/fig_<指标>.pdf` | 指标曲线（矢量图） | 已被 `main.tex` 用 `\\includegraphics` 引用 |",
        "| `figures/fig_<指标>.svg` | 同一张图的网页版 | 二次编辑用，LaTeX 不直接引用 |",
        "| `claims.json` | 主张 + 证据锚点 | delta、核验层级、审计记录号 |",
        "| `repro/` | 复现脚本与环境 | 见下方「怎么复现」 |",
        "| `checklist.md` | 投稿前自查清单 | 勾完再投 |",
        "",
        "## 在 Overleaf 里怎么用",
        "",
        "1. Overleaf 首页 → **New Project → Upload Project**，直接选这个 zip，"
        "**不要只上传 main.tex**（图在 `figures/`、表在 `tables/`，缺了会报找不到文件）；",
        "2. 编译器用 Overleaf 默认的 **pdfLaTeX** 就行，不用改设置：`main.tex` 在 pdfLaTeX "
        "下用 `CJKutf8` + 宋体（TeX Live 自带），在 XeLaTeX 下自动改用 `ctex`；",
        "3. 点 **Recompile**。若报字体错误，确认编译器是 pdfLaTeX 或 XeLaTeX（不要用 "
        "LaTeX 老引擎），并检查整个 zip 都上传了。",
        "",
        "> 包里的 `figures/*.pdf` 不是编译好的论文，而是矢量图源；论文由 `main.tex` 编译得到。"
        "如果在 Overleaf 文件树里直接点 PDF 看不到内容，属正常：它们是给"
        " `\\includegraphics` 用的素材。",
        "",
        "## 数字口径（引用前务必确认）",
        "",
        "- 主表只统计**可比 run**；被排除的 run 与原因写在 `claims.json.excluded_runs`。",
        "- `delta` 是相对 `plan.baseline` 或首个 run 的差值，`delta_basis` 写明基准；",
        "  首个 run 不代表基线，引用前请自己确认。",
        "- 当前核验层级：**%s**（%s）。" % (tier_label, note),
        "",
        "## 不建议写入正文",
        "",
        "以下内容包里都有，但它们是过程材料，写进论文会被审稿人追问来源：",
        "",
        "- AI 总结原文与「判定」措辞：改写成本专业表述，数字以主表为准；",
        "- 过程审计记录、成本明细、日志截断片段：属于方法与附录材料；",
        "- 被排除的 run 的数字：只在「局限」里说明排除原因，别拿来比大小；",
        "- 单次 run 的曲线截图：正文请用 `figures/` 里的聚合图；",
        "- 未核验的数字（见 `claims.json.unverified_numbers`）：核验通过前不要引用。",
        "",
        "## 怎么复现",
        "",
        "1. `cd repro && sh run.sh` —— 它只打印环境、数据版本与命令，不会替你启动任务；",
        "2. 对照 `code_sha.txt` 切到同一快照，`datasets.json` 里是数据集版本与指纹；",
        "3. 命令可在 REKIT 运行页原样复制，服务器与 GPU 型号见 `env.json`。",
        "",
    ])


def build(eid):
    """返回 {文件名: bytes}，由调用方打包。

    main.tex 是 Overleaf 可直接编译的入口：首行指定 XeLaTeX，中文走 ctex，
    图用 \includegraphics 引用包内的 figures/fig_*.pdf。
    """
    r = report.build(eid)
    # J2：论文素材包只附「勾选附到论文素材包」的错误分析（报告勾选不自动进素材包）
    try:
        from core.analysis import errors as errors_mod
        r["error_analysis"] = errors_mod.report_section(eid, for_paper=True)
    except Exception:
        pass
    figs, fig_note, tex_figures = _figures(eid, r)
    ablation_tex = _tex_ablation_tables(r)
    files = {"main.tex": report_tex.latex(r, figures=tex_figures,
                                          main_table=True).encode("utf-8"),
             "tables/tab_main.tex": _tex_main_table(r).encode("utf-8"),
             "claims.json": json.dumps(_claims(r), ensure_ascii=False,
                                       indent=2).encode("utf-8"),
             "checklist.md": _checklist(r).encode("utf-8"),
             "README.md": _readme(r).encode("utf-8")}
    for name, text in _sections(r).items():
        files[name] = text.encode("utf-8")
    if ablation_tex:
        files["tables/tab_ablation.tex"] = ablation_tex.encode("utf-8")
    try:
        from core.analysis import errors as errors_mod
        err_tex = errors_mod.paper_tex_section(eid)
        if err_tex:
            files["sections/05_error_analysis.tex"] = err_tex.encode("utf-8")
    except Exception:
        pass
    files.update({n: str(c).encode("utf-8") for n, c in _repro(r).items()})
    if r.get("refs"):
        try:
            from core.analysis import refs as refs_mod
            files["refs.bib"] = refs_mod.to_bibtex(r["refs"]).encode("utf-8")
        except Exception:
            pass
    if figs:
        files.update(figs)
    elif fig_note:
        files["figures/README.txt"] = fig_note.encode("utf-8")
    return r, files


def zip_bytes(eid):
    r, files = build(eid)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, files[name])
    return buf.getvalue(), r
