"""第二十二版 J4：组会汇报模式（把已有报告讲成一页页）。

只排版已有事实：数据全部来自 report.build / project_report.build / 消融表 /
结论卡 / 迭代建议，不调用 LLM 写新结论、不生成新统计；临时讲稿备注只留在
浏览器的当前页面状态，不落库。离线 HTML 单文件（内联 CSS / SVG / JS，无外链
资源）；PPTX 为可选能力（python-pptx 未安装时只隐藏入口并提示）。
"""
import html as _html
import json
import re
import time
from html.parser import HTMLParser
from urllib.parse import quote as _url_quote

from core import db

MAX_TEXT = 360
EDITABLE_BLOCK_TYPES = ("text", "bullets", "table", "note")
MAX_BULLETS = 8
EDIT_LIMITS = {"title": 300, "text": 700, "item": 420, "note": 500, "cell": 2000}


def _quote_name(name):
    """下载文件名按 RFC 5987 编码（中文 / 空格安全）。"""
    return _url_quote(str(name or "present.html"))


def _esc(v):
    return _html.escape(str(v if v is not None else ""), quote=True)


def _clip(v, n=MAX_TEXT):
    s = str(v if v is not None else "").strip()
    if len(s) <= n:
        return s
    return s[:n].rstrip() + "…（详见报告）"


def _fmt_num(v, digits=4):
    if v is None or v == "":
        return "—"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return _clip(v, 80)
    if x != x:
        return "—"
    if x == int(x):
        return str(int(x))
    return ("%.*f" % (digits, x)).rstrip("0").rstrip(".")


def _fmt_ts(ts):
    if not ts:
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except Exception:
        return str(ts)


STATUS_LABELS = {
    "done": "已完成", "finished": "已完成", "completed": "已完成",
    "complete": "已完成", "success": "已完成", "succeeded": "已完成",
    "running": "运行中", "in_progress": "运行中", "in-progress": "运行中",
    "active": "运行中", "queued": "排队中", "pending": "待运行",
    "waiting": "待运行", "failed": "失败", "failure": "失败",
    "error": "失败", "errored": "失败", "cancelled": "已取消",
    "canceled": "已取消", "stopped": "已停止", "draft": "草稿",
    "verified": "已验证", "unverified": "未验证",
    "pass": "通过", "minor": "有保留", "major": "不通过",
}

_DEMO_PREFIX_RE = re.compile(r"^\s*演示\s*[·•\-—–:|：]\s*")
_STATUS_SUFFIX_RE = re.compile(
    r"\s*[（(【\[]\s*(已完成|完成|进行中|运行中|失败|已失败|done|finished|"
    r"running|failed|error)\s*[)）】\]]\s*$", re.I)


def _status_label(value):
    """模板层统一状态映射：内部状态码 → 可读中文，避免 done / finished 混用。"""
    s = str(value if value is not None else "").strip()
    if not s:
        return "—"
    return STATUS_LABELS.get(s.lower(), s)


def _clean_title(value):
    """去掉内部数据式标题前缀「演示 · 」与重复的状态后缀「（已完成）」。"""
    raw = str(value if value is not None else "").strip()
    if not raw:
        return raw
    s = _DEMO_PREFIX_RE.sub("", raw)
    while True:
        nxt = _STATUS_SUFFIX_RE.sub("", s).strip()
        if nxt == s:
            break
        s = _DEMO_PREFIX_RE.sub("", nxt).strip()
    return s or raw


_METRIC_LABELS = {
    "val/acc": "验证集准确率", "val_acc": "验证集准确率",
    "valacc": "验证集准确率", "validation_accuracy": "验证集准确率",
    "val/accuracy": "验证集准确率", "val/f1": "验证集 F1",
    "val_f1": "验证集 F1", "val/loss": "验证集损失",
    "val_loss": "验证集损失", "train/loss": "训练损失",
    "train_loss": "训练损失", "train/acc": "训练准确率",
    "train_acc": "训练准确率", "test/acc": "测试集准确率",
    "test_acc": "测试集准确率", "test/f1": "测试集 F1",
    "test_f1": "测试集 F1", "accuracy": "准确率", "acc": "准确率",
    "precision": "精确率", "recall": "召回率", "f1": "F1",
    "auc": "AUC", "loss": "损失",
}


_METRIC_CANON = {
    "valacc": "val_acc", "validation_accuracy": "val_acc",
    "val_accuracy": "val_acc", "val/accuracy": "val_acc",
    "accuracy": "acc",
}


def _metric_label(name):
    """指标首次出现时给出中文全称并保留原指标键，例如「验证集准确率（val/acc）」。"""
    key = str(name if name is not None else "").strip()
    if not key:
        return "—"
    low = key.lower()
    friendly = _METRIC_LABELS.get(low) or _METRIC_LABELS.get(low.replace("/", "_"))
    if friendly:
        shown = _METRIC_CANON.get(low, key)
        return "%s（%s）" % (friendly, shown)
    return key


def _cover_metrics(stats, plan_metrics=None, limit=3):
    """封面关键指标卡：优先计划指标与验证/准确率类指标，数字完全来自既有统计。"""
    stats = stats if isinstance(stats, dict) else {}
    names = list(stats.keys())
    plan_names = [str(x) for x in (plan_metrics or []) if str(x or "").strip()]
    priority = [
        plan_names,
        [n for n in names if ("val" in n.lower() or "acc" in n.lower())],
        [n for n in names if "train" not in n.lower()],
        names,
    ]
    items, seen = [], set()
    for group in priority:
        for name in group:
            if len(items) >= limit:
                return items
            if name in seen:
                continue
            seen.add(name)
            m = stats.get(name)
            if not isinstance(m, dict) or not m.get("n"):
                continue
            sub = "n=%s" % m.get("n")
            if m.get("std") is not None:
                sub += " · 标准差 %s" % _fmt_num(m.get("std"))
            value = m.get("mean") if m.get("mean") is not None else m.get("last")
            items.append({"label": _metric_label(name),
                          "value": _fmt_num(value), "sub": sub})
    return items


def _members(pid):
    names = []
    try:
        for r in db.q("""SELECT u.username FROM project_members pm
                         JOIN users u ON u.id=pm.user_id WHERE pm.project_id=?
                         ORDER BY pm.id""", (int(pid or 0),)):
            if r.get("username"):
                names.append(r["username"])
    except Exception:
        pass
    return names


def _line_svg(series, name):
    """把指标序列画成内联 SVG（不依赖 matplotlib）；没有数据返回空串。"""
    pts = [(p.get("s"), p.get("v")) for p in (series or [])
           if p.get("v") is not None]
    if not pts:
        return ""
    ys = [float(v) for _, v in pts]
    ymin, ymax = min(ys), max(ys)
    if ymax == ymin:
        ymax = ymin + 1.0
    xs = list(range(len(pts)))
    xmax = max(1, len(pts) - 1)
    w, h, padl, padr, padt, padb = 640, 250, 54, 16, 16, 30
    def X(i):
        return padl + (w - padl - padr) * (i / xmax)
    def Y(v):
        return padt + (h - padt - padb) * (1 - (float(v) - ymin) / (ymax - ymin))
    poly = " ".join("%.1f,%.1f" % (X(i), Y(v)) for i, (_, v) in enumerate(pts))
    y_ticks = []
    for k in range(4):
        val = ymin + (ymax - ymin) * k / 3.0
        yy = Y(val)
        y_ticks.append(
            '<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#DDE6ED" stroke-width="1"/>'
            '<text x="%d" y="%.1f" text-anchor="end" class="p-axis">%s</text>'
            % (padl, yy, w - padr, yy, padl - 8, yy + 4, _esc(_fmt_num(val, 3))))
    label = _metric_label(name)
    return (
        '<svg class="p-svg" viewBox="0 0 %d %d" role="img" aria-label="%s 曲线">'
        '<rect x="0" y="0" width="%d" height="%d" fill="#FFFFFF"/>%s'
        '<polyline fill="none" stroke="#2F6FA3" stroke-width="2.4" '
        'stroke-linecap="round" stroke-linejoin="round" points="%s"/>'
        '<text x="%d" y="%d" class="p-axis-title">%s</text>'
        '</svg>' % (w, h, _esc(label), w, h, "".join(y_ticks), poly,
                    padl, h - 8, _esc(label)))


def _edit_attrs(editable, placeholder="", maxlen=0):
    """可编辑字段属性；只读视图返回空串，保持离线 HTML 的干净结构。"""
    if not editable:
        return ""
    ph = (' data-placeholder="%s"' % _esc(placeholder)) if placeholder else ""
    ml = (' data-maxlen="%d"' % int(maxlen)) if maxlen else ""
    return ' contenteditable="true" spellcheck="false"%s%s' % (ml, ph)


def _block_attrs(kind, editable):
    return (' data-edit-block="%s"' % kind) if editable else ""


def _pos_style(layout, key):
    """把元素相对位置（父容器百分比偏移）转成 CSS 自定义属性。"""
    item = (layout or {}).get(key) if isinstance(layout, dict) and key else None
    if not isinstance(item, dict):
        return ""
    try:
        dx = float(item.get("dx") or 0)
        dy = float(item.get("dy") or 0)
    except (TypeError, ValueError):
        return ""
    parts = []
    if dx:
        parts.append("--pdx:%g" % dx)
    if dy:
        parts.append("--pdy:%g" % dy)
    return ";".join(parts)


def _layout_only_attrs(layout, key):
    """可拖动元素的最小属性集：稳定键 + 已保存的位置偏移。"""
    out = ' data-layout-key="%s"' % _esc(key)
    ps = _pos_style(layout, key)
    if ps:
        out += ' style="%s"' % _esc(ps)
    return out


def _align_attrs(align, editable, layout=None, key=None):
    """块级对齐 + 位置偏移：可编辑视图带 data-align 供工具栏读写。"""
    a = align if align in ("left", "center", "right") else "left"
    out = (' data-align="%s"' % a) if editable else ""
    if key:
        out += ' data-layout-key="%s"' % _esc(key)
    styles = []
    if a != "left":
        styles.append("text-align:%s" % a)
    if key:
        ps = _pos_style(layout, key)
        if ps:
            styles.append(ps)
    if styles:
        out += ' style="%s"' % _esc(";".join(styles))
    return out


def _field_html(plain, rich, clip=None):
    """富文本（已由 present_edit 消毒）优先；否则回退到转义后的纯文本。"""
    if rich:
        return rich
    text = _clip(plain, clip) if clip else (plain if plain is not None else "")
    return _esc(text)


def _css_color_rgb(value):
    v = str(value or "").strip()
    m = re.fullmatch(r"#([0-9a-fA-F]{6})", v)
    if m:
        h = m.group(1)
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    m = re.fullmatch(r"#([0-9a-fA-F]{3})", v)
    if m:
        h = m.group(1)
        return tuple(int(c * 2, 16) for c in h)
    m = re.fullmatch(
        r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*[0-9.]+)?\s*\)", v)
    if m:
        return tuple(max(0, min(255, int(m.group(i)))) for i in (1, 2, 3))
    return None


class _InlineRunParser(HTMLParser):
    """把已消毒的内联 HTML 拆成带样式的文本段（供可选 PPTX 导出使用）。"""

    BASE = {"bold": False, "italic": False, "underline": False,
            "color": None, "size": None, "font": None}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = [("", dict(self.BASE))]
        self.runs = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "br":
            self._append("\n")
            return
        state = dict(self.stack[-1][1])
        if tag in ("b", "strong"):
            state["bold"] = True
        elif tag in ("i", "em"):
            state["italic"] = True
        elif tag == "u":
            state["underline"] = True
        for key, val in attrs:
            if str(key).lower() != "style" or not val:
                continue
            for decl in val.split(";"):
                if ":" not in decl:
                    continue
                prop, value = decl.split(":", 1)
                prop, value = prop.strip().lower(), value.strip()
                if prop == "font-weight":
                    state["bold"] = value.lower() in ("bold", "600", "700", "800", "900")
                elif prop == "font-style":
                    state["italic"] = value.lower() in ("italic", "oblique")
                elif prop == "text-decoration-line":
                    if "underline" in value.lower().split():
                        state["underline"] = True
                elif prop == "color":
                    rgb = _css_color_rgb(value)
                    if rgb:
                        state["color"] = rgb
                elif prop == "font-size":
                    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)px", value, re.I)
                    if m:
                        state["size"] = float(m.group(1)) * 0.75
                elif prop == "font-family":
                    state["font"] = value.strip().strip("\"'") or None
        self.stack.append((tag, state))

    def handle_startendtag(self, tag, attrs):
        if tag.lower() == "br":
            self._append("\n")
        else:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if data:
            self._append(data)

    def _append(self, text):
        text = str(text).replace("\u00a0", " ")
        if not text:
            return
        state = self.stack[-1][1]
        if self.runs and self.runs[-1]["state"] == state:
            self.runs[-1]["text"] += text
        else:
            self.runs.append({"text": text, "state": dict(state)})


def _rich_runs(html_text, fallback_text=""):
    """把一页里的富文本字段还原成文本段；无富文本时退回纯文本。"""
    base = [{"text": str(fallback_text or ""), "state": dict(_InlineRunParser.BASE)}] \
        if fallback_text else []
    if not html_text:
        return base
    parser = _InlineRunParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        return base
    return parser.runs or base


def _clip_runs(runs, max_chars):
    out = []
    left = int(max_chars)
    for seg in runs or []:
        if left <= 0:
            break
        text = str(seg.get("text") or "")
        if not text:
            continue
        if len(text) > left:
            text = text[:left]
        out.append({"text": text, "state": seg.get("state") or {}})
        left -= len(text)
    return out


def _fill_text_frame(text_frame, paragraphs, align=None):
    """把若干段 runs 写入 PPTX 文本框；paragraphs 为 [(runs, level, size), ...]。"""
    if text_frame is None or not paragraphs:
        return
    from pptx.dml.color import RGBColor
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Pt
    text_frame.clear()
    for idx, (runs, level, size) in enumerate(paragraphs):
        p = text_frame.paragraphs[0] if idx == 0 else text_frame.add_paragraph()
        p.level = int(level or 0)
        if align in ("center", "right"):
            p.alignment = PP_ALIGN.CENTER if align == "center" else PP_ALIGN.RIGHT
        for seg in runs or []:
            text = str(seg.get("text") or "")
            if not text:
                continue
            run = p.add_run()
            run.text = text
            st = seg.get("state") or {}
            font = run.font
            font.size = Pt(st.get("size") or size or 16)
            if st.get("bold"):
                font.bold = True
            if st.get("italic"):
                font.italic = True
            if st.get("underline"):
                font.underline = True
            if st.get("font"):
                font.name = st["font"]
            if st.get("color"):
                r, g, b = st["color"]
                font.color.rgb = RGBColor(int(r), int(g), int(b))


def _block_paragraphs(slide, max_paragraphs=8, cover=False):
    """按内容块生成 PPTX 段落（与页面固定模板同序）。"""
    out = []
    for b in (slide or {}).get("blocks") or []:
        if len(out) >= max_paragraphs:
            break
        kind = b.get("type")
        if kind in ("text", "note"):
            runs = _rich_runs(b.get("html"), b.get("text") or "")
            if runs and runs[0].get("text", "").strip():
                lim = 700 if kind == "text" else 500
                out.append((_clip_runs(runs, lim), 0, 16 if kind == "text" else 13))
        elif kind == "bullets":
            items = b.get("items") or []
            htmls = b.get("items_html") or []
            for i, item in enumerate(items):
                if len(out) >= max_paragraphs:
                    break
                runs = _rich_runs(htmls[i] if i < len(htmls) else None, item)
                if runs:
                    out.append((_clip_runs(runs, 220), 0, 16))
        elif kind == "figure" and not b.get("svg") and b.get("note"):
            runs = _rich_runs(None, b.get("note") or "")
            if runs:
                out.append((_clip_runs(runs, 160), 0, 12))
    if cover:
        return out[:2]
    return out


ANIMATION_NAMES = ("fade", "up", "left", "right", "zoom", "wipe")


def _extra_box_style(el):
    return "left:%g%%;top:%g%%;width:%g%%;height:%g%%" % (
        float(el.get("x") or 0), float(el.get("y") or 0),
        float(el.get("w") or 0), float(el.get("h") or 0))


def _extra_data_attrs(el):
    return (' data-x="%g" data-y="%g" data-w="%g" data-h="%g"'
            % (float(el.get("x") or 0), float(el.get("y") or 0),
               float(el.get("w") or 0), float(el.get("h") or 0)))


def _extras_html(elements, editable=False):
    """用户插入的文本框 / 图片（相对舞台百分比定位）；只读视图不带操作控件。"""
    out = []
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        typ = el.get("type")
        if typ not in ("textbox", "image"):
            continue
        eid = _esc(el.get("id") or "")
        style = _extra_box_style(el)
        data_attrs = _extra_data_attrs(el)
        controls = ""
        if editable:
            replace_btn = ""
            if typ == "image":
                replace_btn = (
                    '<button type="button" class="p-extra-replace" data-act="replace-extra" '
                    'aria-label="替换图片" title="替换图片">↻ 换图</button>')
            controls = (
                '<div class="p-extra-bar">'
                '<button type="button" class="p-extra-move" data-act="move-extra" '
                'aria-label="拖动移动" title="拖动移动">✥ 拖动</button>'
                + replace_btn +
                '<button type="button" class="p-extra-del" data-act="del-extra" '
                'aria-label="删除插入元素" title="删除">× 删除</button>'
                '</div>'
                '<span class="p-extra-resize" data-act="resize-extra" role="button" '
                'tabindex="0" aria-label="拖动缩放" title="拖动缩放">↘</span>')
        if typ == "textbox":
            inner = (
                '<div class="p-extra-text"%s%s>%s</div>'
                % (_align_attrs(el.get("align"), editable),
                   _edit_attrs(editable, "点击输入文本", 700),
                   _field_html(el.get("text") or "", el.get("html"))))
        else:
            inner = (
                '<img src="%s" alt="%s" draggable="false">'
                % (_esc(el.get("src") or ""), _esc(el.get("name") or "image")))
        out.append(
            '<div class="p-extra p-extra-%s" data-el-id="%s" data-el-type="%s" '
            'data-anim-target="extra:%s"%s style="%s">%s%s</div>'
            % (typ, eid, typ, eid, data_attrs, style, inner, controls))
    return "".join(out)


def _blocks_html(blocks, editable=False, layout=None):
    """把内容块渲染成 HTML；每块带 data-anim-target 与 data-layout-key，供动画与拖动定位。"""
    out = []
    for bi, b in enumerate(blocks or []):
        kind = b.get("type")
        target = ' data-anim-target="block:%d"' % bi
        lkey = "block:%d" % bi
        if kind == "text":
            out.append('<p class="p-text"%s%s%s%s>%s</p>' % (
                target,
                _block_attrs("text", editable),
                _align_attrs(b.get("align"), editable, layout, lkey),
                _edit_attrs(editable, "点击编辑正文", EDIT_LIMITS["text"]),
                _field_html(b.get("text"), b.get("html"), 700)))
        elif kind == "bullets":
            all_items = [x for x in (b.get("items") or []) if str(x or "").strip()]
            items = all_items[:MAX_BULLETS]
            item_htmls = b.get("items_html") or []
            if editable:
                def _li(i, x):
                    rich = item_htmls[i] if i < len(item_htmls) else None
                    return (
                        '<li><span class="p-li-text"%s>%s</span>'
                        '<button type="button" class="p-item-del" data-act="del-bullet" '
                        'aria-label="删除要点" title="删除要点">×</button></li>'
                        % (_edit_attrs(True, "要点", EDIT_LIMITS["item"]),
                           _field_html(x, rich, 420)))
                lis = "".join(_li(i, x) for i, x in enumerate(items))
                out.append(
                    '<div class="p-bullets-wrap"%s%s><ul class="p-list" data-edit-block="bullets"%s>'
                    '%s</ul><button type="button" class="p-add" data-act="add-bullet" '
                    'title="添加一条要点">＋ 添加要点</button></div>'
                    % (target, _layout_only_attrs(layout, lkey),
                       _align_attrs(b.get("align"), True), lis))
            elif items:
                lis = "".join(
                    '<li>%s</li>' % _field_html(
                        x, item_htmls[i] if i < len(item_htmls) else None, 420)
                    for i, x in enumerate(items))
                out.append('<ul class="p-list"%s%s>%s</ul>'
                           % (target, _align_attrs(b.get("align"), False, layout, lkey), lis))
        elif kind == "table":
            headers = b.get("headers") or []
            rows = b.get("rows") or []
            rows_html = b.get("rows_html") or []
            rows_align = b.get("rows_align") or []
            if headers:
                if editable:
                    cells = "".join("<th%s>%s</th>" % (
                        _edit_attrs(True, "表头", 120), _esc(h)) for h in headers)
                else:
                    cells = "".join("<th>%s</th>" % _esc(h) for h in headers)
                if rows:
                    body_rows = []
                    for ri, row in enumerate(rows[:14]):
                        r_html = rows_html[ri] if ri < len(rows_html) else []
                        r_align = rows_align[ri] if ri < len(rows_align) else []
                        tds = []
                        for ci, c in enumerate(row):
                            rich = r_html[ci] if ci < len(r_html) else None
                            al = r_align[ci] if ci < len(r_align) else "left"
                            tds.append("<td%s%s>%s</td>" % (
                                _align_attrs(al, editable),
                                _edit_attrs(editable, "—", EDIT_LIMITS["cell"]),
                                _field_html(c, rich)))
                        body_rows.append("<tr>%s</tr>" % "".join(tds))
                    body = "".join(body_rows)
                elif editable:
                    body = ('<tr>%s</tr>' % "".join(
                        "<td%s>%s</td>" % (
                            _edit_attrs(editable, "—", EDIT_LIMITS["cell"]), "暂无")
                        for _ in headers))
                else:
                    body = '<tr><td colspan="%d" class="p-muted">暂无</td></tr>' % len(headers)
                out.append('<div class="p-table-wrap"%s%s><table class="p-table"%s>'
                           '<thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>'
                           % (target, _layout_only_attrs(layout, lkey),
                              _block_attrs("table", editable), cells, body))
        elif kind == "figure":
            svg = b.get("svg") or ""
            if svg:
                out.append('<div class="p-figure"%s%s>%s</div>'
                           % (target, _layout_only_attrs(layout, lkey), svg))
            else:
                out.append('<div class="p-figure p-figure-empty"%s%s>%s</div>'
                           % (target, _layout_only_attrs(layout, lkey),
                              _esc(b.get("note") or "暂无图（主结果表格仍可用）")))
        elif kind == "metrics":
            cards = []
            for m in (b.get("items") or []):
                if not isinstance(m, dict):
                    continue
                label = m.get("label") or ""
                value = m.get("value") if m.get("value") is not None else "—"
                sub = m.get("sub") or ""
                if editable:
                    cards.append(
                        '<div class="p-metric">'
                        '<div class="p-metric-label"%s</div>'
                        '<div class="p-metric-value"%s</div>'
                        '<div class="p-metric-sub"%s</div>'
                        '</div>' % (
                            _edit_attrs(True, "指标名称", 120) + ">" + _esc(label),
                            _edit_attrs(True, "数值", 60) + ">" + _esc(value),
                            _edit_attrs(True, "补充说明", 180) + ">" + _esc(sub)))
                else:
                    cards.append(
                        '<div class="p-metric">'
                        '<div class="p-metric-label">%s</div>'
                        '<div class="p-metric-value">%s</div>'
                        '<div class="p-metric-sub">%s</div>'
                        '</div>' % (_esc(label), _esc(value), _esc(sub)))
            if cards:
                edit_metrics = ' data-edit-metrics="1"' if editable else ""
                out.append('<div class="p-metrics"%s%s%s>%s</div>'
                           % (target, _layout_only_attrs(layout, lkey),
                              edit_metrics, "".join(cards)))
        elif kind == "note":
            out.append('<p class="p-note"%s%s%s%s>%s</p>' % (
                target,
                _block_attrs("note", editable),
                _align_attrs(b.get("align"), editable, layout, lkey),
                _edit_attrs(editable, "点击编辑说明", EDIT_LIMITS["note"]),
                _field_html(b.get("text"), b.get("html"), 500)))
    return "".join(out)

def _sync_slide(slide):
    """按 blocks 同步只读 body_html 与 PPTX 用的要点 / 表格摘要。"""
    blocks = slide.get("blocks") or []
    bullets = []
    tables = []
    for b in blocks:
        if b.get("type") == "bullets":
            bullets.extend(str(x) for x in (b.get("items") or [])[:6])
        elif b.get("type") == "text":
            bullets.append(str(b.get("text") or "")[:MAX_TEXT])
        elif b.get("type") == "table":
            tables.append({"headers": b.get("headers") or [], "rows": b.get("rows") or []})
        elif b.get("type") == "figure" and b.get("note"):
            bullets.append(str(b.get("note")))
    slide["body_html"] = _blocks_html(blocks, editable=False, layout=slide.get("layout"))
    slide["bullets"] = bullets
    slide["tables"] = tables
    slide["has_figure"] = any(b.get("type") == "figure" and b.get("svg") for b in blocks)
    return slide


def _slide(sid, title, blocks, kicker="", foot="", empty=False):
    slide = {"id": sid, "title": title, "kicker": kicker, "foot": foot,
             "empty": bool(empty), "blocks": list(blocks or [])}
    return _sync_slide(slide)


def _criteria_rows(summary):
    rows = []
    checks = ((summary or {}).get("verification") or {}).get("criteria") or {}
    for c in (checks.get("checks") or [])[:8]:
        rows.append([c.get("kind") or "", c.get("criterion") or
                     (("%s %s %s" % (c.get("metric") or "", c.get("op") or "",
                                     c.get("threshold") or "")).strip()),
                     c.get("observed") if c.get("observed") is not None else "—",
                     c.get("status") or ""])
    return rows


def _ablation_blocks(tables):
    blocks = []
    for t in tables or []:
        rows = []
        for row in (t.get("rows") or []):
            n = int(row.get("n") or 0)
            if n > 1:
                val = "%s ± %s（n=%d）" % (_fmt_num(row.get("mean")), _fmt_num(row.get("std")), n)
            elif n:
                val = "%s（n=1）" % _fmt_num(row.get("mean"))
            else:
                val = "—"
            if row.get("role") == "base":
                delta = "0（基线）"
            elif not t.get("has_base"):
                delta = "无基线"
            elif row.get("delta") is None:
                delta = "—"
            else:
                delta = "%+.4g" % float(row.get("delta"))
                if row.get("within_noise") is not None:
                    delta += "（种子噪声内）" if row.get("within_noise") else "（超出种子噪声）"
            ci = row.get("ci95")
            ci_txt = ("[%s, %s]" % (_fmt_num(ci[0]), _fmt_num(ci[1]))
                      if isinstance(ci, (list, tuple)) else "样本不足")
            parts = []
            if row.get("cost_delta") is not None:
                parts.append("成本 %+.2f" % float(row["cost_delta"]))
            if row.get("duration_delta") is not None:
                parts.append("耗时 %+.1fs" % float(row["duration_delta"]))
            rows.append([row.get("variant"), val, delta, ci_txt,
                         "；".join(parts) or "—",
                         _status_label(row.get("status_label") or row.get("status") or "")])
        blocks.append({"type": "text",
                       "text": "消融批次 #%s · 主指标 %s" % (
                           t.get("batch_id"), _metric_label(t.get("metric")))})
        blocks.append({"type": "table",
                       "headers": ["变体", "主指标", "Δ", "95% CI", "成本/耗时 Δ", "状态"],
                       "rows": rows})
        if t.get("note"):
            blocks.append({"type": "note", "text": t.get("note")})
    return blocks


def build_experiment(eid):
    """用 report.build 的已有数据组一页页幻灯片；不另建统计。"""
    from core.analysis import report as report_mod
    r = report_mod.build(eid)
    if not r:
        return None
    finished_runs = [x for x in (r.get("runs") or [])
                     if str(x.get("status") or "") == "finished"]
    if not finished_runs:
        # 没有已完成 run：空状态而不是 500（不硬凑演示页）
        return {
            "kind": "experiment", "id": int(eid), "title": _clean_title(r.get("title") or ""),
            "subtitle": "", "slides": [], "exit_url": "/exp/%s" % int(eid),
            "offline_name": "present-exp-%s.html" % int(eid),
            "pptx_name": "present-exp-%s.pptx" % int(eid),
            "template": "fixed", "template_version": 1,
            "generated_at": db.now(),
        }
    exp_row = db.q1("SELECT * FROM experiments WHERE id=?", (int(eid),)) or {}
    pid = int(exp_row.get("project_id") or 0)
    summary = r.get("summary") or {}
    plan = r.get("plan") or {}
    runs = [x for x in (r.get("runs") or []) if x.get("status") == "finished"]
    latest = r.get("latest") or {}
    foot_run = ("run #%s · %s" % (latest.get("id"), _fmt_ts(latest.get("finished_at")))
                if latest else "")
    foot = ('<a href="/exp/%s">打开实验</a> · <a href="/report/%s">查看完整报告</a>'
            % (int(eid), int(eid)))
    slides = []
    deck_title = _clean_title(r.get("title") or "实验 #%s" % eid)

    members = _members(pid)
    stats = (r.get("stats") or {}).get("metrics") or {}
    plan_metrics = []
    for m in (plan.get("metrics") or []):
        if isinstance(m, dict):
            plan_metrics.append(str(m.get("name") or ""))
        else:
            plan_metrics.append(str(m))
    status_text = _status_label(r.get("status"))
    verdict_label = _status_label(summary.get("verdict")) if summary.get("verdict") else ""
    cover_bullets = []
    if verdict_label and verdict_label != status_text:
        cover_bullets.append("判定：%s" % verdict_label)
    cover_bullets.append("状态：%s" % status_text)
    cover_bullets.append("创建：%s" % _fmt_ts(r.get("created_at")))
    cover_bullets.append("成员：%s" % ("、".join(members) if members else "—"))
    cover_blocks = [
        {"type": "text", "text": summary.get("one_liner") or plan.get("core_claim") or "（尚未生成总结）"},
        {"type": "bullets", "items": cover_bullets},
    ]
    cover_metrics = _cover_metrics(stats, plan_metrics)
    if cover_metrics:
        cover_blocks.append({"type": "metrics", "items": cover_metrics})
    slides.append(_slide("cover", deck_title, cover_blocks,
                         kicker="组会汇报 · 实验", foot=foot))

    hypothesis = plan.get("hypothesis") or []
    q_blocks = [
        {"type": "text", "text": r.get("innovation") or "—"},
        {"type": "bullets", "items": (
            (["核心命题：%s" % plan.get("core_claim")] if plan.get("core_claim") else [])
            + [str(h) for h in hypothesis[:6]])},
    ]
    slides.append(_slide("question", "研究问题与假设", q_blocks, kicker="01 · 问题",
                         empty=not (r.get("innovation") or hypothesis or plan.get("core_claim"))))

    ds_rows = [[d.get("name") or "—", d.get("version") or "—",
                (d.get("hash") or "—")] for d in (r.get("datasets") or [])
               if isinstance(d, dict)]
    scheme_blocks = [
        {"type": "table", "headers": ["数据集", "版本", "指纹"],
         "rows": ds_rows or [["暂无绑定数据版本", "—", "—"]]},
        {"type": "bullets", "items": (
            (["指标：%s" % "、".join([_metric_label(x) for x in plan_metrics if x])] if plan_metrics else [])
            + (["方法：%s" % (plan.get("method") or plan.get("approach"))]
               if (plan.get("method") or plan.get("approach")) else [])
            + (["代码快照：%s" % (r.get("code_sha") or "")[:12]] if r.get("code_sha") else []))},
    ]
    slides.append(_slide("scheme", "数据与方案", scheme_blocks, kicker="02 · 方案",
                         empty=not (ds_rows or plan_metrics)))

    stat_rows = []
    stat_names = []
    for name, m in list(stats.items())[:10]:
        if not isinstance(m, dict) or not m.get("n"):
            continue
        ci = m.get("ci") or {}
        ci_txt = ("[%s, %s]" % (_fmt_num(ci.get("lo")), _fmt_num(ci.get("hi")))
                  if ci else "样本不足")
        stat_rows.append([_metric_label(name), m.get("n"), "%s ± %s" % (
            _fmt_num(m.get("mean")), _fmt_num(m.get("std"))), ci_txt,
            _fmt_num(m.get("best"))])
        stat_names.append(name)
    series, metric_name = {}, ""
    if latest and latest.get("id"):
        try:
            series = db.metrics_series(int(latest["id"]))
        except Exception:
            series = {}
    if series:
        metric_name = sorted(series)[0]
        for cand in stat_names:
            if cand in series:
                metric_name = cand
                break
    svg = _line_svg(series.get(metric_name), metric_name) if series else ""
    result_blocks = [
        {"type": "table", "headers": ["指标", "n", "均值 ± 标准差", "95% CI", "最优"],
         "rows": stat_rows or [["暂无统计", "—", "—", "—", "—"]]},
        {"type": "figure", "svg": svg,
         "note": ("暂无曲线数据（缺图时主结果表格仍可用）" if not svg else "")},
    ]
    slides.append(_slide("results", "主结果", result_blocks, kicker="03 · 结果",
                         foot=foot_run,
                         empty=not stat_rows))

    abl = r.get("ablation") or []
    if abl:
        cmp_blocks = []
        for t in abl[:2]:
            cmp_blocks += _ablation_blocks([t])
        slides.append(_slide("compare", "对比 / 消融", cmp_blocks, kicker="04 · 消融"))
    else:
        reps = r.get("replication") or []
        if reps:
            rb = []
            for item in reps[:2]:
                rows = []
                for name, st in (item.get("metrics") or {}).items():
                    ci = st.get("ci95")
                    rows.append([_metric_label(name), st.get("n"), "%s ± %s" % (
                        _fmt_num(st.get("mean")), _fmt_num(st.get("std"))),
                        ("[%s, %s]" % (_fmt_num(ci[0]), _fmt_num(ci[1]))
                         if ci else "样本不足")])
                rb.append({"type": "text", "text": "重复组 #%s（seed 策略 %s）" % (
                    item.get("batch_id"), item.get("seed_policy") or "—")})
                rb.append({"type": "table", "headers": ["指标", "n", "均值 ± 标准差", "95% CI"],
                           "rows": rows})
            slides.append(_slide("compare", "对比 / 消融", rb, kicker="04 · 重复"))
        else:
            slides.append(_slide("compare", "对比 / 消融",
                                 [{"type": "note", "text": "暂无消融 / 对比数据"}],
                                 kicker="04 · 消融", empty=True))

    crit_rows = _criteria_rows(r)
    conc_blocks = [
        {"type": "text", "text": summary.get("verdict") or "暂无结论"},
        {"type": "bullets", "items": (
            (["核心结论：%s" % summary.get("one_liner")] if summary.get("one_liner") else [])
            + [str(x) for x in (summary.get("key_findings") or [])[:5]])},
    ]
    if crit_rows:
        conc_blocks.append({"type": "table", "headers": ["类型", "判据", "实测", "判定"],
                            "rows": crit_rows})
    slides.append(_slide("conclusions", "结论与证据", conc_blocks, kicker="05 · 结论",
                         foot=foot_run,
                         empty=not (summary.get("verdict") or summary.get("key_findings") or crit_rows)))

    next_items = []
    for x in (summary.get("next_steps") or [])[:4]:
        next_items.append(str(x))
    for x in (summary.get("limitations") or [])[:3]:
        next_items.append("局限：%s" % x)
    for x in (summary.get("anomalies") or [])[:3]:
        next_items.append("异常：%s" % x)
    for x in (plan.get("risks") or [])[:2]:
        next_items.append("风险：%s" % x)
    try:
        plans = db.list_iteration_plans(experiment_id=int(eid), status="active", limit=1)
        if plans:
            next_items.append("已有进行中的迭代计划 #%s（下一轮建议见实验页）" % plans[0].get("id"))
    except Exception:
        pass
    slides.append(_slide("next", "下一步与风险",
                         [{"type": "bullets", "items": next_items}] if next_items
                         else [{"type": "note", "text": "暂无下一步建议或风险记录"}],
                         kicker="06 · 下一步", empty=not next_items))

    env = r.get("env") or {}
    app_blocks = []
    app_items = []
    if env.get("seed") is not None:
        app_items.append("随机种子：%s" % env.get("seed"))
    if env.get("python"):
        app_items.append("Python：%s" % env.get("python"))
    if env.get("host"):
        app_items.append("主机：%s" % env.get("host"))
    if r.get("code_sha"):
        app_items.append("代码快照：%s" % r.get("code_sha"))
    if r.get("criteria_locked"):
        app_items.append("判据状态：已锁定")
    if app_items:
        app_blocks.append({"type": "bullets", "items": app_items})
    audits = r.get("audits") or []
    if audits:
        app_blocks.append({"type": "text", "text": "审计摘要：共 %s 条记录" % len(audits)})
        app_blocks.append({"type": "bullets", "items": [
            "%s · %s" % (_fmt_ts(a.get("ts")), a.get("action") or "") for a in audits[:6]]})
    if app_blocks:
        slides.append(_slide("appendix", "附录：复现配置与审计", app_blocks, kicker="附录"))
    return {
        "kind": "experiment", "id": int(eid), "title": deck_title,
        "subtitle": summary.get("one_liner") or "",
        "slides": slides,
        "exit_url": "/exp/%s" % int(eid),
        "offline_name": "present-exp-%s.html" % int(eid),
        "pptx_name": "present-exp-%s.pptx" % int(eid),
        "template": "fixed", "template_version": 1,
        "generated_at": db.now(),
    }


def build_project(pid, start=0, end=0):
    from core.analysis import ablation as ablation_mod
    from core.analysis import project_report
    pr = project_report.build(pid, start=start, end=end)
    if not pr:
        return None
    if not int((pr.get("totals") or {}).get("experiments") or 0):
        # 项目里还没有实验：空状态
        return {
            "kind": "project", "id": int(pid),
            "title": _clean_title((pr.get("project") or {}).get("name") or ""),
            "subtitle": "", "slides": [], "exit_url": "/project/%s" % int(pid),
            "offline_name": "present-project-%s.html" % int(pid),
            "pptx_name": "present-project-%s.pptx" % int(pid),
            "template": "fixed", "template_version": 1,
            "generated_at": db.now(),
        }
    p = pr.get("project") or {}
    completed = pr.get("completed") or []
    prog = pr.get("in_progress") or []
    members = _members(pid)
    proj_title = _clean_title(p.get("name") or "")
    totals = pr.get("totals") or {}
    foot = ('<a href="/project/%s">打开项目</a> · <a href="/api/projects/%s/report.html" '
            'target="_blank" rel="noopener">查看阶段报告</a>' % (int(pid), int(pid)))
    slides = []
    project_cover_blocks = [
        {"type": "text", "text": p.get("description") or "（项目还没有填写目标说明）"},
        {"type": "bullets", "items": [
            "范围：%s" % ((pr.get("period") or {}).get("text") or "全部时间"),
            "成员：%s" % ("、".join(members) if members else "—"),
        ]},
        {"type": "metrics", "items": [
            {"label": "实验总数", "value": str(totals.get("experiments", 0)),
             "sub": "已完成 + 进行中"},
            {"label": "已完成", "value": str(len(completed)),
             "sub": "已有完成运行"},
            {"label": "进行中", "value": str(len(prog)),
             "sub": "尚未完成"},
        ]},
    ]
    slides.append(_slide("cover", proj_title, project_cover_blocks,
                         kicker="组会汇报 · 项目", foot=foot))

    proj_blocks = [
        {"type": "text", "text": p.get("description") or "—"},
        {"type": "bullets", "items": [
            "%s（#%s）" % (x.get("title") or "", x.get("id")) for x in (completed + prog)[:8]
        ] + ["暂无实验"] if not (completed or prog) else []},
    ]
    slides.append(_slide("question", "研究问题与假设", proj_blocks, kicker="01 · 问题",
                         empty=not (completed or prog or p.get("description"))))

    overview_rows = [[
        x.get("title") or "", "#%s" % x.get("id"), _status_label(x.get("status") or ""),
        x.get("runs_total", 0), x.get("runs_finished", 0), _fmt_num(x.get("cost"), 2)
    ] for x in (completed + prog)[:10]]
    slides.append(_slide("scheme", "数据与方案", [
        {"type": "table", "headers": ["实验", "编号", "状态", "运行数", "完成", "花费"],
         "rows": overview_rows or [["暂无实验", "—", "—", "—", "—", "—"]]},
    ], kicker="02 · 方案", empty=not overview_rows))

    result_rows = [[
        x.get("title") or "", "#%s" % x.get("id"),
        _metric_label(x.get("primary_metric") or "—"),
        _fmt_num(x.get("primary_value")), _fmt_num(x.get("control_value")),
        "%s/%s" % (x.get("criteria_hit", 0), x.get("criteria_total", 0)),
        _fmt_num(x.get("cost"), 2)
    ] for x in completed[:10]]
    slides.append(_slide("results", "主结果", [
        {"type": "table", "headers": ["实验", "编号", "主指标", "实测", "对照", "判据", "花费"],
         "rows": result_rows or [["暂无已完成实验", "—", "—", "—", "—", "—", "—"]]},
    ], kicker="03 · 结果", empty=not result_rows))

    abl_tables = []
    for x in completed[:5]:
        try:
            abl_tables += ablation_mod.report_section(int(x["id"]), limit=2)
        except Exception:
            pass
    if abl_tables:
        cmp_blocks = []
        for t in abl_tables[:2]:
            cmp_blocks += _ablation_blocks([t])
        slides.append(_slide("compare", "对比 / 消融", cmp_blocks, kicker="04 · 消融"))
    else:
        cmp_rows = [[
            x.get("title") or "", "#%s" % x.get("id"),
            _metric_label(x.get("primary_metric") or "—"),
            _fmt_num(x.get("primary_value")), _fmt_num(x.get("control_value")),
            _fmt_num(x.get("cost"), 2)
        ] for x in completed[:8]]
        slides.append(_slide("compare", "对比 / 消融", [
            {"type": "table", "headers": ["实验", "编号", "主指标", "实测", "对照", "花费"],
             "rows": cmp_rows or [["暂无已完成实验可对比", "—", "—", "—", "—", "—"]]},
            {"type": "note", "text": "暂无消融表，使用跨实验对比（主指标实测 / 对照）。"},
        ], kicker="04 · 对比", empty=not cmp_rows))

    concl = pr.get("conclusions") or []
    concl_blocks = ([{"type": "bullets", "items": [
        "%s（实验 #%s，%s）" % (c.get("title") or "", c.get("source_experiment_id") or "—",
                             _status_label(c.get("verify_status") or "unverified")) for c in concl[:8]
    ]}] if concl else [{"type": "note", "text": "暂无结论卡；本演示不替实验生成结论"}])
    slides.append(_slide("conclusions", "结论与证据", concl_blocks,
                         kicker="05 · 结论", empty=not concl))

    next_items = []
    try:
        for t in db.q("SELECT title, status, due_at FROM project_tasks WHERE project_id=? "
                      "AND status<>'done' ORDER BY CASE WHEN COALESCE(due_at,0)>0 THEN 0 ELSE 1 END, "
                      "due_at LIMIT 6", (int(pid),)):
            next_items.append("未决任务：%s" % (t.get("title") or ""))
    except Exception:
        pass
    for x in prog[:4]:
        for miss in (x.get("missing") or [])[:2]:
            next_items.append("%s 待补：%s" % (x.get("title") or "", miss))
    slides.append(_slide("next", "下一步与风险",
                         [{"type": "bullets", "items": next_items}] if next_items
                         else [{"type": "note", "text": "暂无未决任务或风险记录"}],
                         kicker="06 · 下一步", empty=not next_items))

    en = pr.get("energy") or {}
    app_blocks = []
    if en.get("experiments"):
        tot = en.get("totals") or {}
        kwh = float(en.get("kwh") or 0)
        app_blocks.append({"type": "bullets", "items": [
            "GPU：%s GPU·小时" % _fmt_num(tot.get("gpu_hours")),
            "能耗：%s" % ("%s kWh（%s，按采样积分）" % (
                _fmt_num(kwh), en.get("primary_basis") or "—") if kwh > 0 else "—（无功耗采样）"),
            "碳排：%s" % ("约 %s kgCO₂e" % _fmt_num(en.get("carbon_kg"))
                        if en.get("carbon_kg") is not None else "未配置排放因子，只显示 kWh"),
            "边界：%s" % (en.get("boundary") or "仅 GPU 功耗采样"),
        ]})
    if app_blocks:
        slides.append(_slide("appendix", "附录：算力与能耗", app_blocks, kicker="附录"))
    return {
        "kind": "project", "id": int(pid), "title": proj_title,
        "subtitle": (p.get("description") or "")[:200],
        "slides": slides,
        "exit_url": "/project/%s" % int(pid),
        "offline_name": "present-project-%s.html" % int(pid),
        "pptx_name": "present-project-%s.pptx" % int(pid),
        "template": "fixed", "template_version": 1,
        "generated_at": db.now(),
    }


def _count_slides(data):
    return len((data or {}).get("slides") or [])


# -------------------- 离线单文件 HTML --------------------

PRESENT_CSS = """
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:#ECEEF1;color:#1D2733;
 font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
.p-deck{height:100vh;width:100vw;display:flex;flex-direction:column;overflow:hidden;transition:width .18s ease}
body.p-ai-open .p-deck{width:calc(100vw - 360px)}
.slide{display:none;flex:1;overflow:auto;padding:44px 6vw 96px;background:#FFFFFF;border-bottom:1px solid #D5DBE1}
.slide.active{display:flex;flex-direction:column;gap:14px}
.s-eyebrow{font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:#2F6FA3;font-weight:700}
.s-stage{position:relative;display:flex;flex-direction:column;flex:1;min-height:0}
.s-content{display:flex;flex-direction:column;gap:14px;flex:1;min-height:0}
.s-title{font-size:clamp(24px,3.2vw,40px);line-height:1.25;margin:0;font-family:"Songti SC","SimSun",serif}
.p-text{font-size:clamp(14px,1.4vw,19px);line-height:1.75;margin:0;max-width:68ch;white-space:pre-wrap}
.p-list{font-size:clamp(14px,1.35vw,18px);line-height:1.85;margin:0;padding-left:1.3em;max-width:72ch}
.p-note{font-size:13px;color:#5B6774;margin:0;white-space:pre-wrap}
.p-muted{color:#687684}
.p-table-wrap{overflow:auto;max-width:100%}
.p-table{border-collapse:collapse;width:100%;font-size:clamp(12px,1.05vw,14px);background:#fff}
.p-table th{border-top:1.5px solid #1D2733;border-bottom:1px solid #1D2733;text-align:left;padding:6px 9px;background:#fff}
.p-table td{border-bottom:1px solid #E8ECF0;padding:5px 9px;vertical-align:top}
.p-figure{max-width:820px;width:100%}
.p-figure-empty{border:1px dashed #D5DBE1;border-radius:8px;padding:26px;text-align:center;color:#5B6774;font-size:13px;background:#fff}
.p-svg{width:100%;height:auto;display:block}
.p-axis{font-size:12.5px;fill:#5B6774}.p-axis-title{font-size:12px;fill:#5B6774}
.s-foot{margin-top:auto;padding-top:12px;font-size:12.5px;color:#5B6774;display:flex;gap:14px;flex-wrap:wrap}
.s-foot a{color:#2F6FA3}
.s-empty{display:inline-block;font-size:12px;padding:1px 8px;border:1px solid #E8D5AE;background:#FBF4E6;color:#8A6420;border-radius:999px}
/* 可编辑内容：固定模板不变，字段就地编辑 */
.s-content [contenteditable="true"]{outline:none;border-radius:4px;transition:background .12s ease,box-shadow .12s ease}
.s-content [contenteditable="true"]:hover{background:rgba(47,111,163,.055);box-shadow:0 0 0 1px rgba(47,111,163,.18)}
.s-content [contenteditable="true"]:focus{background:#fff;box-shadow:0 0 0 2px rgba(47,111,163,.32)}
.s-title[contenteditable="true"],.p-text[contenteditable="true"],.p-note[contenteditable="true"],.p-li-text[contenteditable="true"]{white-space:pre-wrap}
[contenteditable="true"]:empty:before{content:attr(data-placeholder);color:#8D9AA6;font-weight:400;font-style:normal;pointer-events:none}
.p-bullets-wrap{display:flex;flex-direction:column;align-items:flex-start;gap:6px;max-width:72ch}
.p-bullets-wrap .p-list{max-width:100%;width:100%}
.p-list li{margin:0 0 3px}
.p-li-text{display:inline;padding:1px 2px;min-width:18px;white-space:pre-wrap}
.p-item-del{font:inherit;font-size:12px;line-height:1;margin-left:6px;padding:2px 5px;border:1px solid transparent;background:transparent;color:#7E8B98;border-radius:4px;cursor:pointer;vertical-align:middle;visibility:hidden}
.p-list li:hover .p-item-del,.p-list li:focus-within .p-item-del{visibility:visible}
.p-item-del:hover{color:#A12A1F;border-color:#F0C9C2;background:#FDF2F0}
.p-add{font:inherit;font-size:12.5px;padding:3px 9px;border:1px dashed #C2CBD3;border-radius:6px;background:#fff;color:#2F6FA3;cursor:pointer}
.p-add:hover{border-color:#2F6FA3;background:#F0F5FA}
.p-table td[contenteditable="true"]{min-width:34px}
body.p-preview .p-add,body.p-preview .p-item-del{display:none!important}
body.p-preview .s-content [contenteditable]{cursor:default}
/* 用户插入的文本框 / 图片 */
.p-extra{position:absolute;z-index:3;box-sizing:border-box;border:1px solid transparent;border-radius:4px}
.p-extra-text{width:100%;height:100%;overflow:auto;padding:5px 8px;font-size:16px;line-height:1.55;
 white-space:pre-wrap;word-break:break-word;outline:none;border-radius:4px}
.p-extra-text[contenteditable="true"]:hover{background:rgba(47,111,163,.055);box-shadow:0 0 0 1px rgba(47,111,163,.18)}
.p-extra-text[contenteditable="true"]:focus{background:#fff;box-shadow:0 0 0 2px rgba(47,111,163,.32)}
.p-extra-image img{width:100%;height:100%;object-fit:contain;display:block;border-radius:4px;user-select:none;-webkit-user-drag:none}
body.p-edit:not(.p-preview) .p-extra{outline:2px dashed #2F6FA3;outline-offset:3px}
body.p-edit:not(.p-preview) .p-extra-textbox{background:rgba(255,255,255,.86)}
body.p-edit:not(.p-preview) .p-extra:hover,body.p-edit:not(.p-preview) .p-extra:focus-within{
 outline:2px solid #2F6FA3;box-shadow:0 4px 16px rgba(47,111,163,.14);background:rgba(255,255,255,.9)}
body.p-edit:not(.p-preview) .p-extra.p-anim-selected,
body.p-edit:not(.p-preview) [data-anim-target].p-anim-selected{
 outline:3px solid #D97706;outline-offset:4px;border-radius:4px;box-shadow:0 0 0 4px rgba(217,119,6,.13)}
.p-extra-bar{position:absolute;left:-2px;top:-34px;display:flex;gap:4px;z-index:7;white-space:nowrap}
.p-extra-move,.p-extra-del,.p-extra-replace{font:inherit;font-size:12.5px;font-weight:600;height:26px;padding:0 9px;
 border-radius:6px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:3px;
 box-shadow:0 2px 8px rgba(0,0,0,.16);line-height:1}
.p-extra-move{background:#2F6FA3;color:#fff;border:1px solid #2F6FA3;cursor:move;touch-action:none}
.p-extra-move:hover{background:#245A86}
.p-extra-del{background:#fff;color:#A12A1F;border:1px solid #E7B6AE}
.p-extra-replace{background:#fff;color:#2F6FA3;border:1px solid #9BC0DC}
.p-extra-replace:hover{background:#F0F5FA;border-color:#2F6FA3}
.p-extra-del:hover{background:#FDF2F0;border-color:#D9776B}
.p-extra-resize{position:absolute;right:-10px;bottom:-10px;width:26px;height:26px;background:#2F6FA3;
 color:#fff;border:2px solid #fff;border-radius:6px;cursor:nwse-resize;touch-action:none;z-index:7;
 box-shadow:0 2px 8px rgba(0,0,0,.22);display:flex;align-items:center;justify-content:center;
 font:700 15px/1 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif}
.p-extra-resize:hover{background:#245A86}
body.p-preview .p-extra-bar,body.p-preview .p-extra-resize{display:none!important}
body.p-preview .p-extra{outline:none!important;box-shadow:none!important;background:transparent!important}
body.p-preview .p-extra *{cursor:default}
/* 页面入场动画 */
@keyframes pAnimFade{from{opacity:0}to{opacity:1}}
@keyframes pAnimUp{from{opacity:0;transform:translateY(20px)}to{opacity:1;transform:translateY(0)}}
@keyframes pAnimLeft{from{opacity:0;transform:translateX(-30px)}to{opacity:1;transform:translateX(0)}}
@keyframes pAnimRight{from{opacity:0;transform:translateX(30px)}to{opacity:1;transform:translateX(0)}}
@keyframes pAnimZoom{from{opacity:0;transform:scale(.92)}to{opacity:1;transform:scale(1)}}
@keyframes pAnimWipe{from{clip-path:inset(0 100% 0 0)}to{clip-path:inset(0 0 0 0)}}
.slide.p-anim-play[data-anim] .s-content > *,
.slide.p-anim-play[data-anim] .p-extra{animation-duration:.5s;animation-timing-function:ease;
 animation-fill-mode:both;animation-delay:calc(var(--p-i,0) * 85ms)}
.slide.p-anim-play[data-anim="fade"] .s-content > *,
.slide.p-anim-play[data-anim="fade"] .p-extra{animation-name:pAnimFade}
.slide.p-anim-play[data-anim="up"] .s-content > *,
.slide.p-anim-play[data-anim="up"] .p-extra{animation-name:pAnimUp}
.slide.p-anim-play[data-anim="left"] .s-content > *,
.slide.p-anim-play[data-anim="left"] .p-extra{animation-name:pAnimLeft}
.slide.p-anim-play[data-anim="right"] .s-content > *,
.slide.p-anim-play[data-anim="right"] .p-extra{animation-name:pAnimRight}
.slide.p-anim-play[data-anim="zoom"] .s-content > *,
.slide.p-anim-play[data-anim="zoom"] .p-extra{animation-name:pAnimZoom}
.slide.p-anim-play[data-anim="wipe"] .s-content > *,
.slide.p-anim-play[data-anim="wipe"] .p-extra{animation-name:pAnimWipe}
/* WYSIWYG 富文本格式工具栏 */
.p-fmtbar{display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:7px 14px;background:#fff;
 border-bottom:1px solid #D5DBE1;flex-shrink:0;position:relative;z-index:6;font-size:12px;min-height:44px}
.p-fmtbar select{font:inherit;font-size:12px;height:28px;border:1px solid #D5DBE1;border-radius:6px;
 background:#fff;padding:0 6px;color:#1D2733;max-width:142px;cursor:pointer}
.p-fmtbar select:focus{outline:none;border-color:#2F6FA3;box-shadow:0 0 0 2px rgba(47,111,163,.16)}
.p-fmtbar input[type=number]{font:inherit;font-size:12px;height:28px;width:64px;border:1px solid #D5DBE1;
 border-radius:6px;background:#fff;padding:0 6px;color:#1D2733}
.p-fmtbar input[type=number]:focus{outline:none;border-color:#2F6FA3;box-shadow:0 0 0 2px rgba(47,111,163,.16)}
.p-fmtbar select.p-fmt-anim{max-width:112px}
.p-fmt-btn{font:inherit;font-size:12px;min-width:28px;height:28px;padding:0 7px;border:1px solid #D5DBE1;
 border-radius:6px;background:#fff;color:#1D2733;cursor:pointer;display:inline-flex;align-items:center;
 justify-content:center;line-height:1}
.p-fmt-btn:hover{background:#F1F4F7;border-color:#C2CBD3}
.p-fmt-btn.on{background:#E8F1F8;border-color:#9BC0DC;color:#2F6FA3}
.p-fmt-sep{width:1px;height:20px;background:#E2E7EC;margin:0 2px;flex-shrink:0}
.p-fmt-color{position:relative;display:inline-flex;align-items:center;gap:4px;height:28px;padding:0 7px;
 border:1px solid #D5DBE1;border-radius:6px;background:#fff;cursor:pointer;font-size:12px;color:#1D2733;overflow:hidden}
.p-fmt-color:hover{background:#F1F4F7;border-color:#C2CBD3}
.p-fmt-color input[type=color]{position:absolute;inset:0;opacity:0;cursor:pointer;width:100%;height:100%;padding:0;border:0}
.p-fmt-color .sw{display:inline-block;width:12px;height:12px;border-radius:2px;border:1px solid rgba(0,0,0,.18);background:#1D2733;vertical-align:middle}
.p-fmt-color .sw.hl{background:#FFF3A3}
body.p-preview .p-fmtbar{display:none}
/* 底部工具条与保存状态 */
.p-bar{position:fixed;left:0;right:0;bottom:0;display:flex;flex-wrap:wrap;gap:8px;align-items:center;
 padding:7px 14px;background:#FFFFFF;border-top:1px solid #D5DBE1;z-index:20;font-size:12px;transition:right .18s ease}
body.p-ai-open .p-bar{right:360px}
.p-bar .grow{flex:1}
.p-bar button,.p-bar a.p-link{font:inherit;font-size:12px;padding:5px 10px;border:1px solid #D5DBE1;background:#fff;cursor:pointer;border-radius:6px;color:#1D2733;text-decoration:none}
.p-bar button.primary{background:#2F6FA3;color:#fff;border-color:#2F6FA3}
.p-bar button.on{background:#E8F1F8;border-color:#9BC0DC;color:#2F6FA3}
.p-bar .p-missing{font-size:12px;color:#687684}
.p-export{position:relative;display:inline-flex}
.p-export-btn{font:inherit;font-size:12px;padding:5px 11px;border:1px solid #D5DBE1;background:#fff;cursor:pointer;border-radius:6px;color:#1D2733}
.p-export-btn:hover{background:#F1F4F7;border-color:#C2CBD3}
.p-export-btn.on{background:#E8F1F8;border-color:#9BC0DC;color:#2F6FA3}
.p-export-menu{position:absolute;right:0;bottom:calc(100% + 8px);min-width:236px;background:#fff;border:1px solid #D5DBE1;
 border-radius:10px;box-shadow:0 10px 30px rgba(0,0,0,.14);padding:6px;z-index:45;display:flex;flex-direction:column;gap:2px}
.p-export-menu[hidden]{display:none!important}
.p-export-item{display:flex;flex-direction:column;align-items:flex-start;gap:2px;width:100%;text-align:left;
 font:inherit;font-size:12.5px;padding:8px 10px;border:0;border-radius:7px;background:transparent;color:#1D2733;
 text-decoration:none;cursor:pointer;box-sizing:border-box;line-height:1.35}
.p-export-item:hover,.p-export-item:focus-visible{background:#F0F5FA;color:#2F6FA3;outline:none}
.p-export-item span{font-size:12px;color:#687684;font-weight:400}
.p-export-item:disabled,.p-export-item.p-export-disabled{color:#8D9AA6;cursor:not-allowed;background:transparent}
.p-export-item:disabled span,.p-export-item.p-export-disabled span{color:#8D9AA6}
.p-save{font:inherit;font-size:12.5px;min-width:58px;padding:4px 8px!important;border:1px solid #D5DBE1;border-radius:6px;background:#fff;color:#5B6774;cursor:pointer}
.p-save.dirty{color:#8A6420;border-color:#E8D5AE;background:#FBF4E6}
.p-save.error{color:#A12A1F;border-color:#F0C9C2;background:#FDF2F0}
.p-empty{padding:60px 8vw;color:#5B6774;font-size:16px}
.p-dots{display:flex;gap:5px;align-items:center}
.p-dot{width:8px;height:8px;border-radius:50%;border:0;background:#C6CDD5;cursor:pointer;padding:0}
.p-dot.on{background:#2F6FA3;width:20px;border-radius:4px}
.p-help{position:fixed;right:16px;bottom:52px;background:#fff;border:1px solid #D5DBE1;border-radius:10px;
 padding:12px 16px;font-size:12px;line-height:1.9;box-shadow:0 10px 30px rgba(0,0,0,.12);z-index:30;display:none}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.p-help.on{display:block}
.p-help kbd{border:1px solid #D5DBE1;border-bottom-width:2px;border-radius:4px;padding:0 5px;background:#F7F9FB;font-size:12px}
.p-notes{position:fixed;right:16px;bottom:52px;width:min(360px,86vw);background:#fff;border:1px solid #D5DBE1;
 border-radius:10px;padding:10px;z-index:30;display:none;box-shadow:0 10px 30px rgba(0,0,0,.12)}
.p-notes.on{display:block}
.p-notes textarea{width:100%;height:130px;resize:vertical;font:12px/1.6 inherit;border:1px solid #D5DBE1;border-radius:6px;padding:8px}
.p-notes .hint{font-size:12px;color:#5B6774;margin:0 0 6px}
body.p-ai-open .p-help,body.p-ai-open .p-notes{right:376px}
.p-progress{position:fixed;left:0;top:0;height:3px;background:#2F6FA3;z-index:40;transition:width .15s ease}
/* AI 侧边栏 */
.p-ai{position:fixed;top:0;right:0;bottom:0;width:360px;background:#FFFFFF;border-left:1px solid #D5DBE1;
 z-index:35;display:none;flex-direction:column;min-height:0}
body.p-ai-open .p-ai{display:flex}
.p-ai-head{display:flex;align-items:center;gap:8px;padding:8px 12px;border-bottom:1px solid #E2E7EC;flex-shrink:0}
.p-ai-tabs{display:flex;align-items:center;gap:4px;flex:1;min-width:0}
.p-ai-tab{font:inherit;font-size:12.5px;padding:6px 11px;border:1px solid transparent;border-bottom:2px solid transparent;
 background:transparent;color:#5B6774;cursor:pointer;border-radius:6px 6px 0 0;white-space:nowrap}
.p-ai-tab:hover{color:#1D2733;background:#F1F4F7}
.p-ai-tab.on{color:#2F6FA3;font-weight:700;border-bottom-color:#2F6FA3;background:#F0F5FA}
.p-ai-pane{display:flex;flex-direction:column;flex:1;min-height:0}
.p-ai-pane[hidden]{display:none!important}
.p-ai-context{display:flex;align-items:center;gap:7px;padding:9px 14px;border-bottom:1px solid #E2E7EC;
 font-size:12.5px;color:#5B6774;flex-shrink:0}
.p-ai-context .p-ai-sub{margin-top:0;flex:1;min-width:0}
.p-ai-title{font-size:14px;font-weight:700;display:flex;align-items:center;gap:7px}
.p-ai-badge{font-size:12.5px;font-weight:600;padding:1px 6px;border-radius:999px;background:#E8F1F8;color:#2F6FA3;border:1px solid #C4D9EA}
.p-ai-sub{font-size:12.5px;color:#5B6774;margin-top:3px;line-height:1.5;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.p-ai-icon{font:inherit;font-size:16px;line-height:1;width:26px;height:26px;border:1px solid transparent;border-radius:6px;background:transparent;color:#5B6774;cursor:pointer;flex-shrink:0}
.p-ai-icon:hover{background:#ECEEF1;border-color:#D5DBE1}
.p-ai-tools{display:flex;align-items:center;gap:6px;padding:8px 14px;border-bottom:1px solid #E2E7EC;background:#fff;font-size:12px;color:#5B6774;flex-shrink:0}
.p-ai-tools button{font:inherit;font-size:12px;padding:3px 8px;border:1px solid #D5DBE1;border-radius:6px;background:#fff;color:#5B6774;cursor:pointer}
.p-ai-tools button:hover{border-color:#C2CBD3;color:#1D2733}
.p-ai-tools .grow{flex:1}
.p-ai-tools .p-ai-reset{color:#8E231A;border-color:#F0C9C2}
.p-ai-tools .p-ai-reset:hover{background:#FDF2F0}
.p-ai-msgs{flex:1;overflow:auto;padding:14px;display:flex;flex-direction:column;gap:10px;min-height:120px}
.p-ai-empty{font-size:12.5px;line-height:1.7;color:#5B6774;background:#fff;border:1px solid #E2E7EC;border-radius:8px;padding:10px 12px}
.p-ai-empty b{color:#1D2733}
.p-ai-chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.p-ai-chip{font:inherit;font-size:12.5px;padding:4px 9px;border:1px solid #D5DBE1;border-radius:999px;background:#fff;cursor:pointer;color:#2F6FA3}
.p-ai-chip:hover{background:#F0F5FA;border-color:#2F6FA3}
.p-ai-msg{font-size:12.5px;line-height:1.65;padding:8px 10px;border-radius:9px;white-space:pre-wrap;word-break:break-word;max-width:94%}
.p-ai-msg.user{align-self:flex-end;background:#2F6FA3;color:#fff;border-bottom-right-radius:2px}
.p-ai-msg.assistant{align-self:flex-start;background:#fff;border:1px solid #E2E7EC;border-bottom-left-radius:2px}
.p-ai-msg.error{align-self:flex-start;background:#FDF2F0;border:1px solid #F0C9C2;color:#8E231A}
.p-ai-msg.typing{color:#687684;font-style:italic}
.p-ai-warn{font-size:12.5px;line-height:1.6;background:#FBF4E6;border:1px solid #E8D5AE;color:#8A6420;border-radius:8px;padding:8px 10px;margin-bottom:8px}
.p-ai-warn a{color:#2F6FA3}
.p-ai-proposal{margin:0 14px 10px;background:#fff;border:1px solid #C4D9EA;border-radius:10px;padding:10px;max-height:42vh;overflow:auto;box-shadow:0 4px 14px rgba(47,111,163,.06);flex-shrink:0}
.p-ai-proposal[hidden]{display:none}
.p-ai-proposal-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px}
.p-ai-proposal-head b{font-size:12px;color:#2F6FA3}
.p-ai-proposal-head button{font:inherit;font-size:12px;padding:2px 7px;border:1px solid #D5DBE1;border-radius:5px;background:#fff;cursor:pointer;color:#5B6774}
.p-ai-preview{border:1px solid #E8ECF0;border-radius:8px;background:#FFFFFF;padding:10px;overflow:auto;max-height:24vh;display:flex;flex-direction:column;gap:7px}
.p-ai-preview .s-empty{display:none}
.p-ai-preview .s-content{display:flex;flex-direction:column;gap:7px}
.p-ai-preview .s-title{font-size:16px;line-height:1.35}
.p-ai-preview .p-text,.p-ai-preview .p-list{font-size:12.5px;line-height:1.55;max-width:none}
.p-ai-preview .p-note{font-size:12px}
.p-ai-preview .p-list{padding-left:1.15em;margin:0}
.p-ai-preview .p-table{font-size:12px}
.p-ai-preview .p-table th,.p-ai-preview .p-table td{padding:3px 5px}
.p-ai-preview .p-figure{max-width:100%}
.p-ai-preview .p-figure-empty{padding:10px;font-size:12px}
.p-ai-proposal-actions{display:flex;align-items:center;gap:8px;margin-top:8px;flex-wrap:wrap}
.p-ai-apply{font:inherit;font-size:12px;padding:5px 12px;border-radius:6px;border:1px solid #2F6FA3;background:#2F6FA3;color:#fff;cursor:pointer}
.p-ai-apply:hover{background:#245A86}
.p-ai-hint{font-size:12px;color:#687684}
.p-ai-form{display:flex;flex-direction:column;gap:7px;padding:10px 14px 8px;border-top:1px solid #E2E7EC;background:#fff;flex-shrink:0}
.p-ai-form textarea{width:100%;min-height:62px;max-height:150px;resize:vertical;font:12.5px/1.55 inherit;border:1px solid #D5DBE1;border-radius:8px;padding:8px 10px;color:#1D2733;background:#FFFFFF}
.p-ai-form textarea:focus{outline:none;border-color:#2F6FA3;background:#fff;box-shadow:0 0 0 2px rgba(47,111,163,.16)}
.p-ai-form .row{display:flex;align-items:center;justify-content:space-between;gap:8px}
.p-ai-form .hint{font-size:12px;color:#687684}
.p-ai-send{font:inherit;font-size:12px;padding:6px 14px;border-radius:6px;border:1px solid #2F6FA3;background:#2F6FA3;color:#fff;cursor:pointer}
.p-ai-send[disabled]{opacity:.5;cursor:default}
.p-ai-foot{font-size:12px;color:#687684;line-height:1.5;padding:0 14px 10px;background:#fff;flex-shrink:0}
/* 动画窗格 */
.p-anim-top{display:flex;align-items:center;gap:7px;padding:10px 14px;border-bottom:1px solid #E2E7EC;
 flex-shrink:0;flex-wrap:wrap}
.p-anim-count{font-size:12.5px;color:#5B6774;flex:1;min-width:80px}
.p-anim-btn{font:inherit;font-size:12.5px;padding:5px 10px;border:1px solid #D5DBE1;border-radius:6px;
 background:#fff;color:#1D2733;cursor:pointer;white-space:nowrap}
.p-anim-btn:hover{background:#F1F4F7;border-color:#C2CBD3}
.p-anim-btn.primary{background:#2F6FA3;border-color:#2F6FA3;color:#fff}
.p-anim-btn.primary:hover{background:#245A86}
.p-anim-btn.danger{color:#8E231A;border-color:#F0C9C2}
.p-anim-btn.danger:hover{background:#FDF2F0}
.p-anim-btn[disabled]{opacity:.45;cursor:default}
.p-anim-hint{font-size:12.5px;line-height:1.65;color:#8A6420;padding:9px 14px;background:#FBF4E6;
 border-bottom:1px solid #E8D5AE;flex-shrink:0}
.p-anim-hint.sel{background:#E8F1F8;border-color:#C4D9EA;color:#2F6FA3}
.p-anim-list{flex:1;overflow:auto;padding:10px 12px;display:flex;flex-direction:column;gap:7px;min-height:120px}
.p-anim-empty{font-size:12px;color:#5B6774;border:1px dashed #D5DBE1;border-radius:8px;padding:14px;
 line-height:1.7;text-align:center;background:#fff}
.p-anim-legacy{font-size:12px;line-height:1.6;color:#8A6420;background:#FBF4E6;border:1px solid #E8D5AE;
 border-radius:8px;padding:8px 10px}
.p-anim-row{display:flex;align-items:center;gap:8px;padding:8px 9px;border:1px solid #E2E7EC;
 border-radius:8px;background:#fff;cursor:pointer}
.p-anim-row:hover{border-color:#C2CBD3}
.p-anim-row.sel{border-color:#2F6FA3;box-shadow:0 0 0 2px rgba(47,111,163,.16);background:#F6FAFD}
.p-anim-order{width:20px;height:20px;border-radius:50%;background:#2F6FA3;color:#fff;font-size:12px;
 display:flex;align-items:center;justify-content:center;flex-shrink:0;font-weight:700}
.p-anim-row-main{flex:1;min-width:0}
.p-anim-row-title{font-size:12px;color:#1D2733;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.p-anim-row-sub{font-size:12px;color:#687684;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.p-anim-row-actions{display:flex;gap:3px;flex-shrink:0}
.p-anim-mini{font:inherit;font-size:12px;line-height:1;width:22px;height:22px;padding:0;border:1px solid #D5DBE1;
 border-radius:5px;background:#fff;color:#5B6774;cursor:pointer}
.p-anim-mini:hover{background:#F1F4F7;color:#1D2733}
.p-anim-mini[disabled]{opacity:.35;cursor:default}
.p-anim-edit{border-top:1px solid #E2E7EC;background:#fff;padding:10px 14px;display:flex;
 flex-direction:column;gap:8px;flex-shrink:0}
.p-anim-edit[hidden]{display:none!important}
.p-anim-edit-title{font-size:12.5px;font-weight:700;color:#1D2733}
.p-anim-field{display:flex;align-items:center;gap:8px;font-size:12.5px;color:#5B6774}
.p-anim-field label{width:38px;flex-shrink:0}
.p-anim-field select,.p-anim-field input{font:inherit;font-size:12.5px;height:28px;border:1px solid #D5DBE1;
 border-radius:6px;background:#fff;padding:0 6px;color:#1D2733;flex:1;min-width:0}
.p-anim-field input[type=number]{max-width:76px;flex:0 0 76px}
.p-anim-field .p-anim-btn{margin-left:auto}
.p-anim-foot{font-size:12px;color:#687684;line-height:1.5;padding:8px 14px 10px;
 border-top:1px solid #E2E7EC;background:#fff;flex-shrink:0}
@media (max-width: 600px){
 .slide{padding-left:24px;padding-right:24px;padding-bottom:132px}
 .p-fmtbar{flex-wrap:nowrap;overflow-x:auto;padding-bottom:8px}
 .p-fmtbar>*{flex-shrink:0}
}
@media (max-width: 920px){
 body.p-ai-open .p-deck{width:100vw}
 body.p-ai-open .p-bar{right:0}
 body.p-ai-open .p-help,body.p-ai-open .p-notes{right:16px}
 .p-ai{width:min(360px,94vw);box-shadow:-14px 0 40px rgba(0,0,0,.18)}
}
@media (prefers-reduced-motion: reduce){*{transition:none !important;animation:none !important;scroll-behavior:auto !important}}
@media print{
 body{background:#fff}
 .p-deck,body.p-ai-open .p-deck{height:auto;overflow:visible;display:block;width:auto}
 .p-bar,.p-help,.p-notes,.p-progress,.p-ai,.p-fmtbar,.p-add,.p-item-del,.p-extra-bar,.p-extra-resize{display:none !important}
 .slide .s-content > *,.slide .p-extra{animation:none !important;opacity:1 !important;transform:none !important;clip-path:none !important}
 .p-extra{outline:none !important;box-shadow:none !important;background:transparent !important}
 .slide{display:flex !important;height:100vh;min-height:100vh;page-break-after:always;break-after:page;
  border:0;padding:28px 8vw;overflow:hidden}
 .slide:last-child{page-break-after:auto}
 .s-foot{margin-top:auto}
 .s-content [contenteditable="true"]{background:transparent !important;box-shadow:none !important}
 [contenteditable="true"]:empty:before{content:none !important}
}
/* ===== 演示编辑页优化：工具栏 / 画布层次 / 侧栏 / 底部栏 / 可访问性 ===== */
#p-deck{container-type:inline-size;container-name:pdeck}
.s-paper{display:contents}
body.p-edit{background:#E8EAED}
body.p-edit .p-deck{background:#E8EAED}
body.p-edit .slide{background:transparent;border-bottom:0;padding:16px 24px 84px;overflow:auto;min-height:0}
body.p-edit .slide.active{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:0}
body.p-edit .s-paper{display:flex;flex-direction:column;gap:14px;flex:0 0 auto;
 width:min(100%,max(420px,calc((100vh - 165px) * 16 / 9)));aspect-ratio:16 / 9;overflow:auto;
 padding:34px 46px 26px;background:#FFFFFF;border:1px solid #CCD4DB;border-radius:12px;
 box-shadow:0 14px 34px rgba(20,32,46,.13),0 2px 4px rgba(20,32,46,.06);scrollbar-gutter:stable}
body.p-edit.p-preview .s-paper{width:min(100%,max(420px,calc((100vh - 110px) * 16 / 9)))}
/* 顶部格式栏：单行；提示按编辑区实际宽度显隐（容器查询） */
.p-fmtbar{background:#fff;border-bottom:1px solid #D2D8DE;box-shadow:0 1px 3px rgba(20,32,46,.05);
 flex-wrap:nowrap!important;overflow-x:auto;overflow-y:hidden;scrollbar-width:thin;
 padding:7px 12px;gap:4px;min-height:48px;font-size:12.5px}
.p-fmtbar>*{flex-shrink:0}
.p-fmtbar select{height:32px;font-size:12.5px;max-width:112px}
.p-fmtbar input[type=number]{height:32px;font-size:12.5px;width:60px}
.p-fmt-btn{min-width:32px;height:32px;padding:0 7px;font-size:12.5px}
.p-fmt-btn.p-fmt-icon{width:32px;padding:0;font-size:16px;color:#2C3946}
.p-fmt-sep{height:22px;margin:0 1px}
.p-fmt-color{height:32px;padding:0 7px;font-size:12.5px}
.p-fmt-color .sw{width:13px;height:13px}
.p-fmt-tip{display:inline-flex;align-items:center;margin-left:auto;padding-left:8px;
 font-size:12px;color:#687684;white-space:nowrap}
.p-fmt-tip[hidden]{display:none!important}
.p-fmtbar select:disabled,.p-fmtbar input[type=number]:disabled,.p-fmt-btn:disabled{
 opacity:.42;cursor:not-allowed;background:#F1F4F7;color:#7E8B98;border-color:#E2E7EC}
.p-fmt-btn:disabled:hover{background:#F1F4F7;border-color:#E2E7EC}
.p-fmt-color.disabled{opacity:.42;cursor:not-allowed;background:#F1F4F7;border-color:#E2E7EC}
.p-fmt-color.disabled:hover{background:#F1F4F7;border-color:#E2E7EC}
.p-fmt-color.disabled input[type=color]{cursor:not-allowed}
.p-fmtbar select:focus-visible,.p-fmtbar input:focus-visible,.p-fmt-btn:focus-visible,
.p-fmt-color:focus-within{outline:2px solid #2F6FA3;outline-offset:2px}
@container pdeck (max-width: 980px){
 .p-fmt-tip{display:none!important}
 .p-fmtbar{padding-left:8px;padding-right:8px;gap:3px}
 .p-fmtbar select{max-width:96px}
}
@container pdeck (max-width: 760px){
 .s-cover .p-list{grid-template-columns:1fr}
}
/* 画布封面：稀疏页均衡版式 + 关键指标卡 */
.s-cover .s-content{justify-content:center;gap:18px}
.s-cover .s-title{font-size:clamp(28px,3.8vw,46px);line-height:1.2}
.s-cover .p-text{order:1;font-size:clamp(16px,1.7vw,22px);line-height:1.65;color:#343F4B;max-width:62ch}
.s-cover .s-title{order:0}
.s-cover .s-empty{order:-1}
.s-cover .p-metrics{order:2}
.s-cover .p-bullets-wrap{order:3;max-width:76ch;width:100%}
.s-cover .p-list{order:3;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 24px;
 padding-left:0;list-style:none;max-width:76ch;font-size:clamp(13px,1.25vw,16px);line-height:1.65;color:#3B4652}
.s-cover .p-bullets-wrap .p-list{order:0}
.s-cover .p-bullets-wrap .p-add{order:1}
.s-cover .p-list li{position:relative;margin:0;padding-left:14px}
.s-cover .p-list li:before{content:"";position:absolute;left:0;top:.62em;width:6px;height:6px;
 border-radius:50%;background:#2F6FA3}
.p-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:2px 0;max-width:820px;width:100%}
.p-metric{background:#fff;border:1px solid #E2E7EC;border-top:3px solid #2F6FA3;border-radius:10px;
 padding:12px 14px;box-shadow:0 1px 2px rgba(20,32,46,.04);min-width:0}
.p-metric-label{font-size:12.5px;color:#5B6774;line-height:1.4}
.p-metric-value{font-size:clamp(22px,2.6vw,34px);font-weight:700;color:#1D2733;line-height:1.15;
 margin-top:3px;font-variant-numeric:tabular-nums}
.p-metric-sub{font-size:12px;color:#687684;margin-top:3px;line-height:1.4}
/* 底部工具条：清晰的层次、安静保存状态、更多菜单 */
.p-bar{background:#fff;border-top:1px solid #CCD4DB;box-shadow:0 -2px 10px rgba(20,32,46,.06);
 flex-wrap:nowrap!important;overflow:visible;padding:7px 12px;gap:7px;font-size:13px}
.p-bar>button,.p-bar>.p-export,.p-bar>.p-more,.p-bar>.p-toc-wrap,.p-bar>.p-save-wrap{flex-shrink:0}
.p-bar button,.p-bar a.p-link{font-size:13px;min-height:34px;padding:6px 12px;display:inline-flex;
 align-items:center;justify-content:center;gap:4px;white-space:nowrap}
.p-bar button:disabled{opacity:.4;cursor:not-allowed}
.p-bar button.primary{background:#2F6FA3;color:#fff;border-color:#2F6FA3;font-weight:600}
.p-bar button.primary:hover{background:#245A86;border-color:#245A86}
.p-counter{font-size:12.5px;color:#5B6774;min-width:46px;text-align:center;font-variant-numeric:tabular-nums}
.p-save-wrap{display:inline-flex;align-items:center}
.p-save{font:inherit;font-size:12.5px!important;min-height:34px;min-width:0!important;
 padding:4px 8px!important;border:0!important;border-radius:6px!important;background:transparent!important;
 color:#687684;cursor:default;display:inline-flex;align-items:center;gap:4px;white-space:nowrap;box-shadow:none}
.p-save.dirty{color:#8A6420!important;border:0!important;background:transparent!important}
.p-save.saving{color:#687684!important;border:0!important;background:transparent!important}
.p-save.error{color:#A12A1F!important;border:1px solid #F0C9C2!important;background:#FDF2F0!important;
 cursor:pointer;padding:4px 10px!important;font-weight:600}
.p-save.error:hover{background:#FBE6E3!important}
.p-dots{display:flex;gap:6px;align-items:center}
.p-bar .p-dot{width:9px;height:9px;min-height:0;padding:0;border:0;border-radius:50%;
 background:#C6CDD5;cursor:pointer;flex-shrink:0}
.p-bar .p-dot.on{background:#2F6FA3;width:22px;border-radius:5px}
.p-fmtbar .p-fmt-btn{flex-shrink:0}
.p-bar .p-dots-more{min-height:28px;padding:2px 9px;font-size:12px;border-radius:999px;border:1px solid #D5DBE1;background:#fff;color:#5B6774}
.p-toc-wrap{position:relative;display:inline-flex}
.p-toc-btn{max-width:220px}
.p-toc-current{display:inline-block;max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
 color:#687684;font-size:12px;margin-left:4px;font-weight:400}
.p-toc-menu{position:absolute;left:0;bottom:calc(100% + 8px);min-width:280px;max-width:min(380px,86vw);
 max-height:min(55vh,440px);overflow:auto;background:#fff;border:1px solid #D2D8DE;border-radius:10px;
 box-shadow:0 12px 30px rgba(0,0,0,.16);padding:6px;z-index:46;display:flex;flex-direction:column;gap:2px}
.p-toc-menu[hidden]{display:none!important}
.p-bar .p-toc-item{display:flex;align-items:baseline;gap:8px;width:100%;text-align:left;border:0;border-radius:7px;
 background:transparent;font:inherit;font-size:13px;line-height:1.4;padding:8px 10px;min-height:36px;
 cursor:pointer;color:#1D2733;justify-content:flex-start}
.p-bar .p-toc-item:hover{background:#F1F4F7}
.p-bar .p-toc-item.active{background:#E8F1F8;color:#2F6FA3;font-weight:600}
.p-toc-num{font-size:12px;color:#687684;min-width:22px;text-align:right;flex-shrink:0}
.p-bar .p-toc-item.active .p-toc-num{color:#2F6FA3}
.p-toc-title{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.p-toc-kicker{font-size:12px;color:#687684;flex-shrink:0;white-space:nowrap}
.p-more{position:relative;display:inline-flex}
.p-more-menu{position:absolute;right:0;bottom:calc(100% + 8px);min-width:250px;background:#fff;
 border:1px solid #D2D8DE;border-radius:10px;box-shadow:0 10px 30px rgba(0,0,0,.14);padding:6px;z-index:45;
 display:flex;flex-direction:column;gap:2px}
.p-more-menu[hidden]{display:none!important}
.p-bar .p-more-item{display:flex;flex-direction:column;align-items:flex-start;gap:2px;width:100%;text-align:left;
 font:inherit;font-size:13px;line-height:1.35;padding:8px 10px;min-height:0;border:0;border-radius:7px;
 background:transparent;color:#1D2733;justify-content:flex-start;cursor:pointer;box-sizing:border-box}
.p-bar .p-more-item:hover{background:#F0F5FA;color:#2F6FA3}
.p-bar .p-more-item span{font-size:12px;color:#687684;font-weight:400}
.p-more-sep{height:1px;background:#E8ECF0;margin:4px 2px}
.p-export-item{font-size:13px;padding:9px 11px}
.p-export-item span{font-size:12px}
/* 侧栏：更清晰的边界与字号；空态与输入区成组居中；数据范围说明 */
body.p-edit .p-ai{background:#F6F8FA;border-left:1px solid #CCD4DB;box-shadow:-6px 0 18px rgba(20,32,46,.06)}
.p-ai-head{background:#fff;border-bottom:1px solid #DCE2E7;padding:6px 10px}
.p-ai-tabs{gap:2px}
.p-ai-tab{font-size:13px;min-height:36px;padding:7px 12px}
.p-ai-icon{width:32px;height:36px;font-size:18px}
.p-ai-pane{background:#F6F8FA}
.p-ai-context{font-size:12.5px;padding:9px 14px;background:transparent;border-bottom:1px solid #E1E6EA}
.p-ai-badge{font-size:12px;padding:2px 7px}
.p-ai-sub{font-size:12.5px}
.p-ai-msgs{background:transparent;padding:14px}
.p-ai-empty{font-size:13px;line-height:1.7}
.p-ai-empty-desc{font-size:13px;line-height:1.65;color:#5B6774;margin:4px 0 10px}
.p-ai-empty-tip{font-size:12px;color:#687684;margin-top:8px}
.p-ai-chips{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin-top:10px}
.p-ai-chip{font-size:12.5px;min-height:32px;padding:6px 10px;display:inline-flex;align-items:center;justify-content:center}
.p-ai-msg{font-size:13px;line-height:1.65;padding:9px 11px}
.p-ai-warn{font-size:12.5px}
.p-ai-proposal{background:#fff}
.p-ai-proposal-head b{font-size:13px}
.p-ai-proposal-head button{font-size:12px;min-height:30px;padding:3px 9px}
.p-ai-preview .p-text,.p-ai-preview .p-list{font-size:12.5px}
.p-ai-preview .p-note,.p-ai-preview .p-table,.p-ai-preview .p-figure-empty{font-size:12px}
.p-ai-apply{font-size:13px;min-height:34px;padding:7px 14px}
.p-ai-hint{font-size:12px}
.p-ai-form{background:#fff;border-top:1px solid #DCE2E7;padding:10px 14px 8px}
.p-ai-form textarea{font-size:13px;line-height:1.6;min-height:68px;background:#fff}
.p-ai-form .hint{font-size:12px}
.p-ai-send{font-size:13px;min-height:34px;padding:7px 16px}
.p-ai-foot{font-size:12px;padding:0 14px 8px;background:#fff}
.p-ai-info-btn{font:inherit;font-size:12px;min-height:30px;padding:3px 8px;border:1px solid transparent;
 border-radius:6px;background:transparent;color:#5B6774;cursor:pointer}
.p-ai-info-btn:hover{background:#F1F4F7;border-color:#D5DBE1;color:#1D2733}
.p-ai-info{margin:0 14px 10px;background:#fff;border:1px solid #E2E7EC;border-radius:8px;padding:9px 11px;
 font-size:12.5px;line-height:1.65;color:#5B6774;display:flex;flex-direction:column;gap:6px;flex-shrink:0}
.p-ai-info[hidden]{display:none!important}
.p-ai-info b{color:#2C3946}
.p-ai-pane.ai-empty .p-ai-msgs{flex:0 0 auto;margin-top:auto;overflow:visible;padding:18px 14px 10px;justify-content:center}
.p-ai-pane.ai-empty .p-ai-empty{background:transparent;border:0;padding:0}
.p-ai-pane.ai-empty .p-ai-empty>b{display:block;font-size:15px;margin-bottom:2px}
.p-ai-pane.ai-empty .p-ai-form{border-top:0;background:transparent;padding:6px 14px 8px}
.p-ai-pane.ai-empty .p-ai-foot{margin-bottom:auto;background:transparent;border-top:0;padding-top:0;padding-bottom:6px}
/* 动画窗格字号与点击区 */
.p-anim-count{font-size:12.5px}
.p-anim-btn{font-size:12.5px;min-height:32px;padding:6px 11px}
.p-anim-hint{font-size:12.5px;line-height:1.6}
.p-anim-empty{font-size:13px}
.p-anim-row-title{font-size:13px}
.p-anim-row-sub{font-size:12px}
.p-anim-mini{width:32px;height:32px;font-size:12px}
.p-anim-legacy{font-size:12px}
.p-anim-order{font-size:12px}
.p-axis{font-size:12px}
.p-axis-title{font-size:12px}
.s-empty{font-size:12px}
.p-anim-edit-title{font-size:12.5px}
.p-anim-field{font-size:12.5px}
.p-anim-field select,.p-anim-field input{font-size:12.5px;height:32px}
.p-anim-foot{font-size:12px}
/* 其他可编辑控件与辅助文字 */
.p-add{font-size:12.5px;min-height:32px;padding:5px 10px}
.p-item-del{font-size:12px;min-width:28px;height:28px;padding:0 5px;display:inline-flex;align-items:center;justify-content:center}
.p-note{font-size:14px}
.s-foot{font-size:12px}
.p-extra-move,.p-extra-del,.p-extra-replace{font-size:12.5px;height:32px;padding:0 10px}
.p-extra-resize{width:32px;height:32px;font-size:16px}
.p-empty{font-size:15px}
.p-help{font-size:12.5px;width:min(460px,92vw);padding:14px 16px;line-height:1.7}
.p-help-grid{display:grid;grid-template-columns:auto 1fr;gap:6px 12px;margin-top:8px;align-items:baseline}
.p-help-grid kbd{font-size:12px;white-space:nowrap}
.p-help-note{margin-top:10px;padding-top:8px;border-top:1px solid #E8ECF0;font-size:12px;color:#5B6774;line-height:1.6}
.p-notes textarea{font-size:13px}
.p-notes .hint{font-size:12px}
/* 重置模板确认框 */
.p-modal{position:fixed;inset:0;z-index:80;display:flex;align-items:center;justify-content:center;padding:20px}
.p-modal[hidden]{display:none!important}
.p-modal-back{position:absolute;inset:0;background:rgba(20,32,46,.38)}
.p-modal-card{position:relative;background:#fff;border:1px solid #D2D8DE;border-radius:14px;
 box-shadow:0 20px 60px rgba(0,0,0,.25);width:min(540px,94vw);padding:22px 24px;font-size:13px;
 line-height:1.7;color:#2C3946;max-height:86vh;overflow:auto}
.p-modal-card h2{font-size:17px;margin:0 0 8px}
.p-modal-card p{margin:0 0 16px;color:#5B6774}
.p-modal-actions{display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end}
.p-btn{font:inherit;font-size:13px;min-height:36px;padding:7px 14px;border:1px solid #D5DBE1;border-radius:8px;
 background:#fff;color:#1D2733;cursor:pointer}
.p-btn:hover{background:#F1F4F7;border-color:#C2CBD3}
.p-btn.danger{color:#8E231A;border-color:#F0C9C2}
.p-btn.danger:hover{background:#FDF2F0}
.p-btn.danger.solid{background:#8E231A;border-color:#8E231A;color:#fff}
.p-btn.danger.solid:hover{background:#741C15}
.p-btn:disabled{opacity:.45;cursor:not-allowed}
/* 统一可见焦点环 */
.p-fmtbar button:focus-visible,.p-fmtbar select:focus-visible,.p-fmtbar input:focus-visible,
.p-bar button:focus-visible,.p-bar a:focus-visible,.p-ai button:focus-visible,.p-ai select:focus-visible,
.p-ai textarea:focus-visible,.p-ai input:focus-visible,.p-extra button:focus-visible,
.p-extra-resize:focus-visible,.p-add:focus-visible,.p-item-del:focus-visible,
.s-content [contenteditable="true"]:focus-visible,.slide a:focus-visible,.p-export-item:focus-visible,
.p-modal button:focus-visible,.p-notes textarea:focus-visible,.p-ai-info-btn:focus-visible,
.p-tab-ai:focus-visible,.p-ai-tab:focus-visible{
 outline:2px solid #2F6FA3!important;outline-offset:2px!important}
.p-export-item:focus-visible{outline-offset:-2px!important}
@media (max-width: 600px){
 body.p-edit .slide{padding:10px 10px 78px}
 body.p-edit .s-paper{width:100%;aspect-ratio:auto;padding:20px 18px 16px;border-radius:8px}
 .p-bar{gap:6px;padding:6px 8px}
 .p-bar button,.p-bar a.p-link{font-size:12px;padding:6px 9px}
 .p-toc-current{display:none}
 .p-bar .p-more-item{font-size:12.5px}
}
@media print{
 .s-paper{display:contents}
 body.p-edit .slide{display:flex!important;flex-direction:column;align-items:stretch;justify-content:flex-start;
  padding:28px 8vw;overflow:hidden;background:#fff}
 body.p-edit .s-paper{display:flex;flex-direction:column;width:100%;height:100%;aspect-ratio:auto;
  border:0;border-radius:0;box-shadow:none;background:#fff;padding:0;overflow:hidden}
 .p-more,.p-toc-wrap,.p-modal,.p-ai-info{display:none!important}
}

/* ===== 幻灯片：深蓝学术演示风格（参考 WPS 演示） ===== */
.slide{background-color:#101D2B;background-image:radial-gradient(1100px 620px at 88% -8%,rgba(77,140,189,.17),transparent 62%),radial-gradient(900px 520px at -8% 112%,rgba(53,49,100,.22),transparent 58%);color:#E6EDF2}
.slide.active{display:flex;flex-direction:column;gap:14px}
body.p-edit .slide{background-color:transparent;background-image:none}
body.p-edit .s-paper{background-color:#101D2B;background-image:radial-gradient(1100px 620px at 88% -8%,rgba(77,140,189,.17),transparent 62%),radial-gradient(900px 520px at -8% 112%,rgba(53,49,100,.22),transparent 58%);color:#E6EDF2;border:1px solid rgba(160,177,186,.22);box-shadow:0 20px 50px rgba(8,18,30,.32),0 2px 6px rgba(8,18,30,.18)}
.slide .s-eyebrow{display:inline-flex;align-items:center;gap:8px;color:#A0B1BA;font-size:12.5px;letter-spacing:.12em;text-transform:none;font-weight:600}
.slide .s-eyebrow:before{content:"";width:20px;height:2px;border-radius:2px;background:#4D8CBD;flex:none}
.slide .s-title{color:#FFFFFF;font-family:"PingFang SC","Microsoft YaHei","Source Han Sans SC","Noto Sans CJK SC",sans-serif;font-weight:800;letter-spacing:-.015em;line-height:1.18}
.slide .p-text{color:#D7E2EA}
.slide .p-list{color:#D7E2EA}
.slide .p-list li::marker{color:#7FB4D9}
.slide .p-note{color:#9FB2C0}
.slide .p-muted{color:#8FA3B3}
.slide .s-empty{background:rgba(138,100,32,.22);border-color:rgba(232,213,174,.35);color:#F2D49B}
.slide .s-foot{color:#8FA3B3;border-top:1px solid rgba(160,177,186,.2);padding-top:9px;margin-top:auto;display:flex;align-items:center;justify-content:space-between;gap:12px;font-size:12px;flex-wrap:nowrap}
.slide .s-foot-main{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.slide .s-foot-page{flex:none;font-variant-numeric:tabular-nums;letter-spacing:.08em;color:#A0B1BA}
.slide .s-foot a{color:#8FC2E4}
.slide .s-content [contenteditable="true"]{border-radius:5px}
.slide .s-content [contenteditable="true"]:hover{background:rgba(127,180,217,.10);box-shadow:0 0 0 1px rgba(127,180,217,.32)}
.slide .s-content [contenteditable="true"]:focus{background:rgba(127,180,217,.14);box-shadow:0 0 0 2px rgba(127,180,217,.55)}
.slide [contenteditable="true"]:empty:before{color:#7F95A6}
.slide .p-table-wrap{background:rgba(255,255,255,.045);border:1px solid rgba(160,177,186,.2);border-radius:12px;padding:4px 12px 6px;overflow:auto}
.slide .p-table{background:transparent;color:#DCE6EE}
.slide .p-table th{background:transparent;color:#B4C9DA;border-top:0;border-bottom:1px solid rgba(127,180,217,.6);font-weight:600;white-space:nowrap}
.slide .p-table td{border-bottom:1px solid rgba(160,177,186,.16);color:#DCE6EE}
.slide .p-table tbody tr:last-child td{border-bottom:0}
.slide .p-table tbody tr:hover td{background:rgba(127,180,217,.05)}
.slide .p-figure{background:#F4F7F9;border:1px solid rgba(255,255,255,.14);border-radius:12px;padding:10px;max-width:100%;box-shadow:0 8px 22px rgba(0,0,0,.18)}
.slide .p-figure.p-figure-empty{background:rgba(255,255,255,.035);border:1px dashed rgba(160,177,186,.35);box-shadow:none;color:#A0B1BA;padding:26px}
.slide .p-svg .p-axis{fill:#5B6B7A}
.slide .p-svg .p-axis-title{fill:#34495C}
.slide .p-metric{background:linear-gradient(145deg,rgba(77,140,189,.20),rgba(255,255,255,.05));border:1px solid rgba(127,180,217,.28);border-left:3px solid #4D8CBD;border-radius:12px;padding:12px 15px;box-shadow:0 6px 18px rgba(0,0,0,.14)}
.slide .p-metric-label{color:#B6C8D6}
.slide .p-metric-value{color:#FFFFFF}
.slide .p-metric-sub{color:#93A8B8}
.slide .p-add{background:rgba(127,180,217,.10);border:1px dashed rgba(127,180,217,.5);color:#A9D1ED}
.slide .p-add:hover{background:rgba(127,180,217,.20);border-color:#8FC2E4;color:#FFFFFF}
.slide .p-item-del{color:#8FA3B3}
.slide .p-item-del:hover{color:#FFB4A8;border-color:rgba(240,201,194,.4);background:rgba(253,242,240,.10)}
body.p-edit:not(.p-preview) .slide .p-extra{outline:2px dashed rgba(127,180,217,.75);outline-offset:3px}
body.p-edit:not(.p-preview) .slide .p-extra-textbox{background:rgba(16,29,43,.72)}
body.p-edit:not(.p-preview) .slide .p-extra:hover,
body.p-edit:not(.p-preview) .slide .p-extra:focus-within{outline:2px solid #7FB4D9;box-shadow:0 6px 20px rgba(0,0,0,.32);background:rgba(16,29,43,.85)}
.slide .p-extra-text{color:#E6EDF2}
.slide .p-extra-text[contenteditable="true"]:hover{background:rgba(127,180,217,.10);box-shadow:0 0 0 1px rgba(127,180,217,.32)}
.slide .p-extra-text[contenteditable="true"]:focus{background:rgba(127,180,217,.14);box-shadow:0 0 0 2px rgba(127,180,217,.55)}
.slide .p-extra-move{background:#2F6FA3;border-color:#2F6FA3;color:#FFFFFF}
.slide .p-extra-move:hover{background:#245A86}
.slide .p-extra-resize{background:#2F6FA3;border-color:#101D2B}
.slide .p-extra-resize:hover{background:#245A86}
body.p-preview .slide .p-extra{background:transparent!important}
/* 封面：标题 / 关键信息 + 右侧指标卡，呼应参考稿左文右图版式 */
.slide.s-cover .s-content{display:grid;grid-template-columns:minmax(0,1.26fr) minmax(230px,.74fr);grid-template-areas:"title metrics" "text metrics" "bullets metrics";column-gap:30px;row-gap:14px;align-content:center;align-items:start}
.slide.s-cover .s-title{grid-area:title;order:0;font-size:clamp(28px,3.4vw,44px);margin:0}
.slide.s-cover .p-text{grid-area:text;order:0;max-width:44ch;font-size:clamp(14.5px,1.35vw,18px);line-height:1.72;color:#D2DEE7;margin:0}
.slide.s-cover .p-bullets-wrap{grid-area:bullets;order:0;max-width:none;width:100%}
.slide.s-cover .s-content > .p-list{grid-area:bullets;order:0;max-width:none;width:100%}
.slide.s-cover .p-list{display:flex;flex-wrap:wrap;gap:8px 10px;padding-left:0;list-style:none;align-items:center;max-width:none}
.slide.s-cover .p-list li{position:static;display:inline-flex;align-items:center;gap:6px;margin:0;padding:4px 10px;border-radius:999px;background:rgba(255,255,255,.055);border:1px solid rgba(160,177,186,.18);font-size:13px;line-height:1.4;color:#B6C8D6}
.slide.s-cover .p-list li:before{content:"";position:static;display:inline-block;width:5px;height:5px;border-radius:50%;background:#7FB4D9;flex:none}
.slide.s-cover .p-bullets-wrap .p-list{order:0}
.slide.s-cover .p-bullets-wrap .p-add{order:1}
.slide.s-cover .p-metrics{grid-area:metrics;order:0;display:flex;flex-direction:column;gap:12px;align-self:center;max-width:none;width:100%;margin:0}
.slide.s-cover .p-metric{padding:16px 18px}
.slide.s-cover .p-metric-value{font-size:clamp(25px,2.8vw,38px)}
.slide.s-cover .s-empty{grid-column:1/-1}
.slide.s-cover.s-cover-plain .s-content{grid-template-columns:1fr;grid-template-areas:"title" "text" "bullets"}
.slide.s-cover.s-cover-plain .p-text{max-width:62ch}
/* 主结果页：左侧表格、右侧白底图表卡 */
.slide[data-slide-id="results"] .s-content{display:grid;grid-template-columns:minmax(0,1.18fr) minmax(0,.82fr);grid-template-areas:"title title" "table figure";column-gap:24px;row-gap:16px;align-content:start;align-items:start}
.slide[data-slide-id="results"] .s-content > *{min-width:0}
.slide[data-slide-id="results"] .s-title{grid-area:title}
.slide[data-slide-id="results"] .p-table-wrap{grid-area:table;align-self:start}
.slide[data-slide-id="results"] .p-figure{grid-area:figure;align-self:start;width:100%;max-width:100%}
.slide[data-slide-id="results"] .s-empty{grid-column:1/-1}
@container pdeck (max-width: 860px){
 .slide.s-cover .s-content{grid-template-columns:1fr;grid-template-areas:"title" "text" "metrics" "bullets";row-gap:14px}
 .slide.s-cover .p-metrics{flex-direction:row;flex-wrap:wrap;align-self:start}
 .slide.s-cover .p-metric{flex:1 1 160px}
 .slide[data-slide-id="results"] .s-content{grid-template-columns:1fr;grid-template-areas:"title" "table" "figure"}
}
/* 底栏：修复菜单被 overflow 裁切，并适配较窄编辑区 */
@media (max-width: 1240px){
 .p-bar{gap:5px;padding:6px 10px}
 .p-bar button,.p-bar a.p-link{padding:6px 10px}
 .p-toc-current{max-width:78px}
}
@media (max-width: 1100px){
 .p-bar{gap:4px;padding:6px 8px}
 .p-bar button,.p-bar a.p-link{font-size:12px;padding:6px 8px}
 .p-toc-current{display:none}
 .p-dots{display:none}
}
@media (max-width: 960px){
 .p-bar button,.p-bar a.p-link{padding:6px 5px}
}

/* 所有元素的自由拖动与指标卡/章节标签可编辑 */
.slide [data-layout-key]{position:relative;left:calc(var(--pdx,0) * 1%);top:calc(var(--pdy,0) * 1%)}
body.p-edit .slide .p-table-wrap{overflow:visible}
.slide .s-eyebrow[contenteditable="true"]{outline:none;border-radius:4px;cursor:text;padding:1px 4px;margin:-1px -4px}
.slide .s-eyebrow[contenteditable="true"]:hover{background:rgba(127,180,217,.10);box-shadow:0 0 0 1px rgba(127,180,217,.32)}
.slide .s-eyebrow[contenteditable="true"]:focus{background:rgba(127,180,217,.14);box-shadow:0 0 0 2px rgba(127,180,217,.55)}
.slide .p-metric-label[contenteditable],
.slide .p-metric-value[contenteditable],
.slide .p-metric-sub[contenteditable]{outline:none;border-radius:4px;cursor:text}
.slide .p-metric-label[contenteditable]:empty:before,
.slide .p-metric-value[contenteditable]:empty:before,
.slide .p-metric-sub[contenteditable]:empty:before{content:attr(data-placeholder);color:#7F95A6;font-weight:400}
.p-move-handle{position:fixed;z-index:65;width:28px;height:28px;padding:0;border-radius:8px;border:1px solid rgba(127,180,217,.75);
 background:#2F6FA3;color:#fff;font-size:14px;line-height:1;display:inline-flex;align-items:center;justify-content:center;
 cursor:move;touch-action:none;box-shadow:0 4px 12px rgba(0,0,0,.3);user-select:none;-webkit-user-select:none}
.p-move-handle[hidden]{display:none!important}
.p-move-handle:hover{background:#3B82BC}
.p-move-handle:focus-visible{outline:2px solid #9CC9E8;outline-offset:2px}
body.p-layout-dragging{user-select:none!important;-webkit-user-select:none!important;cursor:grabbing!important}
body.p-preview .p-move-handle{display:none!important}

@media print{
 .slide,body.p-edit .slide,body.p-edit .s-paper{background-color:#101D2B!important;background-image:none!important;color:#E6EDF2!important;-webkit-print-color-adjust:exact;print-color-adjust:exact}
 body.p-edit .slide{background-color:#101D2B!important}
 body.p-edit .s-paper{border:0!important;box-shadow:none!important}
 .p-more,.p-toc-wrap,.p-modal,.p-ai-info,.p-fmt-tip,.p-move-handle{display:none!important}
}
"""

PRESENT_JS = r"""
(function () {
  var root = document.getElementById('p-deck');
  if (!root) return;
  var slides = Array.prototype.slice.call(document.querySelectorAll('.slide'));
  var dotsBox = document.getElementById('p-dots');
  var counter = document.getElementById('p-counter');
  var bar = document.getElementById('p-progress');
  var help = document.getElementById('p-help');
  var notes = document.getElementById('p-notes');
  var noteInput = document.getElementById('p-note-input');
  var exitUrl = root.getAttribute('data-exit') || '';
  var canEdit = root.getAttribute('data-editable') === '1';
  var apiBase = root.getAttribute('data-api') || '';
  var cur = 0;
  var draft = {};
  var previewMode = false;
  var body = document.body;

  var saveBtn = document.getElementById('p-save');
  var editToggle = document.getElementById('p-edit-toggle');
  var aiToggle = document.getElementById('p-ai-toggle');
  var aiPanel = document.getElementById('p-ai');
  var aiClose = document.getElementById('p-ai-close');
  var aiMsgs = document.getElementById('p-ai-msgs');
  var aiForm = document.getElementById('p-ai-form');
  var aiInput = document.getElementById('p-ai-input');
  var aiSend = document.getElementById('p-ai-send');
  var aiProposalBox = document.getElementById('p-ai-proposal');
  var aiSlideLabel = document.getElementById('p-ai-slide');
  var aiInfo = document.getElementById('p-ai-info');
  var aiInfoBtn = document.getElementById('p-ai-info-btn');
  var aiEmpty = document.getElementById('p-ai-empty');

  var fmtbar = document.getElementById('p-fmtbar');
  var fmtFont = document.getElementById('p-fmt-font');
  var fmtSize = document.getElementById('p-fmt-size');
  var fmtBold = document.getElementById('p-fmt-bold');
  var fmtItalic = document.getElementById('p-fmt-italic');
  var fmtUnderline = document.getElementById('p-fmt-underline');
  var fmtStrike = document.getElementById('p-fmt-strike');
  var fmtFore = document.getElementById('p-fmt-fore');
  var fmtHilite = document.getElementById('p-fmt-hilite');
  var fmtForeSw = document.getElementById('p-fmt-fore-sw');
  var fmtHiliteSw = document.getElementById('p-fmt-hilite-sw');
  var fmtAlignLeft = document.getElementById('p-fmt-align-left');
  var fmtAlignCenter = document.getElementById('p-fmt-align-center');
  var fmtAlignRight = document.getElementById('p-fmt-align-right');
  var fmtClear = document.getElementById('p-fmt-clear');
  var fmtTip = document.getElementById('p-fmt-tip');
  var fmtColorLabels = fmtbar ? Array.prototype.slice.call(fmtbar.querySelectorAll('.p-fmt-color')) : [];
  var fmtControls = [fmtFont, fmtSize, fmtBold, fmtItalic, fmtUnderline, fmtStrike,
    fmtFore, fmtHilite, fmtAlignLeft, fmtAlignCenter, fmtAlignRight, fmtClear];
  var undoBtn = document.getElementById('p-undo');
  var redoBtn = document.getElementById('p-redo');
  var tabAi = document.getElementById('p-tab-ai');
  var tabAnim = document.getElementById('p-tab-anim');
  var tabList = tabAi && tabAi.parentElement ? tabAi.parentElement : null;
  var paneAi = document.getElementById('p-ai-pane');
  var paneAnim = document.getElementById('p-anim-pane');
  var animCountEl = document.getElementById('p-anim-count');
  var animAddBtn = document.getElementById('p-anim-add');
  var animDeleteBtn = document.getElementById('p-anim-delete');
  var animPanePlay = document.getElementById('p-anim-play');
  var animHintEl = document.getElementById('p-anim-hint');
  var animListEl = document.getElementById('p-anim-list');
  var animEditEl = document.getElementById('p-anim-edit');
  var animEffectEl = document.getElementById('p-anim-effect');
  var animStartEl = document.getElementById('p-anim-start');
  var animDurationEl = document.getElementById('p-anim-duration');
  var exportWrap = document.getElementById('p-export');
  var exportBtn = document.getElementById('p-export-btn');
  var exportMenu = document.getElementById('p-export-menu');
  var exportPrint = document.getElementById('p-export-print');
  var moreWrap = document.getElementById('p-more');
  var moreBtn = document.getElementById('p-more-btn');
  var moreMenu = document.getElementById('p-more-menu');
  var moreResetPage = document.getElementById('p-more-reset-page');
  var moreResetAll = document.getElementById('p-more-reset-all');
  var prevBtn = document.getElementById('p-prev');
  var nextBtn = document.getElementById('p-next');
  var tocWrap = document.getElementById('p-toc-wrap');
  var tocBtn = document.getElementById('p-toc-btn');
  var tocMenu = document.getElementById('p-toc-menu');
  var tocCurrent = document.getElementById('p-toc-current');
  var resetModal = document.getElementById('p-reset-modal');
  var resetDesc = document.getElementById('p-reset-desc');
  var resetPageBtn = document.getElementById('p-reset-page');
  var resetAllBtn = document.getElementById('p-reset');
  var resetCancelBtn = document.getElementById('p-reset-cancel');
  var resetBack = document.getElementById('p-reset-back');
  var activeSideTab = 'ai';
  var selectedAnimTarget = null;
  var selectedAnimIndex = null;
  var insertTextBtn = document.getElementById('p-insert-text');
  var insertImageBtn = document.getElementById('p-insert-image');
  var imgFile = document.getElementById('p-img-file');
  var savedRange = null;
  var savedField = null;
  var dragState = null;
  var replaceBox = null;
  var moveHandle = null;
  var layoutHoverEl = null;
  var flashTimer = null;
  var pendingEdit = null;
  var undoStack = [];
  var redoStack = [];
  var historyLimit = 60;
  var resetting = false;
  var modalReturnFocus = null;
  var fmtEnabled = false;
  var suppressPendingEdit = false;

  var saved = {};
  var dirtySlides = {};
  var saveTimer = null;
  var inflight = null;
  var pendingSave = false;
  var saveState = 'saved';
  var aiHistory = [];
  var aiBusy = false;
  var aiProposal = null;

  function clamp(i) { return Math.max(0, Math.min(slides.length - 1, i)); }
  function findSlide(id) {
    for (var i = 0; i < slides.length; i++) {
      if (slides[i].getAttribute('data-slide-id') === id) return slides[i];
    }
    return null;
  }
  function indexOfSlide(id) {
    for (var i = 0; i < slides.length; i++) {
      if (slides[i].getAttribute('data-slide-id') === id) return i;
    }
    return -1;
  }
  function cleanText(s) {
    return String(s == null ? '' : s).replace(/\u00a0/g, ' ')
      .replace(/\r/g, '').replace(/[ \t]+\n/g, '\n').trim();
  }
  function readText(el) {
    if (!el) return '';
    var out = [];
    function walk(node) {
      if (node.nodeType === 3) { out.push(node.nodeValue); return; }
      if (node.nodeType !== 1) return;
      var tag = node.nodeName.toLowerCase();
      if (tag === 'br') { out.push('\n'); return; }
      if (tag === 'button' || tag === 'script' || tag === 'style') return;
      var block = /^(div|p|li)$/.test(tag);
      if (block) out.push('\n');
      for (var i = 0; i < node.childNodes.length; i++) walk(node.childNodes[i]);
      if (block) out.push('\n');
    }
    walk(el);
    return cleanText(out.join('').replace(/\n{3,}/g, '\n\n'));
  }
  function oneLine(el) { return readText(el).replace(/\s+/g, ' ').trim(); }
  function escapeHtmlText(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function escapeAttr(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/"/g, '&quot;')
      .replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  var RICH_TAGS = { b: 1, strong: 1, i: 1, em: 1, u: 1, s: 1, strike: 1, del: 1, span: 1 };
  function serializeRichChildren(el) {
    if (!el) return '';
    var out = [];
    function walk(node) {
      if (node.nodeType === 3) { out.push(escapeHtmlText(node.nodeValue)); return; }
      if (node.nodeType !== 1) return;
      var tag = node.nodeName.toLowerCase();
      if (tag === 'br') { out.push('<br>'); return; }
      if (tag === 'button' || tag === 'script' || tag === 'style') return;
      if (tag === 'div' || tag === 'p') {
        if (out.length && out[out.length - 1] !== '<br>') out.push('<br>');
        for (var i = 0; i < node.childNodes.length; i++) walk(node.childNodes[i]);
        return;
      }
      if (tag === 'font') {
        var st = '';
        if (node.getAttribute('color')) st += 'color:' + node.getAttribute('color') + ';';
        if (node.getAttribute('face')) st += 'font-family:' + node.getAttribute('face') + ';';
        if (node.getAttribute('size') === '7') st += 'font-size:xxx-large;';
        if (st) {
          out.push('<span style="' + escapeAttr(st) + '">');
          for (var j = 0; j < node.childNodes.length; j++) walk(node.childNodes[j]);
          out.push('</span>');
        } else {
          for (var j2 = 0; j2 < node.childNodes.length; j2++) walk(node.childNodes[j2]);
        }
        return;
      }
      if (RICH_TAGS[tag]) {
        var style = node.getAttribute('style') || '';
        out.push('<' + tag + (style ? ' style="' + escapeAttr(style) + '"' : '') + '>');
        for (var k = 0; k < node.childNodes.length; k++) walk(node.childNodes[k]);
        out.push('</' + tag + '>');
        return;
      }
      for (var m = 0; m < node.childNodes.length; m++) walk(node.childNodes[m]);
    }
    for (var i = 0; i < el.childNodes.length; i++) walk(el.childNodes[i]);
    return out.join('');
  }
  function richField(el, singleLine) {
    var text = singleLine ? oneLine(el) : readText(el);
    return { text: text, html: serializeRichChildren(el) };
  }
  function alignOf(el) {
    if (!el || !el.getAttribute) return 'left';
    var a = el.getAttribute('data-align');
    if (a === 'center' || a === 'right') return a;
    return 'left';
  }
  function collectSlide(section) {
    var titleEl = section.querySelector('.s-title');
    var title = richField(titleEl, true);
    var kickerEl = section.querySelector('.s-eyebrow');
    var out = { title: title.text, title_html: title.html, title_align: alignOf(titleEl),
                kicker: kickerEl ? oneLine(kickerEl) : '', blocks: [] };
    Array.prototype.forEach.call(section.querySelectorAll('[data-edit-block]'), function (node) {
      var kind = node.getAttribute('data-edit-block');
      if (kind === 'text' || kind === 'note') {
        var f = richField(node, false);
        var sb = { type: kind, text: f.text, html: f.html };
        var al = alignOf(node);
        if (al !== 'left') sb.align = al;
        out.blocks.push(sb);
      } else if (kind === 'bullets') {
        var items = [], htmls = [], richAny = false;
        Array.prototype.forEach.call(node.querySelectorAll('.p-li-text'), function (sp) {
          var f2 = richField(sp, true);
          if (!f2.text) return;
          items.push(f2.text);
          htmls.push(f2.html);
          if (f2.html && f2.html.indexOf('<') >= 0) richAny = true;
        });
        var bb = { type: 'bullets', items: items };
        if (richAny) bb.items_html = htmls;
        var bal = alignOf(node);
        if (bal !== 'left') bb.align = bal;
        out.blocks.push(bb);
      } else if (kind === 'table') {
        var headers = [];
        Array.prototype.forEach.call(node.querySelectorAll('thead th'), function (th) {
          headers.push(oneLine(th));
        });
        var rows = [], rowsHtml = [], rowsAlign = [], anyRich = false, anyAlign = false;
        Array.prototype.forEach.call(node.querySelectorAll('tbody tr'), function (tr) {
          var row = [], rowHtml = [], rowAlign = [];
          Array.prototype.forEach.call(tr.querySelectorAll('td'), function (td) {
            var f3 = richField(td, true);
            row.push(f3.text);
            rowHtml.push(f3.html);
            if (f3.html && f3.html.indexOf('<') >= 0) anyRich = true;
            var a3 = alignOf(td);
            rowAlign.push(a3);
            if (a3 !== 'left') anyAlign = true;
          });
          rows.push(row);
          rowsHtml.push(rowHtml);
          rowsAlign.push(rowAlign);
        });
        var tb = { type: 'table', headers: headers, rows: rows };
        if (anyRich) tb.rows_html = rowsHtml;
        if (anyAlign) tb.rows_align = rowsAlign;
        out.blocks.push(tb);
      }
    });
    var elements = [];
    Array.prototype.forEach.call(section.querySelectorAll('.p-extra'), function (box) {
      var typ = box.getAttribute('data-el-type');
      if (typ !== 'textbox' && typ !== 'image') return;
      function num(attr) {
        var v = parseFloat(box.getAttribute(attr));
        return isFinite(v) ? Math.round(v * 100) / 100 : 0;
      }
      var el = { id: box.getAttribute('data-el-id') || '', type: typ,
                 x: num('data-x'), y: num('data-y'), w: num('data-w'), h: num('data-h') };
      if (typ === 'textbox') {
        var content = box.querySelector('.p-extra-text');
        var f4 = richField(content, false);
        el.text = f4.text;
        el.html = f4.html;
        var a4 = alignOf(content);
        if (a4 !== 'left') el.align = a4;
      } else {
        var img = box.querySelector('img');
        el.src = img ? (img.getAttribute('src') || '') : '';
        el.name = img ? (img.getAttribute('alt') || 'image') : 'image';
      }
      elements.push(el);
    });
    out.animation = section.getAttribute('data-anim') || 'none';
    var animList = readSlideAnimations(section);
    if (animList.length) out.animations = animList;
    if (elements.length) out.elements = elements;
    var metricBlocks = section.querySelectorAll('[data-edit-metrics]');
    if (metricBlocks.length) {
      var metricsOut = [];
      Array.prototype.forEach.call(metricBlocks, function (wrap) {
        var list = [];
        Array.prototype.forEach.call(wrap.querySelectorAll('.p-metric'), function (card) {
          list.push({
            label: oneLine(card.querySelector('.p-metric-label')),
            value: oneLine(card.querySelector('.p-metric-value')),
            sub: oneLine(card.querySelector('.p-metric-sub'))
          });
        });
        metricsOut.push(list);
      });
      if (metricsOut.length) out.metrics = metricsOut;
    }
    var layout = collectLayout(section);
    if (Object.keys(layout).length) out.layout = layout;
    var footWrap = section.querySelector('.s-foot');
    var footMain = section.querySelector('.s-foot-main');
    if (footMain && (section._footEdited ||
        (footWrap && footWrap.hasAttribute('data-foot-override')))) {
      out.foot = oneLine(footMain);
    }
    return out;
  }
  function snapshot(section) { return JSON.stringify(collectSlide(section)); }
  function currentSlideLabel() {
    if (!slides[cur]) return '';
    var t = oneLine(slides[cur].querySelector('.s-title'));
    return '当前：第 ' + (cur + 1) + ' 页' + (t ? ' · ' + t : '');
  }

  // 元素相对位置：所有带 data-layout-key 的元素统一收集/应用百分比偏移
  function collectLayout(section) {
    var out = {};
    if (!section) return out;
    Array.prototype.forEach.call(section.querySelectorAll('[data-layout-key]'), function (el) {
      var key = el.getAttribute('data-layout-key');
      if (!key) return;
      var dx = parseFloat(el.style.getPropertyValue('--pdx'));
      var dy = parseFloat(el.style.getPropertyValue('--pdy'));
      if (!isFinite(dx)) dx = 0;
      if (!isFinite(dy)) dy = 0;
      if (Math.abs(dx) > 0.001 || Math.abs(dy) > 0.001) {
        out[key] = { dx: Math.round(dx * 100) / 100, dy: Math.round(dy * 100) / 100 };
      }
    });
    return out;
  }
  function applyLayoutMap(section, layout) {
    if (!section) return;
    Array.prototype.forEach.call(section.querySelectorAll('[data-layout-key]'), function (el) {
      var key = el.getAttribute('data-layout-key');
      var item = layout && key ? layout[key] : null;
      var dx = item && isFinite(Number(item.dx)) ? Number(item.dx) : 0;
      var dy = item && isFinite(Number(item.dy)) ? Number(item.dy) : 0;
      if (dx) el.style.setProperty('--pdx', String(Math.round(dx * 100) / 100));
      else el.style.removeProperty('--pdx');
      if (dy) el.style.setProperty('--pdy', String(Math.round(dy * 100) / 100));
      else el.style.removeProperty('--pdy');
    });
  }

  // 通用撤销 / 重做：整页 DOM 快照（标题 / 内容 / 插入元素 / 动画属性 / 位置）
  function captureSlideState(section) {
    if (!section) return '';
    var content = section.querySelector('[data-editable-content]');
    var extras = [];
    Array.prototype.forEach.call(section.querySelectorAll('.s-stage > .p-extra'), function (el) {
      extras.push(el.outerHTML);
    });
    return JSON.stringify({
      content: content ? content.innerHTML : '',
      extras: extras,
      anim: section.getAttribute('data-anim') || '',
      animations: section.getAttribute('data-animations') || '',
      layout: collectLayout(section),
      foot: (section.querySelector('.s-foot-main') || {}).innerHTML || '',
      footOverride: !!(section.querySelector('.s-foot') &&
        section.querySelector('.s-foot').hasAttribute('data-foot-override'))
    });
  }
  function applySlideState(section, stateJson) {
    if (!section || !stateJson) return;
    var st;
    try { st = JSON.parse(stateJson); } catch (e) { return; }
    var content = section.querySelector('[data-editable-content]');
    if (content) content.innerHTML = st.content || '';
    var stage = section.querySelector('.s-stage');
    if (stage) {
      Array.prototype.forEach.call(stage.querySelectorAll('.p-extra'), function (el) {
        if (el.parentNode) el.parentNode.removeChild(el);
      });
      (st.extras || []).forEach(function (html) {
        var tmp = document.createElement('div');
        tmp.innerHTML = html;
        while (tmp.firstChild) stage.appendChild(tmp.firstChild);
      });
    }
    if (st.anim) section.setAttribute('data-anim', st.anim);
    else section.removeAttribute('data-anim');
    if (st.animations) section.setAttribute('data-animations', st.animations);
    else section.removeAttribute('data-animations');
    if (st.layout) applyLayoutMap(section, st.layout);
    var footWrap = section.querySelector('.s-foot');
    var footMain = section.querySelector('.s-foot-main');
    if (footWrap && footMain && typeof st.foot === 'string') {
      footMain.innerHTML = st.foot;
      if (st.footOverride) footWrap.setAttribute('data-foot-override', '1');
      else footWrap.removeAttribute('data-foot-override');
    }
    section._footEdited = false;
    savedRange = null;
    savedField = null;
    selectedAnimTarget = null;
    selectedAnimIndex = null;
    hideMoveHandle();
    setFmtEnabled(false);
    renderAnimPane();
    markDirty(section);
  }
  function updateHistoryButtons() {
    if (undoBtn) {
      undoBtn.disabled = !canEdit || previewMode || !undoStack.length;
      var ul = undoStack.length ? undoStack[undoStack.length - 1].label : '';
      undoBtn.title = '撤销' + (ul ? '：' + ul : '') + ' (Ctrl/⌘+Z)';
    }
    if (redoBtn) {
      redoBtn.disabled = !canEdit || previewMode || !redoStack.length;
      var rl = redoStack.length ? redoStack[redoStack.length - 1].label : '';
      redoBtn.title = '重做' + (rl ? '：' + rl : '') + ' (Ctrl/⌘+Shift+Z)';
    }
  }
  function pushHistory(section, before, label) {
    if (!canEdit || !section || !before) return null;
    var after = captureSlideState(section);
    if (after === before) return null;
    var entry = { slideId: section.getAttribute('data-slide-id'), before: before,
                  after: after, label: label || '' };
    undoStack.push(entry);
    if (undoStack.length > historyLimit) undoStack.shift();
    redoStack = [];
    updateHistoryButtons();
    return entry;
  }
  function commitPendingEdit() {
    if (!pendingEdit) return;
    var pe = pendingEdit;
    pendingEdit = null;
    clearTimeout(pe.timer);
    var sec = findSlide(pe.slideId);
    if (sec) pushHistory(sec, pe.before, '编辑文字');
  }
  function startPendingEdit(section) {
    if (!canEdit || !section) return;
    commitPendingEdit();
    pendingEdit = {
      slideId: section.getAttribute('data-slide-id'),
      before: captureSlideState(section),
      timer: setTimeout(commitPendingEdit, 900)
    };
  }
  function touchPendingEdit(section) {
    if (!canEdit || !section) return;
    var id = section.getAttribute('data-slide-id');
    if (!pendingEdit) {
      pendingEdit = {
        slideId: id,
        before: captureSlideState(section),
        timer: setTimeout(commitPendingEdit, 900)
      };
      return;
    }
    if (pendingEdit.slideId === id) {
      clearTimeout(pendingEdit.timer);
      pendingEdit.timer = setTimeout(commitPendingEdit, 900);
    }
  }
  function applyHistoryEntry(entry, state) {
    var sec = findSlide(entry.slideId);
    if (!sec) return;
    var idx = indexOfSlide(entry.slideId);
    if (idx >= 0 && idx !== cur) show(idx);
    applySlideState(sec, state);
    updateHistoryButtons();
  }
  function undo() {
    if (!canEdit || previewMode) return;
    commitPendingEdit();
    if (!undoStack.length) return;
    var entry = undoStack.pop();
    redoStack.push(entry);
    applyHistoryEntry(entry, entry.before);
  }
  function redo() {
    if (!canEdit || previewMode) return;
    commitPendingEdit();
    if (!redoStack.length) return;
    var entry = redoStack.pop();
    undoStack.push(entry);
    applyHistoryEntry(entry, entry.after);
  }

  function richFieldFrom(node) {
    var el = node && (node.nodeType === 1 ? node : node.parentElement);
    if (!el || !el.closest) return null;
    var field = el.closest('.s-title, .p-text, .p-note, .p-li-text, .p-extra-text, .p-table td');
    if (!field || !root.contains(field)) return null;
    if (slides[cur] && field.closest('.slide') !== slides[cur]) return null;
    return field;
  }
  function alignTarget(field) {
    if (!field) return null;
    if (field.classList && field.classList.contains('p-li-text')) {
      return field.closest('.p-list') || field;
    }
    return field;
  }
  function setBtnOn(btn, on) {
    if (!btn) return;
    btn.classList.toggle('on', !!on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
  }
  function rgbToHex(v) {
    if (!v) return '';
    var m = /^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([0-9.]+))?/.exec(String(v));
    if (!m) return '';
    if (m[4] !== undefined && parseFloat(m[4]) === 0) return '';
    function h(n) { var s = Number(n).toString(16); return s.length < 2 ? '0' + s : s; }
    return '#' + h(m[1]) + h(m[2]) + h(m[3]);
  }
  function setFmtEnabled(on) {
    on = !!on && !previewMode;
    fmtEnabled = on;
    fmtControls.forEach(function (c) {
      if (!c) return;
      c.disabled = !on;
      if (c.tagName === 'BUTTON') c.setAttribute('aria-disabled', on ? 'false' : 'true');
    });
    fmtColorLabels.forEach(function (label) {
      label.classList.toggle('disabled', !on);
    });
    if (fmtbar) fmtbar.classList.toggle('has-selection', on);
    if (fmtTip) fmtTip.hidden = on;
  }
  function syncFmtbar(field) {
    if (!fmtbar || !field) return;
    var sel = window.getSelection();
    var node = sel && sel.anchorNode
      ? (sel.anchorNode.nodeType === 1 ? sel.anchorNode : sel.anchorNode.parentElement)
      : field;
    if (!node || !field.contains(node)) node = field;
    var cs = window.getComputedStyle(node);
    function q(cmd) {
      try { return document.queryCommandState(cmd); } catch (e) { return false; }
    }
    var fw = parseInt(cs.fontWeight, 10);
    setBtnOn(fmtBold, q('bold') || fw >= 600 || cs.fontWeight === 'bold');
    setBtnOn(fmtItalic, q('italic') || cs.fontStyle === 'italic');
    var deco = (cs.textDecorationLine || cs.textDecoration || '');
    setBtnOn(fmtUnderline, q('underline') || deco.indexOf('underline') >= 0);
    setBtnOn(fmtStrike, q('strikeThrough') || deco.indexOf('line-through') >= 0);
    if (fmtFont) {
      var fam = (cs.fontFamily || '').split(',')[0].replace(/["']/g, '').trim();
      var found = '';
      Array.prototype.forEach.call(fmtFont.options, function (opt) {
        if (opt.value && opt.value.toLowerCase() === fam.toLowerCase()) found = opt.value;
      });
      fmtFont.value = found;
    }
    if (fmtSize) {
      var px = Math.round(parseFloat(cs.fontSize || '0') * 10) / 10;
      fmtSize.value = px ? String(px) : '';
    }
    var fg = rgbToHex(cs.color);
    if (fg && fmtFore) {
      fmtFore.value = fg;
      if (fmtForeSw) fmtForeSw.style.background = fg;
    }
    var bg = rgbToHex(cs.backgroundColor);
    if (bg && fmtHilite) {
      fmtHilite.value = bg;
      if (fmtHiliteSw) fmtHiliteSw.style.background = bg;
    }
    var al = alignOf(alignTarget(field));
    setBtnOn(fmtAlignLeft, al === 'left');
    setBtnOn(fmtAlignCenter, al === 'center');
    setBtnOn(fmtAlignRight, al === 'right');
  }
  function rememberSelection() {
    if (!canEdit || previewMode) {
      savedRange = null;
      savedField = null;
      setFmtEnabled(false);
      return;
    }
    var sel = window.getSelection();
    var range = null, field = null;
    if (sel && sel.rangeCount) {
      range = sel.getRangeAt(0);
      field = richFieldFrom(range.startContainer);
    }
    if (field && range && !range.collapsed) {
      savedRange = range.cloneRange();
      savedField = field;
      syncFmtbar(field);
      setFmtEnabled(true);
      return;
    }
    // 正在操作格式栏控件（字体下拉 / 颜色选择）时保留上一次选区
    var ae = document.activeElement;
    if (fmtbar && ae && fmtbar.contains(ae) && savedField && savedRange &&
        !savedRange.collapsed && root.contains(savedField)) {
      return;
    }
    savedRange = null;
    savedField = null;
    setFmtEnabled(false);
  }
  function hasSelection() {
    return !!(savedField && savedRange && !savedRange.collapsed && root.contains(savedField));
  }
  function restoreSelection(field) {
    if (!field) return;
    try { field.focus(); } catch (e) {}
    var sel = window.getSelection();
    if (!sel) return;
    if (savedRange && document.contains(savedRange.startContainer) &&
        (savedRange.startContainer === field || field.contains(savedRange.startContainer))) {
      try { sel.removeAllRanges(); sel.addRange(savedRange); return; } catch (e) {}
    }
    var range = document.createRange();
    range.selectNodeContents(field);
    range.collapse(false);
    sel.removeAllRanges();
    sel.addRange(range);
  }
  function normalizeFontSize(field, px) {
    Array.prototype.forEach.call(field.querySelectorAll('span'), function (sp) {
      var raw = sp.getAttribute('style') || '';
      if (/font-size\s*:\s*(xxx-large|48px)(\s*;|\s*$)/i.test(raw)) {
        sp.style.fontSize = px + 'px';
      }
    });
    Array.prototype.forEach.call(field.querySelectorAll('font[size="7"]'), function (f) {
      var sp = document.createElement('span');
      sp.style.fontSize = px + 'px';
      while (f.firstChild) sp.appendChild(f.firstChild);
      if (f.parentNode) f.parentNode.replaceChild(sp, f);
    });
  }
  function applyInline(cmd, val) {
    if (!canEdit || previewMode) return false;
    var field = savedField;
    if (!field || !root.contains(field) || !hasSelection()) {
      flashStatus('请先选中文字');
      return false;
    }
    commitPendingEdit();
    var sec = field.closest('.slide');
    var before = sec ? captureSlideState(sec) : null;
    suppressPendingEdit = true;
    restoreSelection(field);
    var ok = false;
    try {
      document.execCommand('styleWithCSS', false, true);
      if (cmd === 'fontSize') {
        ok = document.execCommand('fontSize', false, '7');
        if (ok) normalizeFontSize(field, String(val));
      } else if (cmd === 'fontName') {
        ok = document.execCommand('fontName', false, String(val));
      } else {
        ok = document.execCommand(cmd, false, val == null ? false : val);
        if (!ok && cmd === 'hiliteColor') {
          ok = document.execCommand('backColor', false, val == null ? false : val);
        }
      }
    } catch (e) { ok = false; }
    suppressPendingEdit = false;
    if (sec) {
      markDirty(sec);
      if (ok && before) pushHistory(sec, before, '设置文字格式');
    }
    rememberSelection();
    return ok;
  }
  function applyAlign(align) {
    if (!canEdit || previewMode) return;
    var field = savedField;
    if (!field || !root.contains(field) || !hasSelection()) {
      flashStatus('请先选中文字');
      return;
    }
    var target = alignTarget(field);
    if (!target) return;
    commitPendingEdit();
    var sec = target.closest('.slide');
    var before = sec ? captureSlideState(sec) : null;
    target.setAttribute('data-align', align);
    if (align === 'left') {
      target.style.textAlign = '';
      if (!target.getAttribute('style')) target.removeAttribute('style');
    } else {
      target.style.textAlign = align;
    }
    if (sec) {
      markDirty(sec);
      if (before) pushHistory(sec, before, '设置对齐');
    }
    syncFmtbar(field);
  }
  function clearFormatting() {
    if (!canEdit || previewMode) return;
    var field = savedField;
    if (!field || !root.contains(field) || !hasSelection()) {
      flashStatus('请先选中文字');
      return;
    }
    var sec = field.closest('.slide');
    commitPendingEdit();
    var before = sec ? captureSlideState(sec) : null;
    suppressPendingEdit = true;
    restoreSelection(field);
    try { document.execCommand('removeFormat', false, null); } catch (e) {}
    suppressPendingEdit = false;
    var target = alignTarget(field);
    if (target) {
      target.setAttribute('data-align', 'left');
      target.style.textAlign = '';
      if (!target.getAttribute('style')) target.removeAttribute('style');
    }
    if (sec) {
      markDirty(sec);
      if (before) pushHistory(sec, before, '清除格式');
    }
    rememberSelection();
  }
  function flashStatus(text) {
    if (saveState === 'error') {
      if (saveBtn) saveBtn.title = text;
    } else {
      setSaveState(saveState, text);
    }
    clearTimeout(flashTimer);
    flashTimer = setTimeout(function () { setSaveState(saveState); }, 1500);
  }
  function applySize(raw) {
    var n = Math.round(Number(raw) * 10) / 10;
    if (!isFinite(n) || n < 8 || n > 96) {
      flashStatus('字号需为 8–96');
      if (fmtSize && savedField) syncFmtbar(savedField);
      return false;
    }
    var ok = applyInline('fontSize', String(n));
    if (savedField) syncFmtbar(savedField);
    return ok;
  }
  function readSlideAnimations(section) {
    if (!section) return [];
    var raw = section.getAttribute('data-animations') || '';
    if (!raw) return [];
    try {
      var arr = JSON.parse(raw);
      if (!Array.isArray(arr)) return [];
      var out = [];
      arr.forEach(function (a) {
        if (!a || typeof a !== 'object' || !a.target) return;
        out.push({
          target: String(a.target),
          effect: String(a.effect || 'fade'),
          start: (a.start === 'withPrevious' || a.start === 'afterPrevious') ? a.start : 'onClick',
          duration: Math.max(0.2, Math.min(5, Number(a.duration) || 0.5))
        });
      });
      return out;
    } catch (e) { return []; }
  }
  function writeSlideAnimations(section, anims) {
    if (!section) return;
    var list = Array.isArray(anims) ? anims : [];
    if (list.length) {
      section.setAttribute('data-animations', JSON.stringify(list));
      section.removeAttribute('data-anim');
    } else {
      section.removeAttribute('data-animations');
    }
  }
  function findAnimTarget(section, target) {
    if (!section || !target) return null;
    var nodes = section.querySelectorAll('[data-anim-target]');
    for (var i = 0; i < nodes.length; i++) {
      if (nodes[i].getAttribute('data-anim-target') === target) return nodes[i];
    }
    return null;
  }
  function animKeyframes(effect) {
    if (effect === 'up') return [{ opacity: 0, transform: 'translateY(20px)' }, { opacity: 1, transform: 'translateY(0)' }];
    if (effect === 'left') return [{ opacity: 0, transform: 'translateX(-30px)' }, { opacity: 1, transform: 'translateX(0)' }];
    if (effect === 'right') return [{ opacity: 0, transform: 'translateX(30px)' }, { opacity: 1, transform: 'translateX(0)' }];
    if (effect === 'zoom') return [{ opacity: 0, transform: 'scale(.92)' }, { opacity: 1, transform: 'scale(1)' }];
    if (effect === 'wipe') return [{ clipPath: 'inset(0 100% 0 0)' }, { clipPath: 'inset(0 0 0 0)' }];
    return [{ opacity: 0 }, { opacity: 1 }];
  }
  function effectName(e) {
    var m = { fade: '淡入', up: '上浮', left: '从左滑入', right: '从右滑入', zoom: '缩放', wipe: '擦除' };
    return m[e] || String(e || '');
  }
  function startName(s) {
    var m = { onClick: '单击时', withPrevious: '与上一动画同时', afterPrevious: '上一动画之后' };
    return m[s] || '单击时';
  }
  function prefersReducedMotion() {
    try {
      return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    } catch (e) { return false; }
  }
  function clearSectionAnimations(section) {
    if (!section) return;
    section.classList.remove('p-anim-play');
    if (section._pAnims && section._pAnims.length) {
      section._pAnims.forEach(function (a) { try { a.cancel(); } catch (e) {} });
    }
    section._pAnims = [];
  }
  function playSlideAnimation(section) {
    if (!section) return;
    clearSectionAnimations(section);
    if (prefersReducedMotion()) return;
    var anims = readSlideAnimations(section);
    if (anims.length) {
      var prevStart = 0, prevEnd = 0, list = [];
      anims.forEach(function (a, idx) {
        var duration = Math.max(0.2, Math.min(5, Number(a.duration) || 0.5));
        var delay = 0;
        if (idx > 0) {
          if (a.start === 'withPrevious') delay = prevStart;
          else if (a.start === 'afterPrevious') delay = prevEnd;
          else delay = prevEnd + 180;
        }
        prevStart = delay;
        prevEnd = delay + duration * 1000;
        var el = findAnimTarget(section, a.target);
        if (!el) return;
        try {
          var wa = el.animate(animKeyframes(a.effect), {
            duration: Math.round(duration * 1000), delay: Math.round(delay),
            easing: 'ease', fill: 'both'
          });
          list.push(wa);
          (function (anim) {
            anim.finished.then(function () {
              try { anim.cancel(); } catch (e) {}
            }).catch(function () {});
          })(wa);
        } catch (e) {}
      });
      section._pAnims = list;
      return;
    }
    var legacy = section.getAttribute('data-anim') || '';
    if (!legacy || legacy === 'none') return;
    var kids = section.querySelectorAll('.s-content > *, .p-extra');
    Array.prototype.forEach.call(kids, function (el, i) {
      el.style.setProperty('--p-i', String(i));
    });
    void section.offsetWidth;
    section.classList.add('p-anim-play');
  }
  function playSingleAnimation(section, entry) {
    if (!section || !entry || prefersReducedMotion()) return;
    clearSectionAnimations(section);
    var el = findAnimTarget(section, entry.target);
    if (!el) return;
    try {
      var a = el.animate(animKeyframes(entry.effect), {
        duration: Math.round(Math.max(0.2, Math.min(5, Number(entry.duration) || 0.5)) * 1000),
        easing: 'ease', fill: 'both'
      });
      section._pAnims = [a];
      a.finished.then(function () { try { a.cancel(); } catch (e) {} }).catch(function () {});
    } catch (e) {}
  }
  function shortLine(s, n) {
    s = String(s || '').replace(/\s+/g, ' ').trim();
    return s.length > n ? s.slice(0, n) + '…' : s;
  }
  function animTargetLabel(el, id) {
    if (!el) return id || '';
    if (id === 'title') {
      var t = oneLine(el);
      return '标题' + (t ? '：' + shortLine(t, 18) : '');
    }
    if (id && id.indexOf('block:') === 0) {
      if (el.classList.contains('p-bullets-wrap') || el.classList.contains('p-list')) {
        var first = el.querySelector('.p-li-text') || el.querySelector('li');
        var ft = first ? oneLine(first) : '';
        return '要点列表' + (ft ? '：' + shortLine(ft, 14) : '');
      }
      if (el.classList.contains('p-table-wrap')) return '表格';
      if (el.classList.contains('p-figure')) return '图表';
      if (el.classList.contains('p-note')) {
        var nt = oneLine(el);
        return '说明' + (nt ? '：' + shortLine(nt, 16) : '');
      }
      var t2 = oneLine(el);
      return '正文' + (t2 ? '：' + shortLine(t2, 18) : '');
    }
    if (id && id.indexOf('extra:') === 0) {
      var typ = el.getAttribute('data-el-type');
      if (typ === 'image') {
        var img = el.querySelector('img');
        var alt = img ? (img.getAttribute('alt') || '') : '';
        return '图片' + (alt ? '：' + shortLine(alt, 16) : '');
      }
      var ce = el.querySelector('.p-extra-text');
      var xt = ce ? oneLine(ce) : '';
      return '文本框' + (xt ? '：' + shortLine(xt, 16) : '');
    }
    return id || '';
  }
  function selectAnimTarget(target) {
    var sec = slides[cur];
    if (!sec) return;
    selectedAnimTarget = target || null;
    selectedAnimIndex = null;
    if (selectedAnimTarget) {
      var el = findAnimTarget(sec, selectedAnimTarget);
      if (!el) {
        selectedAnimTarget = null;
      } else {
        var anims = readSlideAnimations(sec);
        for (var i = 0; i < anims.length; i++) {
          if (anims[i].target === selectedAnimTarget) { selectedAnimIndex = i; break; }
        }
      }
    }
    renderAnimPane();
  }
  function renderAnimPane() {
    if (!animListEl) return;
    var section = slides[cur];
    var anims = readSlideAnimations(section);
    var legacy = section ? (section.getAttribute('data-anim') || '') : '';
    if (animCountEl) animCountEl.textContent = '当前页动画（' + anims.length + '）';
    if (selectedAnimIndex != null && (selectedAnimIndex < 0 || selectedAnimIndex >= anims.length)) {
      selectedAnimIndex = null;
    }
    if (selectedAnimTarget && section && !findAnimTarget(section, selectedAnimTarget)) {
      selectedAnimTarget = null;
      selectedAnimIndex = null;
    }
    var targetEl = selectedAnimTarget && section ? findAnimTarget(section, selectedAnimTarget) : null;
    if (animHintEl) {
      if (targetEl) {
        animHintEl.textContent = '已选择：' + animTargetLabel(targetEl, selectedAnimTarget) +
          (selectedAnimIndex != null ? '（已在列表中，可在下方修改效果）' : '，点「添加动画」加入列表');
        animHintEl.classList.add('sel');
      } else {
        animHintEl.textContent = '先点击页面中的标题、段落、要点、表格、文本框或图片，再点「添加动画」。';
        animHintEl.classList.remove('sel');
      }
    }
    animListEl.innerHTML = '';
    if (!anims.length) {
      var empty = document.createElement('div');
      empty.className = 'p-anim-empty';
      empty.textContent = '这一页还没有分项动画。点击页面里的一个部分，再点上方「添加动画」。';
      animListEl.appendChild(empty);
      if (legacy && legacy !== 'none') {
        var note = document.createElement('div');
        note.className = 'p-anim-legacy';
        note.textContent = '此页保留了旧版整页动画（' + effectName(legacy) +
          '）；为单个部分添加动画后，将改为按窗格逐项播放。';
        animListEl.appendChild(note);
      }
    } else {
      anims.forEach(function (a, idx) {
        var row = document.createElement('div');
        row.className = 'p-anim-row' + (selectedAnimIndex === idx ? ' sel' : '');
        row.setAttribute('data-anim-row', String(idx));
        var order = document.createElement('span');
        order.className = 'p-anim-order';
        order.textContent = String(idx + 1);
        var main = document.createElement('div');
        main.className = 'p-anim-row-main';
        var title = document.createElement('div');
        title.className = 'p-anim-row-title';
        var tEl = findAnimTarget(section, a.target);
        title.textContent = tEl ? animTargetLabel(tEl, a.target) : '（已不存在的部分）';
        var sub = document.createElement('div');
        sub.className = 'p-anim-row-sub';
        sub.textContent = effectName(a.effect) + ' · ' + startName(a.start) + ' · ' +
          (Math.round(Number(a.duration) * 10) / 10).toFixed(1) + ' 秒';
        main.appendChild(title);
        main.appendChild(sub);
        var actions = document.createElement('div');
        actions.className = 'p-anim-row-actions';
        var up = document.createElement('button');
        up.type = 'button';
        up.className = 'p-anim-mini';
        up.textContent = '↑';
        up.title = '上移';
        up.setAttribute('aria-label', '上移');
        up.disabled = idx === 0;
        up.addEventListener('click', function (e) {
          e.stopPropagation();
          moveAnimation(idx, -1);
        });
        var down = document.createElement('button');
        down.type = 'button';
        down.className = 'p-anim-mini';
        down.textContent = '↓';
        down.title = '下移';
        down.setAttribute('aria-label', '下移');
        down.disabled = idx === anims.length - 1;
        down.addEventListener('click', function (e) {
          e.stopPropagation();
          moveAnimation(idx, 1);
        });
        var del = document.createElement('button');
        del.type = 'button';
        del.className = 'p-anim-mini';
        del.textContent = '×';
        del.title = '删除动画';
        del.setAttribute('aria-label', '删除动画');
        del.addEventListener('click', function (e) {
          e.stopPropagation();
          selectedAnimIndex = idx;
          deleteSelectedAnimation();
        });
        actions.appendChild(up);
        actions.appendChild(down);
        actions.appendChild(del);
        row.appendChild(order);
        row.appendChild(main);
        row.appendChild(actions);
        row.addEventListener('click', function () { selectAnimationAt(idx); });
        animListEl.appendChild(row);
      });
    }
    if (animEditEl) {
      if (selectedAnimIndex != null && anims[selectedAnimIndex]) {
        var curA = anims[selectedAnimIndex];
        animEditEl.hidden = false;
        if (animEffectEl) animEffectEl.value = curA.effect;
        if (animStartEl) animStartEl.value = curA.start;
        if (animDurationEl) animDurationEl.value = String(curA.duration);
        if (animDeleteBtn) animDeleteBtn.disabled = false;
      } else {
        animEditEl.hidden = true;
        if (animDeleteBtn) animDeleteBtn.disabled = true;
      }
    }
    if (animPanePlay) animPanePlay.disabled = !section || (!anims.length && !(legacy && legacy !== 'none'));
    if (animAddBtn) animAddBtn.disabled = !selectedAnimTarget;
    if (section) {
      Array.prototype.forEach.call(section.querySelectorAll('.p-anim-selected'), function (el) {
        el.classList.remove('p-anim-selected');
      });
      var visible = activeSideTab === 'anim' && body.classList.contains('p-ai-open');
      if (visible && selectedAnimTarget) {
        var selEl = findAnimTarget(section, selectedAnimTarget);
        if (selEl) selEl.classList.add('p-anim-selected');
      }
    }
  }
  function selectAnimationAt(idx) {
    var sec = slides[cur];
    var anims = readSlideAnimations(sec);
    if (!anims[idx]) return;
    selectedAnimIndex = idx;
    selectedAnimTarget = anims[idx].target;
    renderAnimPane();
  }
  function addAnimationForSelected() {
    if (!canEdit || previewMode) return;
    var sec = slides[cur];
    if (!sec) return;
    if (!selectedAnimTarget) {
      flashStatus('请先点击页面中的一个部分');
      return;
    }
    var el = findAnimTarget(sec, selectedAnimTarget);
    if (!el) {
      selectedAnimTarget = null;
      renderAnimPane();
      flashStatus('选中的部分已不存在');
      return;
    }
    var anims = readSlideAnimations(sec);
    for (var i = 0; i < anims.length; i++) {
      if (anims[i].target === selectedAnimTarget) {
        selectedAnimIndex = i;
        renderAnimPane();
        flashStatus('该部分已有动画');
        return;
      }
    }
    if (anims.length >= 20) {
      flashStatus('每页最多设置 20 个动画');
      return;
    }
    commitPendingEdit();
    var before = captureSlideState(sec);
    anims.push({ target: selectedAnimTarget, effect: 'fade', start: 'onClick', duration: 0.5 });
    writeSlideAnimations(sec, anims);
    selectedAnimIndex = anims.length - 1;
    markDirty(sec);
    pushHistory(sec, before, '添加动画');
    renderAnimPane();
    playSingleAnimation(sec, anims[anims.length - 1]);
  }
  function deleteSelectedAnimation() {
    var sec = slides[cur];
    if (!sec) return;
    var anims = readSlideAnimations(sec);
    if (selectedAnimIndex == null || !anims[selectedAnimIndex]) return;
    commitPendingEdit();
    var before = captureSlideState(sec);
    var idx = selectedAnimIndex;
    anims.splice(idx, 1);
    writeSlideAnimations(sec, anims);
    if (anims.length) {
      selectedAnimIndex = Math.min(idx, anims.length - 1);
      selectedAnimTarget = anims[selectedAnimIndex].target;
    } else {
      selectedAnimIndex = null;
    }
    markDirty(sec);
    pushHistory(sec, before, '删除动画');
    renderAnimPane();
  }
  function moveAnimation(idx, delta) {
    var sec = slides[cur];
    var anims = readSlideAnimations(sec);
    var to = idx + delta;
    if (to < 0 || to >= anims.length) return;
    commitPendingEdit();
    var before = captureSlideState(sec);
    var tmp = anims[idx];
    anims[idx] = anims[to];
    anims[to] = tmp;
    if (selectedAnimIndex === idx) selectedAnimIndex = to;
    else if (selectedAnimIndex === to) selectedAnimIndex = idx;
    writeSlideAnimations(sec, anims);
    markDirty(sec);
    pushHistory(sec, before, '调整动画顺序');
    renderAnimPane();
  }
  function updateSelectedAnimation(patch) {
    var sec = slides[cur];
    if (!sec) return;
    var anims = readSlideAnimations(sec);
    if (selectedAnimIndex == null || !anims[selectedAnimIndex]) return;
    commitPendingEdit();
    var before = captureSlideState(sec);
    var a = anims[selectedAnimIndex];
    Object.keys(patch || {}).forEach(function (k) { a[k] = patch[k]; });
    writeSlideAnimations(sec, anims);
    markDirty(sec);
    pushHistory(sec, before, '修改动画');
    renderAnimPane();
  }
  function syncSideButtons() {
    var open = body.classList.contains('p-ai-open');
    if (aiToggle) {
      aiToggle.classList.toggle('on', open && activeSideTab === 'ai');
      aiToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
  }
  function setSidebarTab(tab) {
    activeSideTab = tab === 'anim' ? 'anim' : 'ai';
    if (tabAi) {
      tabAi.classList.toggle('on', activeSideTab === 'ai');
      tabAi.setAttribute('aria-selected', activeSideTab === 'ai' ? 'true' : 'false');
      tabAi.tabIndex = activeSideTab === 'ai' ? 0 : -1;
    }
    if (tabAnim) {
      tabAnim.classList.toggle('on', activeSideTab === 'anim');
      tabAnim.setAttribute('aria-selected', activeSideTab === 'anim' ? 'true' : 'false');
      tabAnim.tabIndex = activeSideTab === 'anim' ? 0 : -1;
    }
    if (paneAi) paneAi.hidden = activeSideTab !== 'ai';
    if (paneAnim) paneAnim.hidden = activeSideTab !== 'anim';
    syncSideButtons();
    if (activeSideTab === 'anim') {
      renderAnimPane();
    } else {
      Array.prototype.forEach.call(root.querySelectorAll('.p-anim-selected'), function (el) {
        el.classList.remove('p-anim-selected');
      });
    }
  }
  function setSidebar(open, tab, focus) {
    if (!aiPanel) return;
    if (open) {
      if (previewMode) setPreview(false);
      applyAiOpen(true, false);
      if (tab) setSidebarTab(tab);
      if (focus && activeSideTab === 'ai' && aiInput) aiInput.focus();
    } else {
      applyAiOpen(false, false);
    }
  }
  function bindAnimationPane() {
    if (tabAi) tabAi.addEventListener('click', function () { setSidebarTab('ai'); });
    if (tabAnim) tabAnim.addEventListener('click', function () { setSidebarTab('anim'); });
    if (tabList) tabList.addEventListener('keydown', function (e) {
      var tabs = [tabAi, tabAnim].filter(Boolean);
      var idx = tabs.indexOf(document.activeElement);
      if (idx < 0) return;
      var nextIdx = -1;
      if (e.key === 'ArrowRight' || e.key === 'ArrowDown') nextIdx = (idx + 1) % tabs.length;
      else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') nextIdx = 0;
      else if (e.key === 'End') nextIdx = tabs.length - 1;
      if (nextIdx < 0) return;
      e.preventDefault();
      tabs[nextIdx].focus();
      setSidebarTab(nextIdx === 1 ? 'anim' : 'ai');
    });
    if (animPanePlay) animPanePlay.addEventListener('click', function () {
      playSlideAnimation(slides[cur]);
    });
    if (animAddBtn) animAddBtn.addEventListener('click', addAnimationForSelected);
    if (animDeleteBtn) animDeleteBtn.addEventListener('click', deleteSelectedAnimation);
    if (animEffectEl) animEffectEl.addEventListener('change', function () {
      updateSelectedAnimation({ effect: animEffectEl.value });
      var sec = slides[cur];
      var anims = readSlideAnimations(sec);
      if (selectedAnimIndex != null && anims[selectedAnimIndex]) {
        playSingleAnimation(sec, anims[selectedAnimIndex]);
      }
    });
    if (animStartEl) animStartEl.addEventListener('change', function () {
      updateSelectedAnimation({ start: animStartEl.value });
    });
    if (animDurationEl) animDurationEl.addEventListener('change', function () {
      var v = Math.max(0.2, Math.min(5, Number(animDurationEl.value) || 0.5));
      updateSelectedAnimation({ duration: Math.round(v * 10) / 10 });
    });
  }
  function extraNewId(section) {
    var id;
    do { id = 'el_' + Math.random().toString(36).slice(2, 12); }
    while (section && section.querySelector('[data-el-id="' + id + '"]'));
    return id;
  }
  function appendExtraControls(box) {
    var bar = document.createElement('div');
    bar.className = 'p-extra-bar';
    var move = document.createElement('button');
    move.type = 'button';
    move.className = 'p-extra-move';
    move.setAttribute('data-act', 'move-extra');
    move.setAttribute('aria-label', '拖动移动');
    move.title = '拖动移动';
    move.textContent = '✥ 拖动';
    var del = document.createElement('button');
    del.type = 'button';
    del.className = 'p-extra-del';
    del.setAttribute('data-act', 'del-extra');
    del.setAttribute('aria-label', '删除插入元素');
    del.title = '删除';
    del.textContent = '× 删除';
    bar.appendChild(move);
    if (box.getAttribute && box.getAttribute('data-el-type') === 'image') {
      var replace = document.createElement('button');
      replace.type = 'button';
      replace.className = 'p-extra-replace';
      replace.setAttribute('data-act', 'replace-extra');
      replace.setAttribute('aria-label', '替换图片');
      replace.title = '替换图片';
      replace.textContent = '↻ 换图';
      bar.appendChild(replace);
    }
    bar.appendChild(del);
    var resize = document.createElement('span');
    resize.className = 'p-extra-resize';
    resize.setAttribute('data-act', 'resize-extra');
    resize.setAttribute('role', 'button');
    resize.setAttribute('tabindex', '0');
    resize.setAttribute('aria-label', '拖动缩放');
    resize.title = '拖动缩放';
    resize.textContent = '↘';
    box.appendChild(bar);
    box.appendChild(resize);
  }
  function applyBox(box, x, y, w, h) {
    x = Math.round(Math.max(0, Math.min(100, x)) * 100) / 100;
    y = Math.round(Math.max(0, Math.min(100, y)) * 100) / 100;
    w = Math.round(Math.max(4, Math.min(100, w)) * 100) / 100;
    h = Math.round(Math.max(3, Math.min(100, h)) * 100) / 100;
    if (x + w > 100) w = Math.round((100 - x) * 100) / 100;
    if (y + h > 100) h = Math.round((100 - y) * 100) / 100;
    box.setAttribute('data-x', String(x));
    box.setAttribute('data-y', String(y));
    box.setAttribute('data-w', String(w));
    box.setAttribute('data-h', String(h));
    box.style.left = x + '%';
    box.style.top = y + '%';
    box.style.width = w + '%';
    box.style.height = h + '%';
  }
  function insertTextbox() {
    if (!canEdit || previewMode) return;
    var sec = slides[cur];
    if (!sec) return;
    if (sec.querySelectorAll('.p-extra').length >= 8) {
      flashStatus('每页最多插入 8 个元素');
      return;
    }
    var stage = sec.querySelector('.s-stage');
    if (!stage) return;
    commitPendingEdit();
    var before = captureSlideState(sec);
    var box = document.createElement('div');
    box.className = 'p-extra p-extra-textbox';
    var newId = extraNewId(sec);
    box.setAttribute('data-el-id', newId);
    box.setAttribute('data-el-type', 'textbox');
    box.setAttribute('data-anim-target', 'extra:' + newId);
    var content = document.createElement('div');
    content.className = 'p-extra-text';
    content.setAttribute('contenteditable', 'true');
    content.setAttribute('spellcheck', 'false');
    content.setAttribute('data-maxlen', '700');
    content.setAttribute('data-placeholder', '点击输入文本');
    content.setAttribute('data-align', 'left');
    box.appendChild(content);
    appendExtraControls(box);
    var hPct = Math.max(7, Math.min(24, (64 / Math.max(1, stage.clientHeight)) * 100));
    applyBox(box, 34, 32, 32, Math.round(hPct * 10) / 10);
    stage.appendChild(box);
    selectAnimTarget('extra:' + newId);
    content.focus();
    markDirty(sec);
    pushHistory(sec, before, '插入文本框');
  }
  function addImageElement(dataUrl, name, naturalW, naturalH) {
    var sec = slides[cur];
    if (!sec) return;
    if (sec.querySelectorAll('.p-extra').length >= 8) {
      flashStatus('每页最多插入 8 个元素');
      return;
    }
    var stage = sec.querySelector('.s-stage');
    if (!stage) return;
    commitPendingEdit();
    var before = captureSlideState(sec);
    var rect = stage.getBoundingClientRect();
    var aspect = (naturalW && naturalH) ? (naturalW / naturalH) : 1;
    var wPct = 30;
    var hPct = (rect.width * wPct / 100) * (1 / aspect) / Math.max(1, rect.height) * 100;
    if (hPct > 48) {
      hPct = 48;
      wPct = (rect.height * hPct / 100) * aspect / Math.max(1, rect.width) * 100;
    }
    wPct = Math.max(8, Math.min(70, wPct));
    hPct = Math.max(6, Math.min(60, hPct));
    var x = Math.max(0, Math.min(100 - wPct, (100 - wPct) * 0.55));
    var y = Math.max(0, Math.min(100 - hPct, (100 - hPct) * 0.48));
    var box = document.createElement('div');
    box.className = 'p-extra p-extra-image';
    var imgId = extraNewId(sec);
    box.setAttribute('data-el-id', imgId);
    box.setAttribute('data-el-type', 'image');
    box.setAttribute('data-anim-target', 'extra:' + imgId);
    var img = document.createElement('img');
    img.src = dataUrl;
    img.alt = name || 'image';
    img.draggable = false;
    box.appendChild(img);
    appendExtraControls(box);
    applyBox(box, x, y, wPct, hPct);
    stage.appendChild(box);
    selectAnimTarget('extra:' + imgId);
    markDirty(sec);
    pushHistory(sec, before, '插入图片');
  }
  function replaceExtraImage(box, dataUrl, name, w, h) {
    var sec = box && box.closest('.slide');
    if (!sec) return;
    var img = box.querySelector('img');
    if (!img) { flashStatus('原图片已不存在'); return; }
    commitPendingEdit();
    var before = captureSlideState(sec);
    img.src = dataUrl;
    img.alt = name || 'image';
    markDirty(sec);
    pushHistory(sec, before, '替换图片');
  }
  function readImageFile(file, onReady) {
    if (!file) return;
    if (!/^image\/(png|jpeg|webp|gif)$/i.test(file.type || '')) {
      flashStatus('仅支持 PNG / JPG / WebP / GIF 图片');
      return;
    }
    if (file.size > 12 * 1024 * 1024) {
      flashStatus('图片文件过大');
      return;
    }
    var reader = new FileReader();
    reader.onerror = function () { flashStatus('读取图片失败'); };
    reader.onload = function () {
      var dataUrl = String(reader.result || '');
      var img = new Image();
      img.onload = function () {
        var out = dataUrl;
        var w = img.naturalWidth || img.width || 0;
        var h = img.naturalHeight || img.height || 0;
        var needResize = (w > 1600 || h > 1200 || dataUrl.length > 2.4 * 1024 * 1024);
        if (needResize && String(file.type || '').toLowerCase() !== 'image/gif') {
          try {
            var scale = Math.min(1, 1600 / Math.max(1, w), 1200 / Math.max(1, h));
            var cw = Math.max(1, Math.round(w * scale));
            var ch = Math.max(1, Math.round(h * scale));
            var canvas = document.createElement('canvas');
            canvas.width = cw;
            canvas.height = ch;
            var ctx = canvas.getContext('2d');
            ctx.drawImage(img, 0, 0, cw, ch);
            var jpeg = canvas.toDataURL('image/jpeg', 0.86);
            if (jpeg.length < out.length) out = jpeg;
          } catch (e) {}
        }
        if (out.length > 4 * 1024 * 1024) {
          flashStatus('图片过大（单张最大 3MB）');
          return;
        }
        if (onReady) onReady(out, file.name || 'image', w, h);
        else addImageElement(out, file.name || 'image', w, h);
      };
      img.onerror = function () { flashStatus('无法识别这个图片文件'); };
      img.src = dataUrl;
    };
    reader.readAsDataURL(file);
  }
  function bindFmtbar() {
    if (!fmtbar) return;
    fmtbar.addEventListener('mousedown', function () { rememberSelection(); }, true);
    [fmtBold, fmtItalic, fmtUnderline, fmtStrike,
     fmtAlignLeft, fmtAlignCenter, fmtAlignRight, fmtClear,
     undoBtn, redoBtn, insertTextBtn, insertImageBtn].forEach(function (btn) {
      if (btn) btn.addEventListener('mousedown', function (e) { e.preventDefault(); });
    });
    if (undoBtn) undoBtn.addEventListener('click', undo);
    if (redoBtn) redoBtn.addEventListener('click', redo);
    if (fmtBold) fmtBold.addEventListener('click', function () { applyInline('bold'); });
    if (fmtItalic) fmtItalic.addEventListener('click', function () { applyInline('italic'); });
    if (fmtUnderline) fmtUnderline.addEventListener('click', function () { applyInline('underline'); });
    if (fmtStrike) fmtStrike.addEventListener('click', function () { applyInline('strikeThrough'); });
    if (fmtFont) fmtFont.addEventListener('change', function () {
      if (fmtFont.value) applyInline('fontName', fmtFont.value);
    });
    if (fmtSize) {
      fmtSize.addEventListener('change', function () {
        if (fmtSize.value !== '') applySize(fmtSize.value);
      });
      fmtSize.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') {
          e.preventDefault();
          if (fmtSize.value !== '') applySize(fmtSize.value);
          fmtSize.blur();
        }
      });
    }
    if (insertTextBtn) insertTextBtn.addEventListener('click', insertTextbox);
    if (insertImageBtn && imgFile) insertImageBtn.addEventListener('click', function () {
      replaceBox = null;
      imgFile.click();
    });
    if (imgFile) imgFile.addEventListener('change', function () {
      var f = imgFile.files && imgFile.files[0];
      if (f) {
        if (replaceBox) {
          var targetBox = replaceBox;
          replaceBox = null;
          readImageFile(f, function (out, name, w, h) {
            replaceExtraImage(targetBox, out, name, w, h);
          });
        } else {
          readImageFile(f);
        }
      }
      imgFile.value = '';
    });
    if (fmtFore) {
      fmtFore.addEventListener('mousedown', function () { rememberSelection(); });
      fmtFore.addEventListener('change', function () {
        if (!fmtFore.value) return;
        if (fmtForeSw) fmtForeSw.style.background = fmtFore.value;
        applyInline('foreColor', fmtFore.value);
      });
    }
    if (fmtHilite) {
      fmtHilite.addEventListener('mousedown', function () { rememberSelection(); });
      fmtHilite.addEventListener('change', function () {
        if (!fmtHilite.value) return;
        if (fmtHiliteSw) fmtHiliteSw.style.background = fmtHilite.value;
        applyInline('hiliteColor', fmtHilite.value);
      });
    }
    if (fmtAlignLeft) fmtAlignLeft.addEventListener('click', function () { applyAlign('left'); });
    if (fmtAlignCenter) fmtAlignCenter.addEventListener('click', function () { applyAlign('center'); });
    if (fmtAlignRight) fmtAlignRight.addEventListener('click', function () { applyAlign('right'); });
    if (fmtClear) fmtClear.addEventListener('click', clearFormatting);
    document.addEventListener('selectionchange', rememberSelection);
    document.addEventListener('mouseup', rememberSelection);
    document.addEventListener('keyup', rememberSelection);
    setFmtEnabled(false);
    updateHistoryButtons();
  }

  function setSaveState(state, label) {
    saveState = state;
    if (!saveBtn) return;
    saveBtn.classList.remove('dirty', 'saving', 'error');
    if (state === 'dirty' || state === 'error' || state === 'saving') saveBtn.classList.add(state);
    saveBtn.setAttribute('data-state', state);
    var labels = { saved: '✓ 已保存', dirty: '未保存', saving: '保存中…', error: '保存失败 · 重试' };
    saveBtn.textContent = label || labels[state] || '✓ 已保存';
    saveBtn.title = state === 'error' ? '保存失败，点击重试' : '修改会自动保存到我的演示';
    saveBtn.tabIndex = state === 'error' ? 0 : -1;
    if (state !== 'error') saveBtn.removeAttribute('aria-label');
  }

  function pApi(url, opts) {
    opts = opts || {};
    var cfg = { method: (opts.method || 'GET').toUpperCase(), headers: {} };
    var meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) cfg.headers['X-CSRF-Token'] = meta.content;
    if (opts.body != null) {
      cfg.headers['Content-Type'] = 'application/json';
      cfg.body = JSON.stringify(opts.body);
    }
    return fetch(url, cfg).then(function (r) {
      var ct = r.headers.get('content-type') || '';
      var parsed = ct.indexOf('json') >= 0
        ? r.json().catch(function () { return {}; })
        : r.text();
      return parsed.then(function (data) {
        if (r.ok) return data;
        var msg = (data && data.error) || ('请求失败 ' + r.status);
        var err = new Error(msg);
        err.status = r.status;
        err.data = data;
        throw err;
      });
    }, function () { throw new Error('网络请求失败，请检查服务是否在运行'); });
  }

  function markDirty(section) {
    if (!canEdit || !section) return;
    var id = section.getAttribute('data-slide-id');
    var snap = snapshot(section);
    if (snap !== saved[id]) dirtySlides[id] = true;
    else delete dirtySlides[id];
    if (aiSlideLabel && section === slides[cur]) aiSlideLabel.textContent = currentSlideLabel();
    updateTocCurrent();
    if (Object.keys(dirtySlides).length) {
      setSaveState('dirty');
      scheduleSave();
    } else if (!inflight) {
      setSaveState('saved');
    }
  }

  function scheduleSave(ms) {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(function () { saveNow(); }, ms == null ? 650 : ms);
  }

  function saveNow() {
    clearTimeout(saveTimer);
    if (!canEdit || !apiBase) return Promise.resolve(true);
    if (inflight) { pendingSave = true; return inflight; }
    var ids = Object.keys(dirtySlides);
    if (!ids.length) { setSaveState('saved'); return Promise.resolve(true); }
    var payload = {};
    var sent = {};
    ids.forEach(function (id) {
      var sec = findSlide(id);
      if (!sec) { delete dirtySlides[id]; return; }
      var data = collectSlide(sec);
      payload[id] = data;
      sent[id] = JSON.stringify(data);
    });
    if (!Object.keys(payload).length) { setSaveState('saved'); return Promise.resolve(true); }
    setSaveState('saving');
    inflight = pApi(apiBase, { method: 'PUT', body: { slides: payload } })
      .then(function () {
        Object.keys(sent).forEach(function (id) {
          saved[id] = sent[id];
          var sec = findSlide(id);
          if (sec) {
            sec.setAttribute('data-overridden', '1');
            if (snapshot(sec) === sent[id]) delete dirtySlides[id];
          }
        });
        inflight = null;
        var more = Object.keys(dirtySlides).length > 0 || pendingSave;
        pendingSave = false;
        if (more) { setSaveState('dirty'); scheduleSave(250); }
        else setSaveState('saved');
        return true;
      })
      .catch(function (err) {
        inflight = null;
        pendingSave = false;
        setSaveState('error', '保存失败');
        if (saveBtn) saveBtn.title = '保存失败：' + (err && err.message ? err.message : '请重试') + '（点击重试）';
        return false;
      });
    return inflight;
  }

  function flushSave() {
    return saveNow().then(function (ok) {
      if (!ok) return false;
      if (Object.keys(dirtySlides).length) return flushSave();
      return true;
    });
  }

  function enforceMax(el) {
    var max = parseInt(el.getAttribute('data-maxlen') || '0', 10);
    if (!max) return;
    var text = el.textContent || '';
    // 富文本里已有内联标签时不整段替换 textContent（否则会清掉格式），交给服务端按纯文本截断
    if (text.length > max && el.children.length === 0) {
      el.textContent = text.slice(0, max);
      try {
        var range = document.createRange();
        range.selectNodeContents(el);
        range.collapse(false);
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      } catch (e) {}
    }
  }

  function makeBulletLi() {
    var li = document.createElement('li');
    li.innerHTML = '<span class="p-li-text" contenteditable="true" spellcheck="false" ' +
      'data-maxlen="420" data-placeholder="要点"></span>' +
      '<button type="button" class="p-item-del" data-act="del-bullet" ' +
      'aria-label="删除要点" title="删除要点">×</button>';
    return li;
  }
  function focusBullet(li) {
    var sp = li && li.querySelector('.p-li-text');
    if (sp) sp.focus();
  }

  function setPreview(on) {
    if (!canEdit) return;
    if (on) commitPendingEdit();
    previewMode = !!on;
    body.classList.toggle('p-preview', previewMode);
    if (editToggle) {
      editToggle.textContent = previewMode ? '编辑' : '预览';
      editToggle.classList.toggle('on', previewMode);
      editToggle.setAttribute('aria-pressed', previewMode ? 'true' : 'false');
    }
    Array.prototype.forEach.call(
      root.querySelectorAll('.s-title, .p-text, .p-note, .p-li-text, .p-extra-text, .p-table td, ' +
        '.p-table th, .p-metric-label, .p-metric-value, .p-metric-sub, .s-eyebrow, .s-foot-main'),
      function (el) {
        if (previewMode) el.removeAttribute('contenteditable');
        else el.setAttribute('contenteditable', 'true');
      });
    if (previewMode) {
      hideMoveHandle();
      savedRange = null;
      savedField = null;
      setFmtEnabled(false);
      if (aiPanel && body.classList.contains('p-ai-open')) applyAiOpen(false, false);
      if (Object.keys(dirtySlides).length) saveNow();
      playSlideAnimation(slides[cur]);
    } else {
      Array.prototype.forEach.call(root.querySelectorAll('.slide'), function (s) {
        clearSectionAnimations(s);
      });
    }
    updateHistoryButtons();
  }

  function applyAiOpen(open, focus) {
    if (!aiPanel) return;
    body.classList.toggle('p-ai-open', !!open);
    syncSideButtons();
    try { localStorage.setItem('rekit-present-ai', open ? '1' : '0'); } catch (e) {}
    if (open && focus && activeSideTab === 'ai' && aiInput) aiInput.focus();
  }
  function setAiOpen(open, focus) {
    setSidebar(open, 'ai', focus);
  }

  function setAiBusy(busy) {
    aiBusy = !!busy;
    if (aiSend) {
      aiSend.disabled = aiBusy;
      aiSend.textContent = aiBusy ? '思考中…' : '发送';
    }
    if (paneAi) paneAi.setAttribute('aria-busy', aiBusy ? 'true' : 'false');
  }
  function removeAiEmpty() {
    var e = document.getElementById('p-ai-empty');
    if (e && e.parentNode) e.parentNode.removeChild(e);
    if (paneAi) paneAi.classList.remove('ai-empty');
  }
  function addAiMsg(role, text) {
    if (!aiMsgs) return null;
    removeAiEmpty();
    var div = document.createElement('div');
    div.className = 'p-ai-msg ' + role;
    if (role.indexOf('typing') >= 0) {
      div.setAttribute('role', 'status');
      div.setAttribute('aria-live', 'polite');
    }
    div.textContent = text;
    aiMsgs.appendChild(div);
    aiMsgs.scrollTop = aiMsgs.scrollHeight;
    return div;
  }
  function clearProposal() {
    aiProposal = null;
    if (aiProposalBox) {
      aiProposalBox.hidden = true;
      aiProposalBox.innerHTML = '';
    }
  }
  function discardProposal() { clearProposal(); }

  function showProposal(data, targetId, requestSnapshot) {
    if (!aiProposalBox) return;
    var idx = indexOfSlide(targetId);
    if (idx < 0) return;
    aiProposal = {
      slideId: targetId,
      snapshot: requestSnapshot,
      contentHtml: data.content_html || '',
      label: '第 ' + (idx + 1) + ' 页'
    };
    aiProposalBox.innerHTML = '';
    var head = document.createElement('div');
    head.className = 'p-ai-proposal-head';
    var title = document.createElement('b');
    title.textContent = '建议修改 · ' + aiProposal.label + (data.title ? ' · ' + data.title : '');
    var discard = document.createElement('button');
    discard.type = 'button';
    discard.textContent = '放弃';
    discard.onclick = discardProposal;
    head.appendChild(title);
    head.appendChild(discard);
    var preview = document.createElement('div');
    preview.className = 'p-ai-preview';
    preview.innerHTML = data.preview_html || '';
    var actions = document.createElement('div');
    actions.className = 'p-ai-proposal-actions';
    var apply = document.createElement('button');
    apply.type = 'button';
    apply.className = 'p-ai-apply';
    apply.id = 'p-ai-apply';
    apply.textContent = '应用到当前页';
    apply.onclick = applyProposal;
    var hint = document.createElement('span');
    hint.className = 'p-ai-hint';
    hint.textContent = '应用后自动保存，可撤销';
    actions.appendChild(apply);
    actions.appendChild(hint);
    aiProposalBox.appendChild(head);
    aiProposalBox.appendChild(preview);
    aiProposalBox.appendChild(actions);
    aiProposalBox.hidden = false;
  }

  function applyProposal() {
    if (!aiProposal) return;
    var target = findSlide(aiProposal.slideId);
    if (!target) { clearProposal(); return; }
    var currentSnap = snapshot(target);
    if (currentSnap !== aiProposal.snapshot) {
      if (!window.confirm('这一页在 AI 生成建议后已有改动，应用会覆盖这些改动。继续吗？')) return;
    }
    var contentEl = target.querySelector('[data-editable-content]');
    if (!contentEl) return;
    commitPendingEdit();
    var label = aiProposal.label;
    var before = captureSlideState(target);
    contentEl.innerHTML = aiProposal.contentHtml || '';
    hideMoveHandle();
    var idx = indexOfSlide(aiProposal.slideId);
    if (idx !== cur) show(idx);
    markDirty(target);
    pushHistory(target, before, 'AI 应用');
    renderApplied(label);
  }

  function renderApplied(label) {
    clearProposal();
    if (!aiProposalBox) return;
    var head = document.createElement('div');
    head.className = 'p-ai-proposal-head';
    var title = document.createElement('b');
    title.textContent = '已应用到 ' + label;
    var undoBtn = document.createElement('button');
    undoBtn.type = 'button';
    undoBtn.textContent = '撤销';
    undoBtn.title = '撤销上一步 (Ctrl/⌘+Z)';
    undoBtn.onclick = function () { clearProposal(); undo(); };
    head.appendChild(title);
    head.appendChild(undoBtn);
    var hint = document.createElement('div');
    hint.className = 'p-ai-hint';
    hint.textContent = '修改已写入当前页并自动保存；可用撤销 (Ctrl/⌘+Z) 恢复。';
    aiProposalBox.appendChild(head);
    aiProposalBox.appendChild(hint);
    aiProposalBox.hidden = false;
  }

  function aiSubmit() {
    if (!canEdit || !apiBase || !aiInput || aiBusy) return;
    var instruction = aiInput.value.trim();
    if (!instruction) { aiInput.focus(); return; }
    var sec = slides[cur];
    if (!sec) return;
    commitPendingEdit();
    var slideId = sec.getAttribute('data-slide-id');
    var current = collectSlide(sec);
    var history = aiHistory.slice(-8);
    addAiMsg('user', instruction);
    aiInput.value = '';
    aiHistory.push({ role: 'user', content: instruction });
    setAiBusy(true);
    var typing = addAiMsg('assistant typing', 'AI 正在思考…');
    pApi(apiBase + '/ai', {
      method: 'POST',
      body: { slide_id: slideId, slide: current, instruction: instruction, history: history }
    }).then(function (res) {
      if (typing && typing.parentNode) typing.parentNode.removeChild(typing);
      setAiBusy(false);
      var reply = (res && res.reply) || 'AI 没有返回说明。';
      aiHistory.push({ role: 'assistant', content: reply });
      addAiMsg('assistant', reply);
      if (res && res.updated && res.proposal) {
        showProposal(res.proposal, res.proposal.slide_id || slideId, JSON.stringify(current));
      }
      if (aiMsgs) aiMsgs.scrollTop = aiMsgs.scrollHeight;
    }).catch(function (err) {
      if (typing && typing.parentNode) typing.parentNode.removeChild(typing);
      setAiBusy(false);
      addAiMsg('error', 'AI 优化失败：' + (err && err.message ? err.message : '请稍后重试'));
      if (aiInput && !aiInput.value) aiInput.value = instruction;
      if (aiMsgs) aiMsgs.scrollTop = aiMsgs.scrollHeight;
    });
  }

  function slideTitleText(section) {
    return section ? oneLine(section.querySelector('.s-title')) : '';
  }
  function updateTocCurrent() {
    if (!slides[cur]) return;
    var t = slideTitleText(slides[cur]);
    if (tocCurrent) tocCurrent.textContent = t ? ' · ' + t : '';
    if (tocBtn) tocBtn.title = '页面目录 · 第 ' + (cur + 1) + ' 页' + (t ? '：' + t : '');
  }
  function buildTocMenu() {
    if (!tocMenu) return;
    tocMenu.innerHTML = '';
    slides.forEach(function (s, k) {
      var title = slideTitleText(s) || ('第 ' + (k + 1) + ' 页');
      var kicker = oneLine(s.querySelector('.s-eyebrow'));
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'p-toc-item' + (k === cur ? ' active' : '');
      b.setAttribute('role', 'menuitem');
      b.setAttribute('data-page', String(k));
      b.setAttribute('aria-label', '第 ' + (k + 1) + ' 页：' + title);
      if (k === cur) b.setAttribute('aria-current', 'page');
      var num = document.createElement('span');
      num.className = 'p-toc-num';
      num.textContent = (k + 1) + '.';
      var tt = document.createElement('span');
      tt.className = 'p-toc-title';
      tt.textContent = title;
      b.appendChild(num);
      b.appendChild(tt);
      if (kicker) {
        var kk = document.createElement('span');
        kk.className = 'p-toc-kicker';
        kk.textContent = kicker;
        b.appendChild(kk);
      }
      b.addEventListener('click', function () {
        show(k);
        setTocOpen(false);
      });
      tocMenu.appendChild(b);
    });
  }
  function setTocOpen(open) {
    if (!tocMenu || !tocBtn) return;
    if (open) buildTocMenu();
    tocMenu.hidden = !open;
    tocBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) {
      var active = tocMenu.querySelector('.p-toc-item.active');
      if (active && active.scrollIntoView) {
        try { active.scrollIntoView({ block: 'nearest' }); } catch (e) {}
      }
    }
  }
  function show(i) {
    if (!slides.length) return;
    commitPendingEdit();
    var nextCur = clamp(i);
    if (nextCur === cur) {
      // 同一页也刷新导航状态（初始化 / 撤销后）
    }
    cur = nextCur;
    slides.forEach(function (s, k) {
      s.classList.toggle('active', k === cur);
      if (k !== cur) clearSectionAnimations(s);
    });
    if (dotsBox && dotsBox.querySelectorAll('.p-dot').length) {
      Array.prototype.forEach.call(dotsBox.querySelectorAll('.p-dot'), function (d, k) {
        d.classList.toggle('on', k === cur);
        d.setAttribute('aria-current', k === cur ? 'true' : 'false');
      });
    }
    if (counter) counter.textContent = (cur + 1) + ' / ' + slides.length;
    if (bar) bar.style.width = ((cur + 1) / slides.length * 100) + '%';
    if (prevBtn) prevBtn.disabled = cur <= 0;
    if (nextBtn) nextBtn.disabled = cur >= slides.length - 1;
    if (noteInput) noteInput.value = draft[cur] || '';
    if (aiSlideLabel) aiSlideLabel.textContent = currentSlideLabel();
    updateTocCurrent();
    if (tocMenu && !tocMenu.hidden) buildTocMenu();
    setTocOpen(false);
    hideMoveHandle();
    savedRange = null;
    savedField = null;
    setFmtEnabled(false);
    selectedAnimTarget = null;
    selectedAnimIndex = null;
    renderAnimPane();
    if (!canEdit || previewMode) playSlideAnimation(slides[cur]);
    else if (slides[cur]) clearSectionAnimations(slides[cur]);
    try { history.replaceState(null, '', '#p' + (cur + 1)); } catch (e) {}
  }

  if (dotsBox) {
    if (slides.length > 10) {
      var moreDot = document.createElement('button');
      moreDot.type = 'button';
      moreDot.className = 'p-dots-more';
      moreDot.title = '共 ' + slides.length + ' 页，点击打开目录';
      moreDot.setAttribute('aria-label', '共 ' + slides.length + ' 页，打开页面目录');
      moreDot.textContent = '⋯ 共 ' + slides.length + ' 页';
      moreDot.addEventListener('click', function () { setTocOpen(true); });
      dotsBox.appendChild(moreDot);
    } else {
      slides.forEach(function (_, k) {
        var b = document.createElement('button');
        b.type = 'button'; b.className = 'p-dot';
        b.setAttribute('aria-label', '第 ' + (k + 1) + ' 页：' + (slideTitleText(slides[k]) || ''));
        b.onclick = function () { show(k); };
        dotsBox.appendChild(b);
      });
    }
  }
  function next() { if (cur < slides.length - 1) show(cur + 1); }
  function prev() { if (cur > 0) show(cur - 1); }
  if (prevBtn) prevBtn.addEventListener('click', prev);
  if (nextBtn) nextBtn.addEventListener('click', next);
  if (tocBtn) tocBtn.addEventListener('click', function (e) {
    e.stopPropagation();
    setTocOpen(tocMenu ? tocMenu.hidden : false);
  });
  if (tocMenu) tocMenu.addEventListener('click', function (e) { e.stopPropagation(); });
  if (tocWrap) tocWrap.addEventListener('click', function (e) { e.stopPropagation(); });
  function toggleFullscreen() {
    try {
      if (document.fullscreenElement) document.exitFullscreen();
      else if (document.documentElement.requestFullscreen) document.documentElement.requestFullscreen();
    } catch (e) {}
  }

  // 初始快照：用于判断本页是否真的改过，避免把未改的页也存成覆盖层
  slides.forEach(function (sec) {
    var id = sec.getAttribute('data-slide-id');
    if (id) saved[id] = snapshot(sec);
  });

  // 编辑输入与字数限制；文字输入按一次输入会话合并为一步撤销
  root.addEventListener('focusin', function (e) {
    if (!canEdit || previewMode || suppressPendingEdit) return;
    var t = e.target;
    if (!t || !t.isContentEditable || !t.closest) return;
    var sec = t.closest('.slide');
    if (!sec) return;
    startPendingEdit(sec);
  });
  root.addEventListener('focusout', function () {
    if (!canEdit || suppressPendingEdit) return;
    commitPendingEdit();
  });
  root.addEventListener('input', function (e) {
    var t = e.target;
    if (!canEdit || previewMode || !t || !t.closest) return;
    var sec = t.closest('.slide');
    if (!sec) return;
    if (t.closest && t.closest('.s-foot-main')) {
      sec._footEdited = true;
      var footW = t.closest('.s-foot');
      if (footW) footW.setAttribute('data-foot-override', '1');
    }
    if (t.hasAttribute && t.hasAttribute('data-maxlen')) enforceMax(t);
    if (!suppressPendingEdit) touchPendingEdit(sec);
    markDirty(sec);
  });

  // 添加 / 删除要点（固定模板的内容块结构不变，只增删 bullets 内的条目）
  root.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest ? e.target.closest('[data-act]') : null;
    if (!btn || !canEdit || previewMode) return;
    var act = btn.getAttribute('data-act');
    var sec = btn.closest('.slide');
    if (!sec) return;
    if (act === 'add-bullet') {
      var wrap = btn.closest('.p-bullets-wrap');
      var ul = wrap && wrap.querySelector('.p-list');
      if (!ul) return;
      if (ul.querySelectorAll('.p-li-text').length >= 8) {
        flashStatus('最多 8 条要点');
        return;
      }
      commitPendingEdit();
      var beforeAdd = captureSlideState(sec);
      var li = makeBulletLi();
      ul.appendChild(li);
      focusBullet(li);
      markDirty(sec);
      pushHistory(sec, beforeAdd, '添加要点');
      e.preventDefault();
    } else if (act === 'del-bullet') {
      var li2 = btn.closest('li');
      if (!li2) return;
      commitPendingEdit();
      var beforeDel = captureSlideState(sec);
      li2.parentNode.removeChild(li2);
      markDirty(sec);
      pushHistory(sec, beforeDel, '删除要点');
      e.preventDefault();
    } else if (act === 'del-extra') {
      var box = btn.closest('.p-extra');
      if (!box) return;
      var sec3 = box.closest('.slide');
      var extraTarget = 'extra:' + (box.getAttribute('data-el-id') || '');
      commitPendingEdit();
      var beforeExtra = sec3 ? captureSlideState(sec3) : null;
      box.parentNode.removeChild(box);
      if (sec3) {
        var anims3 = readSlideAnimations(sec3);
        var filtered3 = anims3.filter(function (a) { return a.target !== extraTarget; });
        if (filtered3.length !== anims3.length) writeSlideAnimations(sec3, filtered3);
        if (selectedAnimTarget === extraTarget) {
          selectedAnimTarget = null;
          selectedAnimIndex = null;
        }
        markDirty(sec3);
        pushHistory(sec3, beforeExtra, '删除插入元素');
        renderAnimPane();
      }
      e.preventDefault();
    } else if (act === 'replace-extra') {
      var boxR = btn.closest('.p-extra');
      if (!boxR || !imgFile) return;
      replaceBox = boxR;
      imgFile.click();
      e.preventDefault();
    }
  });

  // 点击页面中的某个部分（标题 / 段落 / 要点 / 表格 / 文本框 / 图片）时，选为动画目标
  root.addEventListener('click', function (e) {
    if (!canEdit || previewMode) return;
    var targetEl = e.target && e.target.closest ? e.target.closest('[data-anim-target]') : null;
    if (!targetEl || !root.contains(targetEl)) return;
    selectAnimTarget(targetEl.getAttribute('data-anim-target'));
    var layoutEl = e.target.closest('[data-layout-key]');
    if (layoutEl) showMoveHandle(layoutEl);
  });
  root.addEventListener('click', function (e) {
    if (!canEdit || previewMode) return;
    var link = e.target && e.target.closest ? e.target.closest('.slide a') : null;
    if (link) e.preventDefault();
  }, true);

  // 所有元素的自由移动：悬浮在任意元素上出现 ✥ 手柄，拖动手柄保存相对偏移
  function positionMoveHandle(el) {
    if (!moveHandle || !el || !document.contains(el)) return;
    var r = el.getBoundingClientRect();
    if (!r.width && !r.height) { moveHandle.hidden = true; return; }
    var card = el.closest('.slide') ? el.closest('.slide').querySelector('.s-paper') : null;
    var cr = card ? card.getBoundingClientRect() : null;
    var x = r.left - 10, y = r.top - 10;
    if (cr) {
      x = Math.max(cr.left - 2, Math.min(cr.right - 26, x));
      y = Math.max(cr.top - 2, Math.min(cr.bottom - 26, y));
    }
    moveHandle.style.left = Math.max(6, x) + 'px';
    moveHandle.style.top = Math.max(6, y) + 'px';
  }
  function showMoveHandle(el) {
    if (!canEdit || previewMode || !moveHandle || !el || !document.contains(el)) return;
    if (el.closest('.p-extra')) return;
    layoutHoverEl = el;
    moveHandle.hidden = false;
    positionMoveHandle(el);
  }
  function hideMoveHandle() {
    if (!moveHandle) return;
    if (dragState && dragState.mode === 'layout') return;
    moveHandle.hidden = true;
    layoutHoverEl = null;
  }
  function repositionMoveHandle() {
    if (!moveHandle || moveHandle.hidden) return;
    if (!layoutHoverEl || !document.contains(layoutHoverEl)) { hideMoveHandle(); return; }
    positionMoveHandle(layoutHoverEl);
  }
  function startLayoutDrag(e) {
    if (!canEdit || previewMode || !layoutHoverEl) return;
    var el = layoutHoverEl;
    var sec = el.closest('.slide');
    if (!el || !sec || !document.contains(el)) return;
    e.preventDefault();
    e.stopPropagation();
    commitPendingEdit();
    var parent = el.parentElement || sec;
    var pr = parent.getBoundingClientRect();
    if (!pr.width || !pr.height) pr = sec.getBoundingClientRect();
    var canvas = sec.querySelector('.s-paper') || sec;
    var cr = canvas.getBoundingClientRect();
    dragState = {
      mode: 'layout', el: el, sec: sec, parent: parent,
      parentW: Math.max(1, pr.width), parentH: Math.max(1, pr.height),
      rect: el.getBoundingClientRect(), canvasRect: cr,
      startX: e.clientX, startY: e.clientY,
      dx: parseFloat(el.style.getPropertyValue('--pdx')) || 0,
      dy: parseFloat(el.style.getPropertyValue('--pdy')) || 0,
      before: captureSlideState(sec)
    };
    document.body.classList.add('p-layout-dragging');
    if (moveHandle) moveHandle.style.cursor = 'grabbing';
    try { if (moveHandle && moveHandle.setPointerCapture) moveHandle.setPointerCapture(e.pointerId); } catch (err) {}
  }
  function initMoveHandle() {
    if (!canEdit || moveHandle) return;
    moveHandle = document.createElement('button');
    moveHandle.type = 'button';
    moveHandle.id = 'p-move-handle';
    moveHandle.className = 'p-move-handle';
    moveHandle.hidden = true;
    moveHandle.setAttribute('aria-label', '拖动移动位置');
    moveHandle.title = '拖动移动位置：按住手柄拖动';
    moveHandle.textContent = '✥';
    document.body.appendChild(moveHandle);
    moveHandle.addEventListener('pointerdown', startLayoutDrag);
    document.addEventListener('pointermove', function (e) {
      if (!canEdit || previewMode || dragState) return;
      var t = e.target;
      if (t && t.closest && t.closest('#p-move-handle')) return;
      if (t && t.closest && t.closest('.p-extra-bar, .p-extra-resize')) { hideMoveHandle(); return; }
      var el = t && t.closest ? t.closest('.slide [data-layout-key]') : null;
      if (el) showMoveHandle(el);
      else hideMoveHandle();
    });
    document.addEventListener('pointerdown', function (e) {
      if (!canEdit || dragState) return;
      var t = e.target;
      if (t && t.closest && (t.closest('#p-move-handle') || t.closest('.slide [data-layout-key]'))) return;
      hideMoveHandle();
    }, true);
    root.addEventListener('scroll', repositionMoveHandle, true);
    window.addEventListener('resize', repositionMoveHandle);
  }

  // 拖动插入的文本框 / 图片，或拖右下角手柄缩放
  root.addEventListener('pointerdown', function (e) {
    if (!canEdit || previewMode) return;
    var handle = e.target && e.target.closest
      ? e.target.closest('.p-extra-move, .p-extra-resize') : null;
    if (!handle) return;
    var box = handle.closest('.p-extra');
    var sec = box && box.closest('.slide');
    var stage = sec && sec.querySelector('.s-stage');
    if (!box || !sec || !stage) return;
    e.preventDefault();
    commitPendingEdit();
    dragState = {
      mode: handle.classList.contains('p-extra-resize') ? 'resize' : 'move',
      box: box, sec: sec, rect: stage.getBoundingClientRect(),
      before: captureSlideState(sec),
      startX: e.clientX, startY: e.clientY,
      x: parseFloat(box.getAttribute('data-x')) || 0,
      y: parseFloat(box.getAttribute('data-y')) || 0,
      w: parseFloat(box.getAttribute('data-w')) || 20,
      h: parseFloat(box.getAttribute('data-h')) || 10
    };
    try { if (handle.setPointerCapture) handle.setPointerCapture(e.pointerId); } catch (err) {}
  });
  window.addEventListener('pointermove', function (e) {
    if (!dragState) return;
    var st = dragState;
    if (st.mode === 'layout') {
      var dxPx = e.clientX - st.startX;
      var dyPx = e.clientY - st.startY;
      var keep = 24;
      var minLeft = st.canvasRect.left - st.rect.width + keep;
      var maxLeft = st.canvasRect.right - keep;
      var minTop = st.canvasRect.top - st.rect.height + keep;
      var maxTop = st.canvasRect.bottom - keep;
      var left = Math.max(minLeft, Math.min(maxLeft, st.rect.left + dxPx));
      var top = Math.max(minTop, Math.min(maxTop, st.rect.top + dyPx));
      var pdx = st.dx + (left - st.rect.left) / st.parentW * 100;
      var pdy = st.dy + (top - st.rect.top) / st.parentH * 100;
      st.el.style.setProperty('--pdx', String(Math.round(pdx * 100) / 100));
      st.el.style.setProperty('--pdy', String(Math.round(pdy * 100) / 100));
      return;
    }
    var rect = st.rect;
    if (!rect || !rect.width || !rect.height) return;
    var dx = (e.clientX - st.startX) / rect.width * 100;
    var dy = (e.clientY - st.startY) / rect.height * 100;
    var x = st.x, y = st.y, w = st.w, h = st.h;
    if (st.mode === 'move') {
      x = Math.max(0, Math.min(100 - w, st.x + dx));
      y = Math.max(0, Math.min(100 - h, st.y + dy));
    } else {
      w = Math.max(4, Math.min(100 - st.x, st.w + dx));
      h = Math.max(3, Math.min(100 - st.y, st.h + dy));
    }
    applyBox(st.box, x, y, w, h);
  });
  function endExtraDrag() {
    if (!dragState) return;
    var st = dragState;
    dragState = null;
    if (st.mode === 'layout') {
      document.body.classList.remove('p-layout-dragging');
      if (moveHandle) moveHandle.style.cursor = 'move';
      var dx = parseFloat(st.el.style.getPropertyValue('--pdx')) || 0;
      var dy = parseFloat(st.el.style.getPropertyValue('--pdy')) || 0;
      if (Math.abs(dx) < 0.005) st.el.style.removeProperty('--pdx');
      else st.el.style.setProperty('--pdx', String(Math.round(dx * 100) / 100));
      if (Math.abs(dy) < 0.005) st.el.style.removeProperty('--pdy');
      else st.el.style.setProperty('--pdy', String(Math.round(dy * 100) / 100));
      markDirty(st.sec);
      pushHistory(st.sec, st.before, '移动位置');
      if (moveHandle && !moveHandle.hidden && document.contains(st.el)) positionMoveHandle(st.el);
      return;
    }
    markDirty(st.sec);
    pushHistory(st.sec, st.before, st.mode === 'resize' ? '缩放元素' : '移动元素');
  }
  window.addEventListener('pointerup', endExtraDrag);
  window.addEventListener('pointercancel', endExtraDrag);

  // 粘贴时去掉外部格式，只保留纯文本
  root.addEventListener('paste', function (e) {
    if (!canEdit || previewMode) return;
    var t = e.target;
    if (!t || !t.isContentEditable) return;
    e.preventDefault();
    var text = '';
    try { text = (e.clipboardData || window.clipboardData).getData('text/plain') || ''; } catch (err) {}
    var sel = window.getSelection();
    if (!sel || !sel.rangeCount) return;
    var sec = t.closest('.slide');
    commitPendingEdit();
    var before = sec ? captureSlideState(sec) : null;
    var range = sel.getRangeAt(0);
    range.deleteContents();
    var node = document.createTextNode(text);
    range.insertNode(node);
    range.setStartAfter(node);
    range.collapse(true);
    sel.removeAllRanges();
    sel.addRange(range);
    if (sec) {
      markDirty(sec);
      pushHistory(sec, before, '粘贴文字');
    }
  });

  document.addEventListener('keydown', function (e) {
    var tag = (e.target && e.target.tagName || '').toLowerCase();
    var isField = !!(e.target && (e.target.isContentEditable || tag === 'textarea' ||
      tag === 'input' || tag === 'select'));
    var key = (e.key || '').toLowerCase();
    if ((e.ctrlKey || e.metaKey) && !e.altKey && canEdit && !previewMode &&
        (key === 'z' || key === 'y')) {
      var inRootEditable = !!(e.target && e.target.isContentEditable && root.contains(e.target));
      var inPanelField = !!(e.target && e.target.closest &&
        e.target.closest('#p-ai, #p-more-menu, #p-toc-menu, .p-modal, #p-fmtbar input, #p-fmtbar select'));
      if ((inRootEditable || !isField) && !inPanelField) {
        e.preventDefault();
        if (key === 'y' || e.shiftKey) redo();
        else undo();
        return;
      }
    }
    if (isField) {
      if (e.key === 'Escape') { if (e.target.blur) e.target.blur(); return; }
      if (e.target.isContentEditable && canEdit && !previewMode) {
        if (e.key === 'Enter' && e.target.classList.contains('s-title')) {
          e.preventDefault();
          return;
        }
        if (e.key === 'Enter' && !e.shiftKey && e.target.classList.contains('p-li-text')) {
          var li = e.target.closest('li');
          var ul = li && li.parentNode;
          var sec = e.target.closest('.slide');
          var wrap = e.target.closest('.p-bullets-wrap');
          if (ul && wrap && sec) {
            e.preventDefault();
            if (ul.querySelectorAll('.p-li-text').length >= 8) { e.target.blur(); return; }
            commitPendingEdit();
            var beforeBullet = captureSlideState(sec);
            var nli = makeBulletLi();
            ul.insertBefore(nli, li.nextSibling);
            focusBullet(nli);
            markDirty(sec);
            pushHistory(sec, beforeBullet, '添加要点');
          }
          return;
        }
      }
      return;
    }
    if (e.target && e.target.closest && e.target.closest('button, a, select, [role="button"]')) {
      // 只让空格 / 回车交给按钮本身；方向键仍用于翻页（点过「预览」后焦点常留在按钮上）
      if (e.key === ' ' || e.key === 'Enter') return;
    }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === 'ArrowRight' || e.key === 'PageDown' || e.key === ' ') { e.preventDefault(); next(); }
    else if (e.key === 'ArrowLeft' || e.key === 'PageUp') { e.preventDefault(); prev(); }
    else if (e.key === 'Home') { e.preventDefault(); show(0); }
    else if (e.key === 'End') { e.preventDefault(); show(slides.length - 1); }
    else if (e.key === '?') { e.preventDefault(); if (help) help.classList.toggle('on'); if (notes) notes.classList.remove('on'); }
    else if (e.key === 'p' || e.key === 'P') { e.preventDefault(); window.print(); }
    else if (e.key === 'n' || e.key === 'N') { e.preventDefault(); if (notes) { notes.classList.toggle('on'); if (help) help.classList.remove('on'); if (noteInput) noteInput.focus(); } }
    else if (e.key === 'Escape') {
      if (resetModal && !resetModal.hidden) { closeResetModal(); return; }
      if (tocMenu && !tocMenu.hidden) { setTocOpen(false); return; }
      if (moreMenu && !moreMenu.hidden) { setMoreOpen(false); return; }
      if (exportMenu && !exportMenu.hidden) { setExportOpen(false); return; }
      if (help && help.classList.contains('on')) { help.classList.remove('on'); return; }
      if (notes && notes.classList.contains('on')) { notes.classList.remove('on'); return; }
      if (previewMode) { setPreview(false); return; }
      if (aiPanel && body.classList.contains('p-ai-open')) { setSidebar(false); return; }
      if (document.fullscreenElement) { document.exitFullscreen(); return; }
      if (exitUrl) location.href = exitUrl;
    }
  });

  var exitBtn = document.getElementById('p-exit');
  if (exitBtn) exitBtn.onclick = function () {
    if (document.fullscreenElement) document.exitFullscreen();
    else if (exitUrl) location.href = exitUrl;
  };
  var fsBtn = document.getElementById('p-fullscreen');
  if (fsBtn) fsBtn.onclick = function () { setMoreOpen(false); toggleFullscreen(); };
  function setExportOpen(open) {
    if (!exportBtn || !exportMenu) return;
    if (open) { setMoreOpen(false); setTocOpen(false); }
    exportMenu.hidden = !open;
    exportBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    exportBtn.classList.toggle('on', !!open);
    if (exportWrap) exportWrap.classList.toggle('open', !!open);
  }
  function setMoreOpen(open) {
    if (!moreBtn || !moreMenu) return;
    if (open) { if (exportMenu) setExportOpen(false); setTocOpen(false); }
    moreMenu.hidden = !open;
    moreBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    moreBtn.classList.toggle('on', !!open);
  }
  if (moreBtn && moreMenu) {
    moreBtn.addEventListener('click', function (e) {
      e.stopPropagation();
      setMoreOpen(moreMenu.hidden);
    });
    moreMenu.addEventListener('click', function (e) { e.stopPropagation(); });
  }
  if (exportBtn && exportMenu) {
    exportBtn.addEventListener('click', function (e) {
      e.stopPropagation();
      setExportOpen(exportMenu.hidden);
    });
    exportMenu.addEventListener('click', function (e) {
      if (e.target && e.target.closest && e.target.closest('.p-export-item')) {
        setExportOpen(false);
      }
    });
  }
  if (exportPrint) exportPrint.addEventListener('click', function () {
    setExportOpen(false);
    window.print();
  });
  document.addEventListener('click', function (e) {
    var t = e.target;
    if (exportMenu && !exportMenu.hidden && !(t && t.closest && t.closest('#p-export'))) setExportOpen(false);
    if (moreMenu && !moreMenu.hidden && !(t && t.closest && t.closest('#p-more'))) setMoreOpen(false);
    if (tocMenu && !tocMenu.hidden && !(t && t.closest && t.closest('#p-toc-wrap'))) setTocOpen(false);
  });
  var helpBtn = document.getElementById('p-help-btn');
  if (helpBtn) helpBtn.onclick = function () {
    setMoreOpen(false);
    if (help) help.classList.toggle('on');
    if (notes) notes.classList.remove('on');
  };
  var notesBtn = document.getElementById('p-notes-btn');
  if (notesBtn) notesBtn.onclick = function () {
    setMoreOpen(false);
    if (notes) { notes.classList.toggle('on'); if (help) help.classList.remove('on'); if (noteInput) noteInput.focus(); }
  };
  if (noteInput) noteInput.addEventListener('input', function () { draft[cur] = noteInput.value; });

  // 重置整份模板 / 仅重置本页：自定义确认框说明影响范围
  function openResetModal() {
    if (!resetModal) return;
    modalReturnFocus = document.activeElement;
    var total = slides.length;
    var overridden = 0, dirty = 0;
    slides.forEach(function (s) {
      if (s.hasAttribute('data-overridden')) overridden++;
      var sid = s.getAttribute('data-slide-id');
      if (dirtySlides[sid]) dirty++;
    });
    var curSec = slides[cur];
    var curId = curSec ? curSec.getAttribute('data-slide-id') : '';
    var curChanged = !!(curSec && (curSec.hasAttribute('data-overridden') ||
      dirtySlides[curId] || (pendingEdit && pendingEdit.slideId === curId)));
    var modified = Math.max(overridden, dirty);
    if (resetDesc) {
      resetDesc.textContent = '当前演示共 ' + total + ' 页' +
        (modified ? '，其中 ' + modified + ' 页有已修改的内容' : '，尚未保存任何修改') +
        '。重置整份演示模板会丢弃全部已保存的修改，且不可撤销；只想还原这一页可选择「仅重置本页」。';
    }
    resetPageBtn.disabled = !curChanged;
    resetPageBtn.title = curChanged ? '丢弃第 ' + (cur + 1) + ' 页已保存或未保存的修改'
      : '当前页没有可重置的修改';
    resetAllBtn.disabled = false;
    resetModal.hidden = false;
    setTimeout(function () { if (resetCancelBtn) resetCancelBtn.focus(); }, 0);
  }
  function closeResetModal() {
    if (!resetModal || resetModal.hidden) return;
    resetModal.hidden = true;
    resetPageBtn.disabled = false;
    resetAllBtn.disabled = false;
    if (modalReturnFocus && modalReturnFocus.focus) {
      try { modalReturnFocus.focus(); } catch (e) {}
    }
    modalReturnFocus = null;
  }
  function applyServerSlide(target, payload) {
    if (!target) return;
    var contentEl = target.querySelector('[data-editable-content]');
    if (contentEl) contentEl.innerHTML = payload.content_html || '';
    var stage = target.querySelector('.s-stage');
    if (stage) {
      Array.prototype.forEach.call(stage.querySelectorAll('.p-extra'), function (el) {
        if (el.parentNode) el.parentNode.removeChild(el);
      });
      if (payload.extras_html) {
        var tmp = document.createElement('div');
        tmp.innerHTML = payload.extras_html;
        while (tmp.firstChild) stage.appendChild(tmp.firstChild);
      }
    }
    if (payload.animation) target.setAttribute('data-anim', payload.animation);
    else target.removeAttribute('data-anim');
    var anims = payload.animations;
    if (anims && anims.length) target.setAttribute('data-animations', JSON.stringify(anims));
    else target.removeAttribute('data-animations');
    if (typeof payload.kicker === 'string') {
      var eyebrowEl = target.querySelector('.s-eyebrow');
      if (eyebrowEl) eyebrowEl.textContent = payload.kicker;
    }
    var footWrapEl = target.querySelector('.s-foot');
    var footMainEl = target.querySelector('.s-foot-main');
    if (footMainEl && typeof payload.foot === 'string') {
      footMainEl.innerHTML = payload.foot;
    }
    if (footWrapEl) {
      if (payload.foot_override) footWrapEl.setAttribute('data-foot-override', '1');
      else footWrapEl.removeAttribute('data-foot-override');
    }
    target._footEdited = false;
    applyLayoutMap(target, null);
    hideMoveHandle();
  }
  function resetCurrentPage() {
    if (!apiBase || !canEdit) return;
    var sec = slides[cur];
    if (!sec) return;
    var id = sec.getAttribute('data-slide-id');
    if (!id) return;
    resetAllBtn.disabled = true;
    resetPageBtn.disabled = true;
    clearTimeout(saveTimer);
    commitPendingEdit();
    flushSave().then(function (ok) {
      if (ok === false) throw new Error('未保存的修改保存失败，请先重试保存');
      return pApi(apiBase, { method: 'DELETE', body: { slide_id: id } });
    }).then(function (res) {
      closeResetModal();
      var target = findSlide(id);
      if (!target) return;
      commitPendingEdit();
      var before = captureSlideState(target);
      applyServerSlide(target, (res && res.slide) || {});
      target.removeAttribute('data-overridden');
      saved[id] = snapshot(target);
      delete dirtySlides[id];
      savedRange = null;
      savedField = null;
      selectedAnimTarget = null;
      selectedAnimIndex = null;
      setFmtEnabled(false);
      renderAnimPane();
      markDirty(target);
      pushHistory(target, before, '重置本页');
    }).catch(function (err) {
      resetAllBtn.disabled = false;
      resetPageBtn.disabled = false;
      flashStatus('重置失败：' + (err && err.message ? err.message : '请稍后重试'));
    });
  }
  function resetWholeDeck() {
    if (!apiBase || !canEdit) return;
    resetAllBtn.disabled = true;
    resetPageBtn.disabled = true;
    clearTimeout(saveTimer);
    pendingSave = false;
    var wait = inflight || Promise.resolve(true);
    wait.catch(function () {}).then(function () {
      return pApi(apiBase, { method: 'DELETE' });
    }).then(function () {
      resetting = true;
      dirtySlides = {};
      closeResetModal();
      location.reload();
    }).catch(function (err) {
      resetAllBtn.disabled = false;
      resetPageBtn.disabled = false;
      flashStatus('重置失败：' + (err && err.message ? err.message : '请稍后重试'));
    });
  }
  if (moreResetPage) moreResetPage.addEventListener('click', function () {
    setMoreOpen(false);
    openResetModal();
  });
  if (moreResetAll) moreResetAll.addEventListener('click', function () {
    setMoreOpen(false);
    openResetModal();
  });
  if (resetCancelBtn) resetCancelBtn.addEventListener('click', closeResetModal);
  if (resetBack) resetBack.addEventListener('click', closeResetModal);
  if (resetPageBtn) resetPageBtn.addEventListener('click', resetCurrentPage);
  if (resetAllBtn) resetAllBtn.addEventListener('click', resetWholeDeck);
  if (resetModal) resetModal.addEventListener('keydown', function (e) {
    if (e.key !== 'Tab') return;
    var focusables = Array.prototype.filter.call(
      resetModal.querySelectorAll('button'), function (b) { return !b.disabled; });
    if (!focusables.length) return;
    var first = focusables[0], last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault(); last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault(); first.focus();
    }
  });

  // 底部工具条与保存
  if (saveBtn) saveBtn.addEventListener('click', function () {
    if (!canEdit) return;
    if (saveState === 'error') { setSaveState('dirty'); saveNow(); }
  });
  if (editToggle) editToggle.addEventListener('click', function () { setPreview(!previewMode); });
  if (aiToggle) aiToggle.addEventListener('click', function () {
    var open = body.classList.contains('p-ai-open');
    if (open && activeSideTab === 'ai') setSidebar(false);
    else setSidebar(true, 'ai', true);
  });
  if (aiClose) aiClose.addEventListener('click', function () { setSidebar(false); });
  if (aiForm) aiForm.addEventListener('submit', function (e) { e.preventDefault(); aiSubmit(); });
  if (aiInput) aiInput.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (aiForm && aiForm.requestSubmit) aiForm.requestSubmit();
      else if (!aiBusy) aiSubmit();
    }
  });
  if (aiMsgs) aiMsgs.addEventListener('click', function (e) {
    var chip = e.target && e.target.closest ? e.target.closest('.p-ai-chip') : null;
    if (!chip || !aiInput) return;
    if (aiBusy) return;
    var prompt = chip.getAttribute('data-prompt') || chip.textContent || '';
    aiInput.value = prompt;
    aiInput.focus();
    try { aiInput.setSelectionRange(prompt.length, prompt.length); } catch (err) {}
    aiInput.scrollTop = aiInput.scrollHeight;
  });
  if (aiInfoBtn && aiInfo) aiInfoBtn.addEventListener('click', function () {
    var open = aiInfo.hidden;
    aiInfo.hidden = !open;
    aiInfoBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
  });

  // 导出前先把未保存的修改落库，保证离线 HTML / PPTX 与页面一致
  Array.prototype.forEach.call(document.querySelectorAll('a.p-link[href]'), function (a) {
    a.addEventListener('click', function (e) {
      if (!canEdit || !Object.keys(dirtySlides).length) return;
      e.preventDefault();
      var href = a.href;
      flushSave().then(function (ok) { if (ok) window.location.href = href; });
    });
  });

  // 离开页面前提醒未保存（保存中或保存失败都提醒）
  window.addEventListener('beforeunload', function (e) {
    if (!canEdit || resetting) return;
    if (Object.keys(dirtySlides).length || inflight) {
      e.preventDefault();
      e.returnValue = '';
    }
  });

  bindFmtbar();
  bindAnimationPane();
  initMoveHandle();
  setSidebarTab('ai');
  // 恢复上次的 AI 侧栏开关状态
  if (canEdit && aiPanel) {
    try {
      var pref = localStorage.getItem('rekit-present-ai');
      if (pref === '0') applyAiOpen(false, false);
      else if (pref === '1') applyAiOpen(true, false);
    } catch (e) {}
  }

  var m = /^#p(\d+)$/.exec(location.hash || '');
  show(m ? Number(m[1]) - 1 : 0);
  updateHistoryButtons();
  setSaveState('saved');
  if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    document.documentElement.style.scrollBehavior = 'auto';
  }
})();
"""

def slide_content_html(slide, editable=False):
    """一页里可替换的内容区（空状态角标 + 标题 + 内容块），不含页脚与章节角标。"""
    slide = slide or {}
    layout = slide.get("layout") if isinstance(slide.get("layout"), dict) else {}
    empty = ('<span class="s-empty">暂无</span>' if slide.get("empty") else "")
    title_inner = _field_html(slide.get("title") or "", slide.get("title_html"))
    align_attrs = _align_attrs(slide.get("title_align"), editable, layout, "title")
    if editable:
        title = ('<h1 class="s-title" data-anim-target="title" data-edit="title" '
                 'contenteditable="true" spellcheck="false" data-maxlen="%d"%s '
                 'data-placeholder="点击编辑标题">%s</h1>'
                 % (EDIT_LIMITS["title"], align_attrs, title_inner))
    else:
        title = ('<h1 class="s-title" data-anim-target="title"%s>%s</h1>'
                 % (align_attrs, title_inner))
    body = _blocks_html(slide.get("blocks") or [], editable=editable, layout=layout)
    return "%s%s%s" % (empty, title, body)

def slide_state(slide, editable=True):
    """单页渲染载荷（用于「仅重置本页」后就地替换编辑器内容）。"""
    slide = slide or {}
    anim = slide.get("animation") or ""
    anims = slide.get("animations")
    return {
        "content_html": slide_content_html(slide, editable=editable),
        "extras_html": _extras_html(slide.get("elements") or [], editable=editable),
        "animation": anim if anim in ANIMATION_NAMES else "",
        "animations": anims if isinstance(anims, list) else [],
        "kicker": slide.get("kicker") or "",
        "foot": slide.get("foot") or "",
        "foot_override": bool(slide.get("foot_override")),
    }


def slides_markup(data, editable=False):
    parts = []
    for idx, s in enumerate((data or {}).get("slides") or []):
        anim = s.get("animation") or ""
        anim_attr = (' data-anim="%s"' % _esc(anim)) if anim in ANIMATION_NAMES else ""
        anims = s.get("animations")
        anims_attr = ""
        if isinstance(anims, list) and anims:
            anims_attr = ' data-animations="%s"' % _esc(
                json.dumps(anims, ensure_ascii=False))
        cover_cls = ""
        if s.get("id") == "cover":
            cover_cls = " s-cover"
            if not any(b.get("type") == "metrics" for b in (s.get("blocks") or [])):
                cover_cls += " s-cover-plain"
        if s.get("foot_override"):
            foot_main = s.get("foot") or ""
        else:
            foot_main = s.get("foot") or _esc((data or {}).get("title") or "")
        layout = s.get("layout") if isinstance(s.get("layout"), dict) else {}
        eyebrow_attrs = _layout_only_attrs(layout, "eyebrow")
        if editable:
            eyebrow_attrs += _edit_attrs(True, "章节标签", 60)
        foot_attrs = _layout_only_attrs(layout, "foot")
        if s.get("foot_override"):
            foot_attrs += ' data-foot-override="1"'
        foot_main_attrs = _edit_attrs(editable, "页脚文字", 160)
        parts.append(
            '<section class="slide%s%s" data-slide="%d" data-slide-id="%s"%s%s%s aria-label="%s">'
            '<div class="s-paper">'
            '<div class="s-eyebrow"%s>%s</div>'
            '<div class="s-stage">'
            '<div class="s-content" data-editable-content>%s</div>'
            '%s'
            '</div>'
            '<footer class="s-foot"%s><span class="s-foot-main"%s>%s</span>'
            '<span class="s-foot-page">%02d</span></footer>'
            '</div>'
            '</section>' % (
                " active" if idx == 0 else "", cover_cls, idx,
                _esc(s.get("id") or ("slide-%d" % idx)),
                ' data-overridden="1"' if s.get("overridden") else "",
                anim_attr, anims_attr,
                _esc(s.get("title") or ""), eyebrow_attrs, _esc(s.get("kicker") or ""),
                slide_content_html(s, editable=editable),
                _extras_html(s.get("elements") or [], editable=editable),
                foot_attrs, foot_main_attrs, foot_main, idx + 1))
    return "\n".join(parts)

def _shell(data, slides_html, offline=False):
    title = "%s · 组会汇报" % ((data or {}).get("title") or "演示")
    exit_url = "" if offline else ((data or {}).get("exit_url") or "")
    downloads = ""
    if not offline:
        downloads = ('<a class="btn-link" href="%s/offline.html" download>离线 HTML</a>'
                     % ("/project/%s/present" % data["id"] if data.get("kind") == "project"
                        else "/exp/%s/present" % data["id"]))
    dock = (
        '<div class="p-progress" id="p-progress"></div>'
        '<div class="p-deck" id="p-deck" data-exit="%s" data-editable="0" '
        'data-kind="%s" data-id="%s" data-api="">%s</div>'
        '<div class="p-help" id="p-help" role="dialog" aria-label="快捷键">'
        '<b>快捷键</b><br><kbd>←</kbd>/<kbd>→</kbd>/<kbd>空格</kbd> 翻页　'
        '<kbd>Home</kbd>/<kbd>End</kbd> 首尾　<kbd>Esc</kbd> 退出全屏 / 返回<br>'
        '<kbd>?</kbd> 快捷键　<kbd>n</kbd> 临时讲稿备注（不落库）　'
        '<kbd>p</kbd> 打印 / 另存 PDF</div>'
        '<div class="p-notes" id="p-notes" role="dialog" aria-label="讲稿备注">'
        '<p class="hint">本场演示的临时讲稿备注，只留在当前页面状态，不落库。</p>'
        '<textarea id="p-note-input" placeholder="写几句讲稿…"></textarea></div>'
        '<div class="p-bar" id="p-bar" role="toolbar" aria-label="演示控制">'
        '<button type="button" id="p-prev" title="上一页 (←)">‹ 上一页</button>'
        '<button type="button" id="p-next" title="下一页 (→)">下一页 ›</button>'
        '<span id="p-counter" class="p-counter" role="status" aria-live="polite" aria-atomic="true">1 / 1</span>'
        '<span class="p-dots" id="p-dots"></span>'
        '<div class="p-toc-wrap" id="p-toc-wrap">'
        '<button type="button" id="p-toc-btn" class="p-toc-btn" aria-haspopup="menu" aria-expanded="false" aria-controls="p-toc-menu" title="页面目录">目录<span id="p-toc-current" class="p-toc-current"></span></button>'
        '<div class="p-toc-menu" id="p-toc-menu" role="menu" aria-label="页面目录" hidden></div>'
        '</div>'
        '<span class="grow"></span>'
        '%s'
        '<button type="button" id="p-print" title="打印或另存为 PDF">打印 / PDF</button>'
        '<div class="p-more" id="p-more">'
        '<button type="button" class="p-more-btn" id="p-more-btn" aria-haspopup="true" aria-expanded="false" aria-controls="p-more-menu" title="更多操作">更多 ▾</button>'
        '<div class="p-more-menu" id="p-more-menu" role="menu" aria-label="更多操作" hidden>'
        '<button type="button" class="p-more-item" id="p-notes-btn" role="menuitem" title="临时讲稿备注（不落库）">备注<span>临时讲稿，不落库</span></button>'
        '<button type="button" class="p-more-item" id="p-help-btn" role="menuitem" title="快捷键">快捷键<span>键盘与编辑说明</span></button>'
        '<button type="button" class="p-more-item" id="p-fullscreen" role="menuitem" title="全屏">全屏<span>演示时隐藏浏览器界面</span></button>'
        '</div></div>'
        '<button type="button" id="p-exit" title="退出演示">退出</button>'
        '</div>' % (exit_url, _esc(data.get("kind") or ""), data.get("id") or "",
                    slides_html, downloads))
    return ('<!doctype html><html lang="zh"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s</title><style>%s</style></head><body>%s'
            '<script>%s</script></body></html>' % (
                _esc(title), PRESENT_CSS, dock, PRESENT_JS))


def offline_html(data):
    """离线单文件 HTML：内联 CSS / SVG / JS，无外链脚本 / 字体 / 样式。"""
    return _shell(data, slides_markup(data, editable=False), offline=True)


def _redact_string(s):
    if not isinstance(s, str):
        return s
    # 内嵌图片 data URL 是二进制 base64，不参与文本脱敏（避免误改图片字节）
    if s.startswith("data:image/"):
        return s
    s = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "[IP]", s)
    s = re.sub(r"/(?:Users|home)/[^/\s]+", "/[USER]", s)
    s = re.sub(r"/root/\.cache/[^\s]+", "[CACHE]", s)
    return s


def redact_data(data):
    """分享脱敏：递归清理字符串里的 IP / 用户路径 / 缓存路径。"""
    if isinstance(data, dict):
        return {k: redact_data(v) for k, v in data.items()}
    if isinstance(data, list):
        return [redact_data(x) for x in data]
    if isinstance(data, str):
        return _redact_string(data)
    return data


# -------------------- 可选 PPTX --------------------

class MissingDependency(RuntimeError):
    pass


def pptx_available():
    try:
        import pptx  # noqa: F401
        return True
    except Exception:
        return False


def _add_pptx_extras(slide, s, prs):
    """把用户插入的文本框 / 图片写入 PPTX 页（按舞台百分比近似映射到整页）。"""
    import base64
    import io as _io
    for el in s.get("elements") or []:
        typ = el.get("type")
        try:
            x = max(0.0, min(100.0, float(el.get("x") or 0))) / 100.0
            y = max(0.0, min(100.0, float(el.get("y") or 0))) / 100.0
            w = max(0.0, min(100.0, float(el.get("w") or 0))) / 100.0
            h = max(0.0, min(100.0, float(el.get("h") or 0))) / 100.0
        except (TypeError, ValueError):
            continue
        left = int(prs.slide_width * x)
        top = int(prs.slide_height * y)
        width = int(prs.slide_width * w)
        height = int(prs.slide_height * h)
        if typ == "textbox":
            box = slide.shapes.add_textbox(left, top, width, height)
            box.text_frame.word_wrap = True
            runs = _rich_runs(el.get("html"), el.get("text") or "")
            _fill_text_frame(box.text_frame, [(_clip_runs(runs, 700), 0, 16)],
                             align=el.get("align"))
        elif typ == "image":
            m = re.match(r"^data:image/[a-z]+;base64,(.+)$",
                         str(el.get("src") or ""), re.I)
            if not m:
                continue
            try:
                blob = base64.b64decode(re.sub(r"\s+", "", m.group(1)), validate=True)
                slide.shapes.add_picture(_io.BytesIO(blob), left, top,
                                         width=max(1, width), height=max(1, height))
            except Exception:
                continue


def pptx_bytes(data):
    """基础可编辑页（标题 + 要点 + 表格 + 图表提示），保留已保存的内联格式。

    未安装 python-pptx 时抛 MissingDependency。
    """
    try:
        from pptx import Presentation
        from pptx.util import Inches
    except Exception as exc:
        raise MissingDependency(
            "未安装 python-pptx：pip install python-pptx 后可导出 PPTX；"
            "演示视图与离线 HTML 不受影响（%s）" % exc)
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    title_layout = prs.slide_layouts[0]
    bullet_layout = prs.slide_layouts[1]
    for idx, s in enumerate((data or {}).get("slides") or []):
        title_runs = _rich_runs(s.get("title_html"), s.get("title") or "")
        title_align = s.get("title_align")
        if idx == 0 and title_layout is not None:
            slide = prs.slides.add_slide(title_layout)
            if slide.shapes.title is not None:
                _fill_text_frame(slide.shapes.title.text_frame,
                                 [(_clip_runs(title_runs, 300), 0, 32)],
                                 align=title_align)
            if len(slide.placeholders) > 1:
                _fill_text_frame(slide.placeholders[1].text_frame,
                                 _block_paragraphs(s, max_paragraphs=2, cover=True))
            _add_pptx_extras(slide, s, prs)
            continue
        slide = prs.slides.add_slide(bullet_layout)
        if slide.shapes.title is not None:
            _fill_text_frame(slide.shapes.title.text_frame,
                             [(_clip_runs(title_runs, 300), 0, 28)],
                             align=title_align)
        if len(slide.placeholders) > 1:
            _fill_text_frame(slide.placeholders[1].text_frame,
                             _block_paragraphs(s, max_paragraphs=7))
        top = Inches(4.6)
        table_blocks = [b for b in (s.get("blocks") or [])
                        if b.get("type") == "table"][:1]
        for tb in table_blocks:
            headers = tb.get("headers") or []
            rows = (tb.get("rows") or [])[:4]
            if not (headers and rows):
                continue
            table = slide.shapes.add_table(
                len(rows) + 1, len(headers), Inches(0.7), top,
                Inches(11.9), Inches(0.4) * (len(rows) + 1)).table
            for j, h in enumerate(headers):
                table.cell(0, j).text = str(h)[:60]
            rows_html = tb.get("rows_html") or []
            rows_align = tb.get("rows_align") or []
            for r, row in enumerate(rows):
                for j, val in enumerate(row[:len(headers)]):
                    cell = table.cell(r + 1, j)
                    rich = (rows_html[r][j]
                            if r < len(rows_html) and isinstance(rows_html[r], list)
                            and j < len(rows_html[r]) else None)
                    align = (rows_align[r][j]
                             if r < len(rows_align) and isinstance(rows_align[r], list)
                             and j < len(rows_align[r]) else "left")
                    runs = _rich_runs(rich, str(val))
                    _fill_text_frame(cell.text_frame,
                                     [(_clip_runs(runs, 80), 0, 11)], align=align)
        _add_pptx_extras(slide, s, prs)
        if s.get("has_figure"):
            slide.notes_slide.notes_text_frame.text = "图表见离线 HTML / 实验报告"
    import io
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()
