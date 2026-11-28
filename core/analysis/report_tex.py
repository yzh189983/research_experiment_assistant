"""F20：报告 LaTeX / PDF 投稿模板。

只产出 `.tex`（UTF-8），不引入 TeX 依赖；服务端装了 pandoc + 任一引擎时
`pdf_bytes()` 顺手出 PDF，否则返回 None，由调用方降级为「下载 .tex 本地编译」。

风格：neurips / acl / cvpr 三套 documentclass；指标与判据表用 booktabs 三线表，
数据版本与代码快照进表格，审计轨迹进附录 verbatim。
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
        "header": ["% 目标模板：NeurIPS（把下行换成官方 \\usepackage{neurips_2024} 即可投稿）",
                   "\\documentclass[10pt]{article}"],
    },
    "acl": {
        "label": "ACL",
        "header": ["% 目标模板：ACL（换成官方 \\usepackage{acl} + aclpub 即可投稿）",
                   "\\documentclass[11pt]{article}"],
    },
    "cvpr": {
        "label": "CVPR",
        "header": ["% 目标模板：CVPR（换成官方 \\usepackage{cvpr} 即可投稿）",
                   "\\documentclass[10pt,twocolumn]{article}"],
    },
}

_TEX_ESC = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
    "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}


def tex_escape(text):
    return "".join(_TEX_ESC.get(ch, ch) for ch in str(text if text is not None else ""))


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


def latex(r, style="neurips"):
    """把 report.build() 的结果渲染成完整 .tex 源码。"""
    st = _TEX_STYLES.get((style or "neurips").lower(), _TEX_STYLES["neurips"])
    s = r.get("summary") or {}
    p = r.get("plan") or {}
    v = r.get("verification") or {}
    crit = r.get("criteria") or {}

    out = list(st["header"]) + [
        "\\usepackage[utf8]{inputenc}",
        "\\usepackage[T1]{fontenc}",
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
        "\\maketitle",
        "",
        "\\begin{abstract}",
        tex_escape(s.get("one_liner") or p.get("core_claim") or "（尚未生成结论）"),
        "\\\\[2pt]\\noindent\\textbf{判定：}%s" % tex_escape(s.get("verdict") or r.get("status") or ""),
        "\\end{abstract}",
        "",
        "\\section{创新点}",
        tex_escape((r.get("innovation") or "—").strip()),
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

    out += ["\\appendix", "\\section{实验过程审计}", "\\begin{verbatim}",
            process_summary(r.get("audits"))[:12000], "\\end{verbatim}", "",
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
