"""F20：报告 LaTeX / PDF 投稿模板。

只产出 `.tex`（UTF-8），不引入 TeX 依赖；服务端装了 pandoc + 任一引擎时
`pdf_bytes()` 顺手出 PDF，否则返回 None，由调用方降级为「下载 .tex 本地编译」。

风格：neurips / acl / cvpr 三套 documentclass；指标与判据表用 booktabs 三线表，
数据版本与代码快照进表格，审计轨迹进附录 verbatim。

中文按引擎分流：Overleaf 默认的 pdfLaTeX 走 CJKutf8 + 宋体（gbsn，TeX Live 自带，
不依赖字体宏包），XeLaTeX/LuaLaTeX 走 ctex。首行的 `% !TEX program = xelatex`
只对 TeXstudio/VS Code 这类编辑器有意义，Overleaf 不认 magic comment，所以
不能只靠它切引擎。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time

from core.analysis.report import db_time, process_summary

_TEX_STYLES = {
    "neurips": {
        "label": "NeurIPS",
        "header": ["% 目标模板：NeurIPS（换官方模板时保留下面的中文支持块）",
                   "\\documentclass[10pt]{article}"],
    },
    "acl": {
        "label": "ACL",
        "header": ["% 目标模板：ACL（换成官方 acl + aclpub 时保留中文支持块）",
                   "\\documentclass[11pt]{article}"],
    },
    "cvpr": {
        "label": "CVPR",
        "header": ["% 目标模板：CVPR（换成官方 cvpr 时保留中文支持块）",
                   "\\documentclass[10pt,twocolumn]{article}"],
    },
}

_TEX_ESC = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
    "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    # 中文正文里常混进的比较符号：Latin Modern 没有对应字形，不转成数学模式
    # 会在 XeLaTeX 里丢字（编译能过，PDF 上却是空白）。
    "≥": r"$\geq$", "≤": r"$\leq$", "≈": r"$\approx$", "≠": r"$\neq$",
    "±": r"$\pm$", "×": r"$\times$", "−": r"$-$", "→": r"$\rightarrow$",
    "←": r"$\leftarrow$", "∞": r"$\infty$",
    # 其余常见非 ASCII 字符：pdfLaTeX + CJKutf8 只给 CJK 区字符配了字体，
    # 这些符号不转义会报 “Unicode character ... not set up”。
    "—": "---", "–": "--", "…": r"\dots{}", "°": r"$^{\circ}$", "·": r"$\cdot$",
    "α": r"$\alpha$", "β": r"$\beta$", "γ": r"$\gamma$", "δ": r"$\delta$",
    "ε": r"$\epsilon$", "θ": r"$\theta$", "λ": r"$\lambda$", "μ": r"$\mu$",
    "σ": r"$\sigma$", "τ": r"$\tau$", "φ": r"$\phi$", "ω": r"$\omega$",
    "Δ": r"$\Delta$", "Σ": r"$\Sigma$", "Ω": r"$\Omega$",
}


def tex_escape(text):
    return "".join(_TEX_ESC.get(ch, ch) for ch in str(text if text is not None else ""))


def _tex_label(text):
    """标签只留安全字符：中文标题不能直接进 \\label。"""
    return "".join(c if c.isascii() and (c.isalnum() or c in "-_") else "_"
                   for c in str(text)) or "fig"


def _tex_table(headers, rows, caption=""):
    """booktabs 三线表；单元格统一转义，空值显示 --。"""
    lines = ["\\begin{table}[htbp]", "\\centering", "\\small"]
    if caption:
        lines.append("\\caption{%s}" % tex_escape(caption))
    lines.append("\\begin{tabular}{%s}" % ("l" * len(headers)))
    lines += ["\\toprule",
              " & ".join("\\textbf{%s}" % tex_escape(h) for h in headers) + r" \\",
              "\\midrule"]
    for row in rows:
        cells = [tex_escape(v) if v not in (None, "") else "--" for v in row]
        lines.append(" & ".join(cells) + r" \\")
    lines += ["\\bottomrule", "\\end{tabular}", "\\end{table}", ""]
    return "\n".join(lines) + "\n"


def _tex_items(values):
    if not values:
        return ""
    return "\n".join("  \\item %s" % tex_escape(v) for v in values) + "\n"


def styles():
    return [{"id": k, "label": v["label"]} for k, v in _TEX_STYLES.items()]


def _tex_cite(items):
    """G3：正文里用 \\cite 标出来源文献（只标 relation=source 的）。"""
    keys = []
    try:
        from core.analysis import refs as refs_mod
        keys = [refs_mod.bibtex_key(x) for x in (items or [])
                if str(x.get("relation") or "source") == "source"]
    except Exception:
        keys = []
    return ("\\noindent\\textbf{来源文献：}\\cite{%s}" % ",".join(keys)) if keys else ""


def _tex_bibliography(items):
    try:
        from core.analysis import refs as refs_mod
        return refs_mod.tex_section(items or [])
    except Exception:
        return [], []


def latex(r, style="neurips", figures=None, main_table=False):
    """把 report.build() 的结果渲染成完整 .tex 源码。

    figures: [{"path": "figures/fig_acc.pdf", "title": "acc"}, …]，给了就插一节
    「图表」并用 \\includegraphics 引用；论文素材包靠这个让图在 Overleaf 里直接可见。

    中文必须按引擎分流：Overleaf 默认 pdfLaTeX，ctex 的 fandol 字体在 pdfTeX
    下不可用（会报 ``CTeX fontset `fandol' is unavailable``），所以 pdfTeX 分支
    改用 CJKutf8 + gbsn（TeX Live 自带 arphic 字体）；XeLaTeX 才用 ctex。
    """
    st = _TEX_STYLES.get((style or "neurips").lower(), _TEX_STYLES["neurips"])
    s = r.get("summary") or {}
    p = r.get("plan") or {}
    v = r.get("verification") or {}
    crit = r.get("criteria") or {}

    out = ["% !TEX program = xelatex"] + list(st["header"]) + [
        "\\usepackage{iftex}",
        # pdfLaTeX（Overleaf 默认）：CJKutf8 + gbsn，字体随 TeX Live 的 arphic 包，
        # 不需要系统字体；XeLaTeX/LuaLaTeX 才用 ctex（fandol 只支持这两种引擎）。
        "\\ifPDFTeX",
        "  \\usepackage{CJKutf8}",
        "\\else",
        "  \\usepackage[UTF8]{ctex}",
        "\\fi",
        "\\usepackage[margin=1in]{geometry}",
        "\\usepackage{booktabs}",
        "\\usepackage{graphicx}",
        "\\usepackage{amsmath}",
        "\\usepackage{xcolor}",
        "\\usepackage{hyperref}",
        "\\hypersetup{colorlinks=true,linkcolor=black,urlcolor=blue}",
        "\\title{%s}" % tex_escape(r.get("title") or "实验报告"),
        "\\author{实验编号 No.%s \\\\ 生成于 %s}" % (
            r.get("id"), tex_escape(db_time(time.time()))),
        "\\date{}",
        "\\begin{document}",
        "\\ifPDFTeX\\begin{CJK*}{UTF8}{gbsn}\\fi",
        "\\maketitle",
        "",
        "\\begin{abstract}",
        tex_escape(s.get("one_liner") or p.get("core_claim") or "（尚未生成结论）"),
        "\\\\[2pt]\\noindent\\textbf{判定：}%s" % tex_escape(s.get("verdict") or r.get("status") or ""),
        "\\end{abstract}",
        "",
        "\\section{创新点}",
        tex_escape((r.get("innovation") or "—").strip()),
        _tex_cite(r.get("refs") or []),
        "",
        "\\section{实验方案}",
        "\\textbf{核心命题：}%s\\\\" % tex_escape(p.get("core_claim") or p.get("title") or "—"),
    ]
    if p.get("hypothesis"):
        out += ["\\par\\textbf{可检验假设}", "\\begin{itemize}",
                _tex_items(p["hypothesis"]), "\\end{itemize}"]
    if p.get("metrics"):
        rows = []
        for m in p["metrics"]:
            if isinstance(m, dict):
                rows.append([m.get("name"), "越高越好" if m.get("higher_better") else "越低越好",
                             m.get("desc", "")])
            else:
                rows.append([m, "—", ""])
        out.append(_tex_table(["指标", "方向", "说明"], rows, "实验指标"))
    if p.get("datasets"):
        out.append("\\par\\textbf{数据集：}%s\\\\" % tex_escape("、".join(
            d.get("name", "") if isinstance(d, dict) else str(d) for d in p["datasets"])))
    out.append("")

    out += ["\\section{预注册判据与核验}",
            "判据状态：%s。" % ("已锁定" if r.get("criteria_locked") else "未锁定")]
    checks = (v.get("criteria") or {}).get("checks") or []
    if checks:
        rows = []
        for c in checks:
            desc = c.get("criterion") or "%s %s %s" % (
                c.get("metric", ""), c.get("op", ""), c.get("threshold", ""))
            rows.append([c.get("kind", ""), desc, c.get("observed"), c.get("status", "")])
        out.append(_tex_table(["类型", "判据", "实测", "判定"], rows, "判据逐条判定"))
    elif crit.get("success") or crit.get("failure"):
        out.append("\\begin{itemize}")
        for kind, label in (("success", "成功判据"), ("failure", "失败判据")):
            for c in crit.get(kind) or []:
                out.append("  \\item[%s] %s" % (tex_escape(label), tex_escape(c)))
        out += ["\\end{itemize}", ""]
    out.append("")

    out += ["\\section{实验结果}"]
    if r.get("summary") is None:
        out += ["本次运行尚未生成结论。", ""]
    else:
        for label, key in (("关键发现", "key_findings"), ("局限性", "limitations"),
                           ("异常", "anomalies"), ("下一步", "next_steps")):
            if s.get(key):
                out += ["\\par\\textbf{%s}" % label, "\\begin{itemize}",
                        _tex_items(s[key]), "\\end{itemize}"]
        stats = s.get("metrics_stats") or []
        if stats:
            rows = [[m.get("name"), m.get("points"), m.get("first"), m.get("last"),
                     m.get("best")] for m in stats]
            out.append(_tex_table(["指标", "点数", "起始", "结束", "最优"], rows, "指标汇总"))
        gs = r.get("group_stats") or {}
        if gs.get("ok") and gs.get("comparisons"):
            rows = []
            for c in gs["comparisons"]:
                if not c.get("ok"):
                    rows.append([c.get("group"), c.get("n_b", 0), "样本不足", "—", "—"])
                    continue
                rows.append([c.get("group"), c.get("n_b"),
                             "%s $\\pm$ %s" % (c.get("mean_b"), c.get("std_b")),
                             c.get("p_adjusted", c.get("p_u")),
                             "是" if c.get("significant_adjusted", c.get("significant")) else "否"])
            out.append(_tex_table(["组", "n", "均值", "p(校正)", "显著"], rows,
                                  "组间统计对比（%s）" % (gs.get("method") or "none")))
        if s.get("paper_paragraph"):
            out += ["\\section{论文结果段落}", tex_escape(s["paper_paragraph"]), ""]

    # 图源：素材包里 fig_*.pdf 是矢量原图，正文用 \includegraphics 引用；
    # 不引用的话 Overleaf 只能看到一堆打不开的二进制文件。
    figs = [f for f in (figures or []) if f.get("path")]
    if figs:
        out += ["\\section{图表}", ""]
        for f in figs:
            title = f.get("title") or f.get("path")
            out += ["\\begin{figure}[htbp]",
                    "  \\centering",
                    "  \\includegraphics[width=0.92\\linewidth]{%s}" % f["path"],
                    "  \\caption{%s}" % tex_escape(title),
                    "  \\label{fig:%s}" % _tex_label(title),
                    "\\end{figure}", ""]

    # 论文素材包的 main.tex 顺带把主表也 \input 进来，表与图都在同一份可编译稿里。
    if main_table:
        out += ["\\section{主结果表}", "\\input{tables/tab_main.tex}", ""]

    reps = r.get("replication") or []
    if reps:
        out += ["\\section{重复与不确定性}"]
        for item in reps:
            out.append("重复组 #%s：n=%s（跑完 %s），seed 策略 %s。\\" % (
                item.get("batch_id"), item.get("n"), item.get("finished_n"),
                tex_escape(str(item.get("seed_policy") or ""))))
            for name, st in (item.get("metrics") or {}).items():
                ci = st.get("ci95")
                ci_txt = ("，95\\%% CI [%s, %s]" % (ci[0], ci[1])) if ci else "，样本不足不给区间"
                out.append("%s：均值 %s $\\pm$ %s%s\\" % (
                    tex_escape(str(name)), st.get("mean"), st.get("std"), ci_txt))
            out.append("{\\small %s}\\" % tex_escape(item.get("note") or ""))
        out.append("")

    # J3：消融表
    abl = r.get("ablation") or []
    if abl:
        out += ["\\section{消融表}"]
        for t in abl:
            rows = []
            for row in (t.get("rows") or []):
                n = int(row.get("n") or 0)
                val = ("%s $\\pm$ %s (n=%d)" % (row.get("mean"), row.get("std"), n)
                       if n > 1 else ("%s (n=1)" % row.get("mean") if n else "--"))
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
                ci_txt = ("[%s, %s]" % (ci[0], ci[1])
                          if isinstance(ci, (list, tuple)) else "n<3")
                out.append("")
                out.append(_tex_table(
                    ["Variant", "Primary metric", "Delta", "95% CI", "Status"],
                    [[row.get("variant"), val, delta, ci_txt,
                      row.get("status_label") or row.get("status")]],
                    "Ablation batch #%s (metric %s)" % (
                        t.get("batch_id"), t.get("metric") or "--")))
            out.append("{\\small %s}\\" % tex_escape(t.get("note") or ""))
        out.append("")

    # J2：错误分析（勾选附到报告时）
    for it in (r.get("error_analysis") or []):
        out += ["\\section{错误分析}",
                "review #%s，来源 run %s。%s。" % (
                    it.get("id"), ("#%s" % it["run_id"]) if it.get("run_id") else "--",
                    tex_escape(it.get("sampling_rule") or ""))]
        dist = (it.get("stats") or {}).get("tag_counts") or []
        if dist:
            out.append(_tex_table(
                ["错误类型", "条数"], [[d["tag"], d["n"]] for d in dist],
                "错误类型分布（review #%s）" % it.get("id")))
        out.append("")

    # J5：算力与能耗
    en = r.get("energy") or {}
    if en.get("runs"):
        out += ["\\section{算力与能耗}"]
        kwh = en.get("kwh") or 0
        ktxt = ("%s kWh（%s）" % (kwh, en.get("primary_basis") or "--")
                if kwh > 0 else "--（无功耗采样）")
        out.append("GPU %s GPU·小时，能耗 %s，成本 %s。" % (
            en.get("gpu_hours", 0), tex_escape(ktxt), en.get("cost", 0)))
        if en.get("carbon_kg") is not None:
            out.append("碳排约 %s kgCO2e（按 %s kgCO2e/kWh；因子来源由用户负责）。" % (
                en.get("carbon_kg"), en.get("factor")))
        else:
            out.append("未配置电力排放因子，只显示 kWh。")
        out.append("{\\small %s。外部导入 run 标「无采样」，缺功耗字段显示「—」。}\\" %
                   tex_escape(en.get("boundary") or "仅 GPU 功耗采样"))
        out.append("")

    out += ["\\section{数据与代码版本}",
            "代码快照 commit：%s\\\\" % tex_escape(r.get("code_sha") or "未记录")]
    ds = [d for d in (r.get("datasets") or []) if isinstance(d, dict)]
    if ds:
        out.append(_tex_table(["数据集", "版本", "指纹", "来源"],
                              [[d.get("name"), d.get("version"), d.get("hash"), d.get("url")]
                               for d in ds], "数据版本快照"))
    else:
        out += ["本次运行未绑定数据版本。", ""]

    env = r.get("env") or {}
    out += ["\\section{复现配置}", "\\begin{itemize}",
            "  \\item 随机种子：%s" % tex_escape(env.get("seed") or "未记录"),
            "  \\item Python：%s" % tex_escape(env.get("python") or "未记录"),
            "  \\item 主机：%s" % tex_escape(env.get("host") or "未记录"),
            "  \\item 采集时间：%s" % tex_escape(db_time(env.get("captured_at"))),
            "\\end{itemize}", ""]
    c = r.get("cost") or {}
    if c.get("runs"):
        out.append("GPU 用量：%s GPU·小时，预估成本 %s 元。" % (
            tex_escape(c.get("gpu_hours", 0)), tex_escape(c.get("total", 0))))

    keys, bib = _tex_bibliography(r.get("refs") or [])
    if keys:
        out += ["\\section{参考文献}", "\\nocite{%s}" % ",".join(keys)] + bib
    audit = process_summary(r.get("audits"))[:12000]
    out += ["\\appendix", "\\section{实验过程审计}", "{\\small\\sloppy",
            "\\begin{quote}"]
    out += [tex_escape(line) + "\\\\" for line in audit.splitlines()]
    out += ["\\end{quote}}", "",
            "\\ifPDFTeX\\end{CJK*}\\fi",
            "\\end{document}", ""]
    return "\n".join(out)


def latex_bytes(r, style="neurips"):
    return latex(r, style).encode("utf-8")


def pdf_bytes(r, style="neurips"):
    """装了 pandoc + 引擎才出 PDF，否则 None（不引重依赖，交给用户本地编译）。"""
    pandoc = shutil.which("pandoc")
    if not pandoc:
        return None
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "main.tex")
        out = os.path.join(td, "main.pdf")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write(latex(r, style))
        for engine in ("xelatex", "pdflatex", "tectonic"):
            if not shutil.which(engine):
                continue
            try:
                proc = subprocess.run([pandoc, src, "-o", out, "--pdf-engine", engine],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      timeout=180)
            except Exception:
                continue
            if proc.returncode == 0 and os.path.exists(out):
                with open(out, "rb") as fh:
                    return fh.read()
    return None
