"""第十九版 G5：项目级阶段报告（多实验汇成一页纸，带证据链）。

只做已有事实的汇总与排版：数据来自 portfolio / report / ledger / 结论库 /
成本聚合，不调用 LLM 写结论，也不把进行中的实验写成结论。
"""
import html as _html
import time

from core import db


def _fmt_ts(ts):
    if not ts:
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except Exception:
        return str(ts)


def _dt_range(start, end):
    text = []
    if start:
        text.append("从 " + _fmt_ts(start))
    if end:
        text.append("到 " + _fmt_ts(end))
    return "　".join(text) or "全部时间"


def _in_range(ts, start, end):
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        return True
    if start and ts and ts < float(start):
        return False
    if end and ts and ts > float(end):
        return False
    return True


def build(project_id, experiment_ids=None, start=0, end=0, limit=50):
    """组装项目阶段报告数据；调用方已校验项目权限。"""
    pid = int(project_id)
    project = db.get_project(pid) or {}
    from core.analysis import portfolio, report
    port = portfolio.build(pid)
    wanted = {int(x) for x in (experiment_ids or []) if str(x).isdigit()}
    rows = []
    for row in port.get("experiments") or []:
        eid = int(row["id"])
        if wanted and eid not in wanted:
            continue
        exp_ts = row.get("last_run_at") or row.get("updated_at") or 0
        if (start or end) and not _in_range(exp_ts, start, end):
            continue
        if len(rows) >= max(1, min(50, int(limit or 50))):
            break
        rows.append(dict(row))
    ids = [r["id"] for r in rows]
    hyp = {}
    concl = {}
    if ids:
        ph = ",".join("?" * len(ids))
        try:
            from core.analysis import ledger
            for eid in ids:
                data = ledger.attach(eid)
                hyp[eid] = data.get("counts") or {}
        except Exception:
            pass
        for r in db.q(
                "SELECT source_experiment_id, COUNT(*) AS n FROM conclusions "
                "WHERE project_id=? AND source_experiment_id IN (%s) "
                "GROUP BY source_experiment_id" % ph, (pid, *ids)):
            concl[int(r["source_experiment_id"])] = int(r["n"] or 0)

    completed, in_progress = [], []
    for row in rows:
        eid = row["id"]
        item = dict(row)
        item["hypotheses"] = hyp.get(eid) or {}
        item["conclusions"] = concl.get(eid, item.get("conclusions") or 0)
        item["finished"] = (row.get("runs_finished") or 0) > 0 and \
            (row.get("runs_running") or 0) == 0
        item["updated_at"] = row.get("last_run_at") or row.get("updated_at")
        if item["finished"]:
            completed.append(item)
        else:
            in_progress.append(item)

    # 结论卡（只取本报告范围内实验的）
    concl_rows = []
    if ids:
        ph = ",".join("?" * len(ids))
        concl_rows = [dict(r) for r in db.q(
            "SELECT id, title, source_experiment_id, verify_status FROM conclusions "
            "WHERE project_id=? AND source_experiment_id IN (%s) ORDER BY id DESC" % ph,
            (pid, *ids))]
    # 只统计本次纳入的实验（过滤 / 时间范围后），而不是项目全量
    totals = {"experiments": len(rows), "runs": 0, "failed": 0, "cost": 0.0,
              "criteria_hit": 0, "criteria_total": 0}
    for row in rows:
        totals["runs"] += int(row.get("runs_total") or 0)
        totals["failed"] += int(row.get("runs_failed") or 0)
        totals["cost"] = round(totals["cost"] + float(row.get("cost") or 0), 4)
        totals["criteria_hit"] += int(row.get("criteria_hit") or 0)
        totals["criteria_total"] += int(row.get("criteria_total") or 0)
    totals["completed"] = len(completed)
    totals["in_progress"] = len(in_progress)
    totals["conclusions"] = len(concl_rows)
    # J5：算力与能耗（按本次纳入的实验范围汇总；只算 GPU 功耗采样）
    try:
        from core.analysis import energy as energy_mod
        energy = energy_mod.project_energy(pid, experiment_ids=ids,
                                           uid=project.get("owner_id"))
    except Exception:
        energy = None
    return {
        "project_id": pid,
        "project": {"id": pid, "name": project.get("name") or "",
                    "description": project.get("description") or ""},
        "period": {"start": float(start or 0), "end": float(end or 0),
                   "text": _dt_range(start, end)},
        "generated_at": db.now(),
        "totals": totals,
        "completed": completed,
        "in_progress": in_progress,
        "conclusions": concl_rows,
        "energy": energy,
        "experiment_filter": sorted(wanted),
    }


def _money(value):
    try:
        return "%.2f" % float(value or 0)
    except (TypeError, ValueError):
        return "—"


def _num(value):
    if value is None or value == "":
        return "—"
    try:
        return ("%.4f" % float(value)).rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(value)


def markdown(r):
    p = r.get("project") or {}
    t = r.get("totals") or {}
    out = [
        "# %s · 阶段报告" % (p.get("name") or "项目"),
        "",
        "> 生成时间 %s　范围 %s" % (_fmt_ts(r.get("generated_at")),
                                  (r.get("period") or {}).get("text") or "全部时间"),
        "",
        "## 一、项目目标",
        "",
        (p.get("description") or "").strip() or "（项目还没有填写目标说明。）",
        "",
        "## 二、总体情况",
        "",
        "- 纳入实验：%d 个（已完成 %d，进行中 %d）" % (
            t.get("experiments", 0), t.get("completed", 0), t.get("in_progress", 0)),
        "- 运行总数：%d（失败 %d）" % (t.get("runs", 0), t.get("failed", 0)),
        "- 判据：通过 %d / 共 %d 条" % (t.get("criteria_hit", 0), t.get("criteria_total", 0)),
        "- GPU 花费：%s 元" % _money(t.get("cost")),
        "- 结论卡：%d 张" % t.get("conclusions", 0),
        "",
        "## 三、关键结果（已完成实验）",
        "",
    ]
    done = r.get("completed") or []
    if done:
        out += ["| 实验 | 主指标 | 实测 | 对照 | 判据 | 假设（支持/总数） | 花费 |",
                "|---|---|---|---|---|---|---|"]
        for x in done:
            hyp = x.get("hypotheses") or {}
            out.append("| %s（#%s） | %s | %s | %s | %s/%s | %s/%s | %s |" % (
                x.get("title") or "", x["id"], x.get("primary_metric") or "—",
                _num(x.get("primary_value")), _num(x.get("control_value")),
                x.get("criteria_hit", 0), x.get("criteria_total", 0),
                hyp.get("supported", 0), hyp.get("total", 0), _money(x.get("cost"))))
        out.append("")
    else:
        out += ["暂无已完成的实验。", ""]

    en = r.get("energy") or {}
    if en.get("experiments"):
        out += ["### 算力与能耗", ""]
        tot = en.get("totals") or {}
        kwh = float(en.get("kwh") or 0)
        if kwh > 0:
            ktxt = "%s kWh（%s，按采样积分）" % (_num(kwh), en.get("primary_basis") or "—")
        else:
            ktxt = "—（无功耗采样）"
        out.append("- GPU：%s GPU·小时　能耗：%s　成本：%s 元" % (
            _num(tot.get("gpu_hours")), ktxt, _money(tot.get("cost"))))
        if en.get("carbon_kg") is not None:
            out.append("- 碳排：约 %s kgCO₂e（按 %s kgCO₂e/kWh；因子来源由用户负责）" % (
                _num(en.get("carbon_kg")), _num(en.get("factor"))))
        else:
            out.append("- 碳排：未配置电力排放因子，只显示 kWh（不替用户猜因子）")
        out.append("- 边界：%s；外部导入 run 标「无采样」，缺功耗字段显示「—」。" %
                   (en.get("boundary") or "仅 GPU 功耗采样"))
        out += ["", "| 实验 | GPU·小时 | 能耗 | 口径 | 成本 |", "|---|---|---|---|---|"]
        for ex in en.get("experiments") or []:
            k = float(ex.get("kwh") or 0)
            ktxt = ("%s kWh" % _num(k)) if (ex.get("has_measured") or ex.get("has_estimated")) else "—"
            basis = ("实测" if ex.get("has_measured") and not ex.get("has_estimated")
                     else ("估算" if ex.get("has_estimated") and not ex.get("has_measured")
                           else ("实测 + 估算" if k > 0 else "—")))
            out.append("| #%s | %s | %s | %s | %s |" % (
                ex.get("experiment_id"), _num(ex.get("gpu_hours")), ktxt, basis,
                _money(ex.get("cost"))))
        out.append("")

    prog = r.get("in_progress") or []
    out += ["## 四、进行中", ""]
    if prog:
        for x in prog:
            out += ["- **%s**（#%s）：%d 次运行，其中完成 %d、失败 %d%s" % (
                x.get("title") or "", x["id"], x.get("runs_total", 0),
                x.get("runs_finished", 0), x.get("runs_failed", 0),
                ("；缺：" + "、".join(x.get("missing") or [])) if x.get("missing") else "")]
        out.append("")
    else:
        out += ["没有进行中的实验。", ""]

    out += ["## 五、结论卡", ""]
    if r.get("conclusions"):
        for c in r["conclusions"][:50]:
            out.append("- %s（实验 #%s，%s）" % (
                c.get("title") or "", c.get("source_experiment_id") or "—",
                c.get("verify_status") or "unverified"))
        out.append("")
    else:
        out += ["暂无结论卡；本报告不替实验生成结论。", ""]

    if done or prog:
        out += ["## 六、附录：实验链接", ""]
        for x in done + prog:
            out.append("- [%s](/exp/%s)（%d 次运行）" % (
                x.get("title") or ("实验 #%s" % x.get("id")), x.get("id"),
                x.get("runs_total", 0)))
        out.append("")
    return "\n".join(out)


def docx_bytes(r):
    """生成 DOCX；没装 python-docx 时由调用方给出可读提示。"""
    from docx import Document
    doc = Document()
    p = r.get("project") or {}
    t = r.get("totals") or {}
    doc.add_heading("%s · 阶段报告" % (p.get("name") or "项目"), 0)
    doc.add_paragraph("生成时间 %s　范围 %s" % (
        _fmt_ts(r.get("generated_at")),
        (r.get("period") or {}).get("text") or "全部时间"))
    doc.add_heading("一、项目目标", level=1)
    doc.add_paragraph((p.get("description") or "").strip() or "（项目还没有填写目标说明。）")
    doc.add_heading("二、总体情况", level=1)
    for line in ("纳入实验：%d 个（已完成 %d，进行中 %d）" % (
                     t.get("experiments", 0), t.get("completed", 0), t.get("in_progress", 0)),
                 "运行总数：%d（失败 %d）" % (t.get("runs", 0), t.get("failed", 0)),
                 "GPU 花费：%s 元" % _money(t.get("cost")),
                 "结论卡：%d 张" % t.get("conclusions", 0)):
        doc.add_paragraph(line, style="List Bullet")
    en = r.get("energy") or {}
    if en.get("experiments"):
        doc.add_heading("算力与能耗", level=2)
        tot = en.get("totals") or {}
        kwh = float(en.get("kwh") or 0)
        ktxt = ("%s kWh（%s）" % (_num(kwh), en.get("primary_basis") or "—")
                if kwh > 0 else "—（无功耗采样）")
        doc.add_paragraph("GPU %s GPU·小时，能耗 %s，成本 %s 元。" % (
            _num(tot.get("gpu_hours")), ktxt, _money(tot.get("cost"))))
        if en.get("carbon_kg") is not None:
            doc.add_paragraph("碳排约 %s kgCO₂e（按 %s kgCO₂e/kWh；因子来源由用户负责）。" % (
                _num(en.get("carbon_kg")), _num(en.get("factor"))))
        else:
            doc.add_paragraph("未配置电力排放因子，只显示 kWh（不替用户猜因子）。")
        doc.add_paragraph("%s；外部导入 run 标「无采样」，缺功耗字段显示「—」。" %
                          (en.get("boundary") or "仅 GPU 功耗采样"))
        te = doc.add_table(rows=1, cols=5)
        te.style = "Table Grid"
        for i, h in enumerate(("实验", "GPU·小时", "能耗", "口径", "成本")):
            te.rows[0].cells[i].text = h
        for ex in en.get("experiments") or []:
            k = float(ex.get("kwh") or 0)
            cells = te.add_row().cells
            cells[0].text = "#%s" % ex.get("experiment_id")
            cells[1].text = _num(ex.get("gpu_hours"))
            cells[2].text = ("%s kWh" % _num(k)) if k > 0 else "—"
            cells[3].text = ("实测" if ex.get("has_measured") and not ex.get("has_estimated")
                             else ("估算" if ex.get("has_estimated") and not ex.get("has_measured")
                                   else "—"))
            cells[4].text = _money(ex.get("cost"))
    doc.add_heading("三、关键结果（已完成实验）", level=1)
    done = r.get("completed") or []
    if done:
        table = doc.add_table(rows=1, cols=7)
        table.style = "Table Grid"
        for i, h in enumerate(("实验", "主指标", "实测", "对照", "判据", "假设", "花费")):
            table.rows[0].cells[i].text = h
        for x in done:
            hyp = x.get("hypotheses") or {}
            cells = table.add_row().cells
            for i, value in enumerate((
                    x.get("title") or "", x.get("primary_metric") or "—",
                    _num(x.get("primary_value")), _num(x.get("control_value")),
                    "%s/%s" % (x.get("criteria_hit", 0), x.get("criteria_total", 0)),
                    "%s/%s" % (hyp.get("supported", 0), hyp.get("total", 0)),
                    _money(x.get("cost")))):
                cells[i].text = str(value)
    else:
        doc.add_paragraph("暂无已完成的实验。")
    doc.add_heading("四、进行中", level=1)
    if r.get("in_progress"):
        for x in r["in_progress"]:
            doc.add_paragraph("%s（#%s）：%d 次运行，完成 %d、失败 %d" % (
                x.get("title") or "", x["id"], x.get("runs_total", 0),
                x.get("runs_finished", 0), x.get("runs_failed", 0)),
                style="List Bullet")
    else:
        doc.add_paragraph("没有进行中的实验。")
    doc.add_heading("五、结论卡", level=1)
    if r.get("conclusions"):
        for c in r["conclusions"][:50]:
            doc.add_paragraph("%s（实验 #%s）" % (
                c.get("title") or "", c.get("source_experiment_id") or "—"),
                style="List Bullet")
    else:
        doc.add_paragraph("暂无结论卡。")
    import io
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def html(r):
    """可打印的 HTML 页面：浏览器里可直接打印 / 另存 PDF。"""
    p = r.get("project") or {}
    t = r.get("totals") or {}
    esc = _html.escape

    def table(rows):
        if not rows:
            return "<p class='muted'>暂无。</p>"
        head = ("<tr><th>实验</th><th>主指标</th><th>实测</th><th>对照</th>"
                "<th>判据</th><th>假设</th><th>花费</th></tr>")
        body = []
        for x in rows:
            hyp = x.get("hypotheses") or {}
            body.append(
                "<tr><td><a href='/exp/%s'>%s</a><br><span class='muted'>#%s · %s</span></td>"
                "<td>%s</td><td>%s</td><td>%s</td><td>%s/%s</td><td>%s/%s</td><td>%s</td></tr>"
                % (x["id"], esc(x.get("title") or ""), x["id"], esc(x.get("status") or ""),
                   esc(x.get("primary_metric") or "—"),
                   esc(_num(x.get("primary_value"))), esc(_num(x.get("control_value"))),
                   x.get("criteria_hit", 0), x.get("criteria_total", 0),
                   hyp.get("supported", 0), hyp.get("total", 0),
                   esc(_money(x.get("cost")))))
        return "<table>%s%s</table>" % (head, "".join(body))

    prog = "".join("<li><b>%s</b>（#%s）：%d 次运行，完成 %d、失败 %d</li>" % (
        esc(x.get("title") or ""), x["id"], x.get("runs_total", 0),
        x.get("runs_finished", 0), x.get("runs_failed", 0))
        for x in (r.get("in_progress") or [])) or "<li>没有进行中的实验。</li>"
    en = r.get("energy") or {}
    en_html = ""
    if en.get("experiments"):
        kwh = float(en.get("kwh") or 0)
        ktxt = ("%s kWh（%s）" % (esc(_num(kwh)), esc(en.get("primary_basis") or "—"))
                if kwh > 0 else "—（无功耗采样）")
        carbon = ("约 %s kgCO₂e（因子 %s kgCO₂e/kWh，来源由用户负责）" % (
            esc(_num(en.get("carbon_kg"))), esc(_num(en.get("factor"))))
            if en.get("carbon_kg") is not None else "未配置排放因子，只显示 kWh")
        rows = "".join(
            "<tr><td>#%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                ex.get("experiment_id"), esc(_num(ex.get("gpu_hours"))),
                esc(("%s kWh" % _num(ex.get("kwh"))) if float(ex.get("kwh") or 0) > 0 else "—"),
                ("实测" if ex.get("has_measured") and not ex.get("has_estimated")
                 else ("估算" if ex.get("has_estimated") and not ex.get("has_measured") else "—")),
                esc(_money(ex.get("cost"))))
            for ex in en.get("experiments") or [])
        en_html = (
            "<h2>算力与能耗</h2><ul><li>GPU：%s GPU·小时，能耗：%s，碳排：%s</li>"
            "<li>%s；外部导入 run 标「无采样」，缺功耗字段显示「—」。</li></ul>"
            "<table><tr><th>实验</th><th>GPU·小时</th><th>能耗</th><th>口径</th><th>成本</th></tr>%s</table>"
            % (esc(_num((en.get("totals") or {}).get("gpu_hours"))), ktxt, esc(carbon),
               esc(en.get("boundary") or "仅 GPU 功耗采样"), rows))
    concl = "".join("<li>%s（实验 #%s）</li>" % (
        esc(c.get("title") or ""), esc(str(c.get("source_experiment_id") or "—")))
        for c in (r.get("conclusions") or [])) or "<li>暂无结论卡。</li>"
    return """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>%s · 阶段报告</title>
<style>
body{font:15px/1.7 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:900px;margin:40px auto;padding:0 20px;color:#222}
h1{font-size:24px} h2{font-size:18px;margin-top:28px;border-bottom:1px solid #e5e5e5;padding-bottom:4px}
table{border-collapse:collapse;width:100%%;margin:10px 0;font-size:13px}
th,td{border:1px solid #ddd;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#f6f6f6} .muted{color:#888;font-size:12px}
ul{padding-left:20px} .meta{color:#666;font-size:13px}
@media print{body{margin:0} a{color:#222;text-decoration:none}}
</style></head><body>
<h1>%s · 阶段报告</h1>
<p class="meta">生成时间 %s　范围 %s</p>
<h2>一、项目目标</h2><p>%s</p>
<h2>二、总体情况</h2><ul>
<li>纳入实验：%d 个（已完成 %d，进行中 %d）</li>
<li>运行总数：%d（失败 %d）</li>
<li>GPU 花费：%s 元</li><li>结论卡：%d 张</li></ul>
%s
<h2>三、关键结果（已完成实验）</h2>%s
<h2>四、进行中</h2><ul>%s</ul>
<h2>五、结论卡</h2><ul>%s</ul>
<script>window.print && setTimeout(function(){/* 打印交给用户点按钮，不自动弹 */}, 10)</script>
</body></html>""" % (
        esc(p.get("name") or "项目"), esc(p.get("name") or "项目"),
        esc(_fmt_ts(r.get("generated_at"))),
        esc((r.get("period") or {}).get("text") or "全部时间"),
        esc((p.get("description") or "").strip() or "（项目还没有填写目标说明。）"),
        t.get("experiments", 0), t.get("completed", 0), t.get("in_progress", 0),
        t.get("runs", 0), t.get("failed", 0), esc(_money(t.get("cost"))),
        t.get("conclusions", 0), en_html, table(r.get("completed") or []), prog, concl)
