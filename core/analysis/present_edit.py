"""第二十二版 J4 延伸：固定模板演示的可编辑内容与 AI 侧边栏优化。

- 固定模板仍由 present.build_experiment / build_project 按既有报告生成；
- 用户可在演示页直接改标题、正文、要点、表格单元格与说明，保存为个人覆盖层
  （present_decks，按 user_id + kind + target_id），不改报告数据、不影响他人；
- AI 优化只改写当前页已有内容，返回建议由用户确认后应用；不新增页 / 块，
  不允许 AI 改动图表与表格结构。
"""
import base64
import json
import math
import re
import uuid
from html import escape as _html_escape
from html.parser import HTMLParser

from core import db, llm
from core.analysis import present as present_mod

EDITABLE_TYPES = present_mod.EDITABLE_BLOCK_TYPES
LIMITS = present_mod.EDIT_LIMITS
MAX_OVERRIDE_BYTES = 16 * 1024 * 1024
MAX_IMAGE_BYTES = 3 * 1024 * 1024
MAX_ELEMENTS = 8
ALIGN_VALUES = ("left", "center", "right")
ANIMATION_VALUES = ("none", "fade", "up", "left", "right", "zoom", "wipe")
ANIMATION_EFFECTS = ("fade", "up", "left", "right", "zoom", "wipe")
ANIMATION_START_VALUES = ("onClick", "withPrevious", "afterPrevious")
MAX_ANIMATIONS = 20
ALLOWED_RICH_TAGS = {"b", "strong", "i", "em", "u", "s", "strike", "del", "br", "span"}
SKIP_CONTENT_TAGS = {"script", "style", "template", "iframe", "object", "embed",
                     "svg", "math", "noscript"}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
             "meta", "param", "source", "track", "wbr"}
ALLOWED_FONTS = {
    "pingfang sc": "PingFang SC", "songti sc": "Songti SC", "simsun": "SimSun",
    "microsoft yahei": "Microsoft YaHei", "kaiti": "KaiTi", "stkaiti": "STKaiti",
    "arial": "Arial", "times new roman": "Times New Roman", "georgia": "Georgia",
    "helvetica": "Helvetica",
}


class AIRequestError(ValueError):
    """请求参数不合法（指令为空 / 过长等）。"""


class AINotConfigured(RuntimeError):
    """尚未配置可用的大模型。"""


class AIFormatError(RuntimeError):
    """模型返回内容不符合固定模板。"""


class AIUpstreamError(RuntimeError):
    """模型调用失败。"""


def _clean_text(value, limit, single_line=False):
    s = str(value if value is not None else "")
    s = s.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    if single_line:
        s = " ".join(s.split())
    else:
        s = s.strip()
    if len(s) > limit:
        s = s[:limit]
    return s


def _clean_align(value):
    v = str(value or "").strip().lower()
    return v if v in ALIGN_VALUES else "left"


def _sanitize_color(value):
    v = str(value or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", v):
        return v.lower()
    m = re.fullmatch(
        r"rgba?\(\s*([0-9]{1,3})\s*,\s*([0-9]{1,3})\s*,\s*([0-9]{1,3})"
        r"(?:\s*,\s*(0|1|0?\.\d+))?\s*\)", v, re.I)
    if not m:
        return ""
    rgb = [int(m.group(i)) for i in (1, 2, 3)]
    if not all(0 <= c <= 255 for c in rgb):
        return ""
    if m.group(4) is not None:
        return "rgba(%d, %d, %d, %s)" % (rgb[0], rgb[1], rgb[2], m.group(4))
    return "rgb(%d, %d, %d)" % tuple(rgb)


def _sanitize_style(value):
    """只保留 WYSIWYG 工具栏会产生的内联样式，其余属性一律丢弃。"""
    if not isinstance(value, str):
        return ""
    props = {}
    for decl in value.split(";"):
        if ":" not in decl:
            continue
        name, val = decl.split(":", 1)
        name, val = name.strip().lower(), val.strip()
        if not val:
            continue
        if name == "font-weight":
            low = val.lower()
            if low in ("bold", "bolder", "600", "700", "800", "900"):
                props[name] = "bold"
            elif low in ("normal", "lighter", "400"):
                props[name] = "normal"
        elif name == "font-style":
            low = val.lower()
            if low in ("italic", "oblique"):
                props[name] = "italic"
            elif low == "normal":
                props[name] = "normal"
        elif name in ("text-decoration-line", "text-decoration"):
            toks = [t for t in val.lower().split()
                    if t in ("underline", "line-through", "none")]
            if toks:
                uniq = []
                for t in toks:
                    if t not in uniq:
                        uniq.append(t)
                if "none" in uniq:
                    uniq = [t for t in uniq if t != "none"] or ["none"]
                props["text-decoration-line"] = " ".join(uniq)
        elif name in ("color", "background-color"):
            color = _sanitize_color(val)
            if color:
                props[name] = color
        elif name == "font-size":
            m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)px", val, re.I)
            if m:
                size = float(m.group(1))
                if 8 <= size <= 96:
                    props[name] = "%gpx" % size
        elif name == "font-family":
            fam = val.strip().strip("\"'")
            canon = ALLOWED_FONTS.get(fam.lower())
            if canon:
                props[name] = canon
    return "; ".join("%s: %s" % (k, v) for k, v in props.items())


class _RichTextSanitizer(HTMLParser):
    """把 contenteditable 的 HTML 收敛成安全、有长度上限的内联富文本。"""

    def __init__(self, max_chars, single_line=False):
        super().__init__(convert_charrefs=True)
        self.max_chars = int(max_chars)
        self.single_line = bool(single_line)
        self.parts = []
        self.plain = []
        self.stack = []
        self.count = 0
        self.skip_tag = ""
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.skip_tag:
            if tag not in VOID_TAGS:
                self.skip_depth += 1
            return
        if tag in SKIP_CONTENT_TAGS:
            self.skip_tag = tag
            self.skip_depth = 1
            return
        if tag == "br":
            if self.single_line:
                self._append_text(" ")
            elif self.count < self.max_chars:
                self.parts.append("<br>")
                self.plain.append("\n")
                self.count += 1
            return
        if tag not in ALLOWED_RICH_TAGS:
            self.stack.append((tag, False))
            return
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        style = _sanitize_style(ad.get("style", ""))
        if tag == "span" and not style:
            self.stack.append((tag, False))
            return
        if style:
            self.parts.append('<%s style="%s">' % (tag, style))
        else:
            self.parts.append("<%s>" % tag)
        self.stack.append((tag, True))

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if self.skip_tag or tag in SKIP_CONTENT_TAGS:
            return
        if tag == "br":
            self.handle_starttag(tag, attrs)
            return
        self.handle_starttag(tag, attrs)
        if tag in ALLOWED_RICH_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.skip_tag:
            self.skip_depth -= 1
            if self.skip_depth <= 0:
                self.skip_tag = ""
                self.skip_depth = 0
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for t, emitted in reversed(self.stack[i:]):
                    if emitted:
                        self.parts.append("</%s>" % t)
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self.skip_tag:
            return
        self._append_text(data)

    def _append_text(self, data):
        if not data or self.count >= self.max_chars:
            return
        s = str(data).replace("\x00", "").replace("\u00a0", " ")
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        if self.single_line:
            s = re.sub(r"\s+", " ", s)
        else:
            s = s.replace("\t", "    ")
        remaining = self.max_chars - self.count
        if len(s) > remaining:
            s = s[:remaining]
        if not s:
            return
        self.parts.append(_html_escape(s, quote=False))
        self.plain.append(s)
        self.count += len(s)

    def close(self):
        super().close()
        for tag, emitted in reversed(self.stack):
            if emitted:
                self.parts.append("</%s>" % tag)
        self.stack = []

    def html(self):
        return "".join(self.parts)


def sanitize_rich_html(raw_html, max_chars, single_line=False):
    """返回 (safe_html, plain_text)；safe_html 为空表示不需要存富文本。"""
    if not isinstance(raw_html, str) or not raw_html.strip():
        return "", ""
    parser = _RichTextSanitizer(max_chars, single_line=single_line)
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:
        return "", ""
    plain = "".join(parser.plain)
    plain = " ".join(plain.split()) if single_line else plain.strip()
    if not plain:
        return "", ""
    html = parser.html()
    if "<" not in html:
        html = ""
    return html, plain


def _rich_field(plain_val, html_val, max_chars, single_line=False):
    """校验一个可编辑字段的纯文本 / 富文本版本，返回 (html, plain, error)。"""
    if html_val is not None and not isinstance(html_val, str):
        html_val = None
    if plain_val is not None and not isinstance(plain_val, str):
        return "", "", "正文必须是文本"
    rich, plain = sanitize_rich_html(html_val, max_chars, single_line=single_line) \
        if isinstance(html_val, str) else ("", "")
    if plain:
        return rich, plain, ""
    plain = _clean_text(plain_val or "", max_chars, single_line=single_line)
    return "", plain, ""



def _clean_animation(value):
    v = str(value or "none").strip().lower()
    return v if v in ANIMATION_VALUES else "none"


def _image_bytes_ok(data, subtype):
    if subtype == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if subtype == "jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if subtype == "gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    if subtype == "webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _clean_element(raw, seen_ids):
    """校验用户插入的文本框 / 图片元素；坐标与尺寸均为舞台百分比。"""
    if not isinstance(raw, dict):
        return None, "插入元素格式不正确"
    typ = str(raw.get("type") or "").strip().lower()
    if typ not in ("textbox", "image"):
        return None, "不支持的插入元素"
    el_id = str(raw.get("id") or "").strip()[:40]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", el_id or "") or el_id in seen_ids:
        el_id = "el_" + uuid.uuid4().hex[:10]
    seen_ids.add(el_id)

    def _num(key, default, lo=0.0, hi=100.0):
        try:
            val = float(raw.get(key, default))
        except (TypeError, ValueError):
            val = default
        if not math.isfinite(val):
            val = default
        return max(lo, min(hi, val))

    x = _num("x", 10.0, 0.0, 96.0)
    y = _num("y", 10.0, 0.0, 97.0)
    w = _num("w", 30.0, 4.0, 100.0)
    h = _num("h", 12.0, 3.0, 100.0)
    if x + w > 100:
        w = max(4.0, 100.0 - x)
    if y + h > 100:
        h = max(3.0, 100.0 - y)
    base = {"id": el_id, "type": typ, "x": round(x, 2), "y": round(y, 2),
            "w": round(w, 2), "h": round(h, 2)}
    if typ == "textbox":
        raw_text = raw.get("text")
        if raw_text is not None and not isinstance(raw_text, str):
            return None, "文本框内容必须是文本"
        raw_html = raw.get("html")
        if raw_html is not None and not isinstance(raw_html, str):
            raw_html = None
        rich, text, err = _rich_field(raw_text or "", raw_html, 700, single_line=False)
        if err:
            return None, "文本框内容必须是文本"
        base["text"] = text
        if rich:
            base["html"] = rich
        align = _clean_align(raw.get("align"))
        if align != "left":
            base["align"] = align
        return base, ""
    src = raw.get("src")
    if not isinstance(src, str):
        return None, "图片数据缺失"
    m = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=\s]+)$",
                 src.strip(), re.I)
    if not m:
        return None, "仅支持 PNG / JPG / WebP / GIF 图片"
    subtype = m.group(1).lower()
    if subtype == "jpg":
        subtype = "jpeg"
    raw_b64 = re.sub(r"\s+", "", m.group(2))
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except Exception:
        return None, "图片编码不正确"
    if not data:
        return None, "图片内容为空"
    if len(data) > MAX_IMAGE_BYTES:
        return None, "图片过大（单张最大 3MB）"
    if not _image_bytes_ok(data, subtype):
        return None, "图片内容与格式不匹配"
    base["src"] = "data:image/%s;base64,%s" % (subtype, raw_b64)
    base["name"] = _clean_text(raw.get("name") or "image", 120, single_line=True) or "image"
    return base, ""

def validate_slide_override(base_slide, raw):
    """把用户 / AI 提交的一页内容收敛到固定模板的形状内。

    返回 (clean, error)：clean 含 title（纯文本）+ 可选 title_html/title_align、
    以及可编辑 blocks（每块保留纯文本与可选富文本 / 对齐）。任何块数量、顺序、
    类型、表格行列数变化都会被拒绝；富文本只保留安全的内联标签与白名单样式。
    """
    if not isinstance(raw, dict):
        return None, "内容格式不正确"
    raw_title = raw.get("title")
    if raw_title is not None and not isinstance(raw_title, str):
        return None, "标题必须是文本"
    raw_title_html = raw.get("title_html")
    if raw_title is None and not (isinstance(raw_title_html, str) and raw_title_html.strip()):
        raw_title = base_slide.get("title") or ""
    title_html, title, err = _rich_field(raw_title, raw_title_html, LIMITS["title"], True)
    if err:
        return None, "标题格式不正确"
    raw_kicker = raw.get("kicker")
    if raw_kicker is not None and not isinstance(raw_kicker, str):
        return None, "章节标签必须是文本"
    kicker = _clean_text(raw_kicker if raw_kicker is not None
                         else (base_slide.get("kicker") or ""), 60, single_line=True)
    raw_foot = raw.get("foot")
    if raw_foot is not None and not isinstance(raw_foot, str):
        return None, "页脚必须是文本"
    foot_clean = _clean_text(raw_foot, 160, single_line=True) if raw_foot is not None else None
    raw_blocks = raw.get("blocks")
    if raw_blocks is None:
        return None, "缺少内容块"
    if not isinstance(raw_blocks, list):
        return None, "内容块格式不正确"
    base_blocks = [b for b in (base_slide.get("blocks") or [])
                   if b.get("type") in EDITABLE_TYPES]
    if len(raw_blocks) != len(base_blocks):
        return None, "固定模板的内容块数量不能改变"
    cleaned = []
    for base_b, raw_b in zip(base_blocks, raw_blocks):
        kind = base_b.get("type")
        if not isinstance(raw_b, dict) or raw_b.get("type") != kind:
            return None, "固定模板的内容块类型不能改变"
        if kind in ("text", "note"):
            html_val, text, err = _rich_field(
                raw_b.get("text"), raw_b.get("html"), LIMITS[kind], single_line=False)
            if err:
                return None, "正文必须是文本"
            item = {"type": kind, "text": text}
            if html_val:
                item["html"] = html_val
            align = _clean_align(raw_b.get("align"))
            if align != "left":
                item["align"] = align
            cleaned.append(item)
        elif kind == "bullets":
            items = raw_b.get("items")
            if items is None:
                items = []
            if not isinstance(items, list):
                return None, "要点列表格式不正确"
            if len(items) > present_mod.MAX_BULLETS:
                return None, "每页最多 %d 条要点" % present_mod.MAX_BULLETS
            raw_htmls = raw_b.get("items_html")
            if not isinstance(raw_htmls, list):
                raw_htmls = []
            out, out_html = [], []
            any_rich = False
            for idx, item in enumerate(items):
                if not isinstance(item, str):
                    return None, "要点必须是文本"
                raw_html = raw_htmls[idx] if idx < len(raw_htmls) else None
                rich, text, err = _rich_field(item, raw_html, LIMITS["item"],
                                              single_line=True)
                if err:
                    return None, "要点必须是文本"
                if not text:
                    continue
                out.append(text)
                out_html.append(rich)
                if rich:
                    any_rich = True
            item = {"type": "bullets", "items": out}
            if any_rich:
                item["items_html"] = out_html
            align = _clean_align(raw_b.get("align"))
            if align != "left":
                item["align"] = align
            cleaned.append(item)
        elif kind == "table":
            base_headers = list(base_b.get("headers") or [])
            raw_headers = raw_b.get("headers")
            if raw_headers is not None:
                if not isinstance(raw_headers, list) or len(raw_headers) != len(base_headers):
                    return None, "固定模板的表格列数不能改变"
                headers = []
                for h in raw_headers:
                    if not isinstance(h, str):
                        return None, "表格表头必须是文本"
                    headers.append(_clean_text(h, 120, single_line=True))
            else:
                headers = base_headers
            rows = raw_b.get("rows")
            if not isinstance(rows, list):
                return None, "表格格式不正确"
            base_rows = (base_b.get("rows") or [])[:14]
            if base_rows and len(rows) != len(base_rows):
                return None, "固定模板的表格行数不能改变"
            if not base_rows and len(rows) > 14:
                return None, "表格最多 14 行"
            raw_rows_html = raw_b.get("rows_html")
            if not isinstance(raw_rows_html, list):
                raw_rows_html = []
            raw_rows_align = raw_b.get("rows_align")
            if not isinstance(raw_rows_align, list):
                raw_rows_align = []
            out_rows, out_rows_html, out_rows_align = [], [], []
            any_rich = any_align = False
            for ri, row in enumerate(rows):
                if not isinstance(row, list) or len(row) != len(headers):
                    return None, "固定模板的表格列数不能改变"
                row_html = raw_rows_html[ri] if ri < len(raw_rows_html) else []
                if not isinstance(row_html, list):
                    row_html = []
                row_align = raw_rows_align[ri] if ri < len(raw_rows_align) else []
                if not isinstance(row_align, list):
                    row_align = []
                out_row, out_row_html, out_row_align = [], [], []
                for ci, cell in enumerate(row):
                    if not isinstance(cell, str):
                        return None, "表格单元格必须是文本"
                    raw_html = row_html[ci] if ci < len(row_html) else None
                    rich, text, err = _rich_field(cell, raw_html, LIMITS["cell"],
                                                  single_line=True)
                    if err:
                        return None, "表格单元格必须是文本"
                    out_row.append(text)
                    out_row_html.append(rich)
                    align = _clean_align(row_align[ci] if ci < len(row_align) else "left")
                    out_row_align.append(align)
                    if rich:
                        any_rich = True
                    if align != "left":
                        any_align = True
                out_rows.append(out_row)
                out_rows_html.append(out_row_html)
                out_rows_align.append(out_row_align)
            item = {"type": "table", "headers": headers, "rows": out_rows}
            if any_rich:
                item["rows_html"] = out_rows_html
            if any_align:
                item["rows_align"] = out_rows_align
            cleaned.append(item)
    raw_elements = raw.get("elements")
    if raw_elements is None:
        raw_elements = []
    if not isinstance(raw_elements, list):
        return None, "插入元素格式不正确"
    if len(raw_elements) > MAX_ELEMENTS:
        return None, "每页最多插入 %d 个元素" % MAX_ELEMENTS
    elements = []
    seen_ids = set()
    for i, raw_el in enumerate(raw_elements):
        clean_el, el_err = _clean_element(raw_el, seen_ids)
        if el_err:
            return None, "第 %d 个插入元素：%s" % (i + 1, el_err)
        elements.append(clean_el)
    result = {"title": title, "blocks": cleaned, "kicker": kicker}
    if foot_clean is not None:
        result["foot"] = foot_clean
    if title_html:
        result["title_html"] = title_html
    title_align = _clean_align(raw.get("title_align"))
    if title_align != "left":
        result["title_align"] = title_align

    # 指标卡内容：可选；旧覆盖层没有该字段时沿用基准模板
    base_metric_blocks = [b for b in (base_slide.get("blocks") or [])
                          if b.get("type") == "metrics"]
    raw_metrics = raw.get("metrics")
    if raw_metrics is not None:
        if not isinstance(raw_metrics, list) or len(raw_metrics) != len(base_metric_blocks):
            return None, "固定模板的指标卡数量不能改变"
        clean_metrics = []
        for mbi, raw_items in enumerate(raw_metrics):
            base_items = base_metric_blocks[mbi].get("items") or []
            if not isinstance(raw_items, list) or len(raw_items) != len(base_items):
                return None, "固定模板的指标卡数量不能改变"
            items = []
            for it in raw_items:
                if not isinstance(it, dict):
                    return None, "指标卡格式不正确"
                label = it.get("label")
                value = it.get("value")
                sub = it.get("sub")
                if label is not None and not isinstance(label, str):
                    return None, "指标卡文字必须是文本"
                if value is not None and not isinstance(value, str):
                    return None, "指标卡文字必须是文本"
                if sub is not None and not isinstance(sub, str):
                    return None, "指标卡文字必须是文本"
                items.append({
                    "label": _clean_text(label or "", 120, single_line=True),
                    "value": _clean_text(value or "", 60, single_line=True),
                    "sub": _clean_text(sub or "", 180, single_line=True),
                })
            clean_metrics.append(items)
        if clean_metrics:
            result["metrics"] = clean_metrics

    # 元素位置偏移（相对父容器百分比）：标题 / 段落 / 表格 / 图表 / 指标卡 / 页眉页脚
    raw_layout = raw.get("layout")
    layout = {}
    if raw_layout is not None:
        if not isinstance(raw_layout, dict):
            return None, "布局格式不正确"
        allowed_keys = {"title", "eyebrow", "foot"}
        allowed_keys.update({"block:%d" % i for i in
                             range(len(base_slide.get("blocks") or []))})
        for key, val in raw_layout.items():
            if not isinstance(key, str) or key not in allowed_keys:
                continue
            if not isinstance(val, dict):
                return None, "布局格式不正确"
            try:
                dx = float(val.get("dx", 0) or 0)
                dy = float(val.get("dy", 0) or 0)
            except (TypeError, ValueError):
                return None, "布局格式不正确"
            if not (math.isfinite(dx) and math.isfinite(dy)):
                return None, "布局格式不正确"
            dx = round(max(-100.0, min(100.0, dx)), 2)
            dy = round(max(-100.0, min(100.0, dy)), 2)
            if dx or dy:
                layout[key] = {"dx": dx, "dy": dy}
    if layout:
        result["layout"] = layout
    animation = _clean_animation(raw.get("animation"))
    if animation != "none":
        result["animation"] = animation
    if elements:
        result["elements"] = elements
    raw_anims = raw.get("animations")
    animations = []
    if raw_anims is not None:
        if not isinstance(raw_anims, list):
            return None, "动画列表格式不正确"
        if len(raw_anims) > MAX_ANIMATIONS:
            return None, "每页最多设置 %d 个动画" % MAX_ANIMATIONS
        valid_targets = {"title"}
        valid_targets.update({"block:%d" % i for i in
                              range(len(base_slide.get("blocks") or []))})
        valid_targets.update({"extra:%s" % e["id"] for e in elements})
        seen_targets = set()
        for i, raw_a in enumerate(raw_anims):
            if not isinstance(raw_a, dict):
                return None, "第 %d 个动画格式不正确" % (i + 1)
            target = str(raw_a.get("target") or "").strip()
            if target not in valid_targets:
                return None, "第 %d 个动画指向的页面部分不存在" % (i + 1)
            if target in seen_targets:
                return None, "同一个页面部分只能设置一个动画"
            effect = str(raw_a.get("effect") or "").strip().lower()
            if effect not in ANIMATION_EFFECTS:
                return None, "第 %d 个动画效果不支持" % (i + 1)
            start = str(raw_a.get("start") or "onClick").strip()
            if start not in ANIMATION_START_VALUES:
                start = "onClick"
            try:
                duration = float(raw_a.get("duration", 0.5))
            except (TypeError, ValueError):
                duration = 0.5
            if not math.isfinite(duration):
                duration = 0.5
            duration = round(max(0.2, min(5.0, duration)), 2)
            animations.append({"target": target, "effect": effect,
                               "start": start, "duration": duration})
            seen_targets.add(target)
    if animations:
        result["animations"] = animations
    return result, ""

def _content_empty(clean):
    if (clean.get("title") or "").strip():
        return False
    if clean.get("elements"):
        return False
    for group in clean.get("metrics") or []:
        for item in group or []:
            if isinstance(item, dict) and any(
                    (item.get(k) or "").strip() for k in ("label", "value", "sub")):
                return False
    for b in clean.get("blocks") or []:
        if b.get("type") in ("text", "note") and (b.get("text") or "").strip():
            return False
        if b.get("type") == "bullets" and any(
                (x or "").strip() for x in (b.get("items") or [])):
            return False
        if b.get("type") == "table" and any(
                (c or "").strip() for row in (b.get("rows") or []) for c in row):
            return False
    return True


def merge_slide(base_slide, clean):
    """把干净覆盖层合并进基准页，图表等不可编辑块始终沿用基准页。"""
    slide = dict(base_slide)
    slide["title"] = clean["title"]
    if clean.get("title_html"):
        slide["title_html"] = clean["title_html"]
    else:
        slide.pop("title_html", None)
    if clean.get("title_align") and clean["title_align"] != "left":
        slide["title_align"] = clean["title_align"]
    else:
        slide.pop("title_align", None)
    if "kicker" in clean:
        slide["kicker"] = clean.get("kicker") or ""
    if "foot" in clean:
        slide["foot"] = _html_escape(clean.get("foot") or "")
        slide["foot_override"] = True
    else:
        slide.pop("foot_override", None)
    blocks_iter = iter(clean["blocks"])
    merged_blocks = []
    for b in base_slide.get("blocks") or []:
        if b.get("type") in EDITABLE_TYPES:
            merged_blocks.append(next(blocks_iter))
        else:
            merged_blocks.append(b)
    if clean.get("metrics"):
        metric_idx = 0
        for i, b in enumerate(merged_blocks):
            if b.get("type") == "metrics" and metric_idx < len(clean["metrics"]):
                nb = dict(b)
                nb["items"] = clean["metrics"][metric_idx]
                merged_blocks[i] = nb
                metric_idx += 1
    slide["blocks"] = merged_blocks
    if clean.get("layout"):
        slide["layout"] = clean["layout"]
    else:
        slide.pop("layout", None)
    if clean.get("animation") and clean["animation"] != "none":
        slide["animation"] = clean["animation"]
    else:
        slide.pop("animation", None)
    if clean.get("elements"):
        slide["elements"] = clean["elements"]
    else:
        slide.pop("elements", None)
    if clean.get("animations"):
        slide["animations"] = clean["animations"]
    else:
        slide.pop("animations", None)
    slide["empty"] = _content_empty(clean)
    slide["overridden"] = True
    return present_mod._sync_slide(slide)


def apply_slides(data, overrides):
    """把个人覆盖层套到刚生成的固定模板演示数据上。"""
    if not data or not isinstance(overrides, dict):
        return data
    raw_slides = overrides.get("slides")
    if not isinstance(raw_slides, dict) or not raw_slides:
        return data
    changed = False
    out_slides = []
    for slide in data.get("slides") or []:
        ov = raw_slides.get(slide.get("id"))
        if ov is None:
            out_slides.append(slide)
            continue
        clean, err = validate_slide_override(slide, ov)
        if err:
            out_slides.append(slide)
            continue
        out_slides.append(merge_slide(slide, clean))
        changed = True
    if not changed:
        return data
    data = dict(data)
    data["slides"] = out_slides
    data["edited"] = True
    return data


# -------------------- 个人覆盖层存取 --------------------

def _parse_row(row):
    if not row:
        return {}
    try:
        parsed = json.loads(row.get("data_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def load_override(uid, kind, target_id):
    row = db.q1("SELECT data_json FROM present_decks WHERE user_id=? AND kind=? AND target_id=?",
                (int(uid or 0), str(kind or ""), int(target_id or 0)))
    return _parse_row(row)


def save_slides(uid, kind, target_id, updates):
    """合并保存若干页覆盖；updates 是已通过 validate 的 {slide_id: clean}。"""
    existing = load_override(uid, kind, target_id)
    merged = dict(existing.get("slides") or {})
    merged.update(updates or {})
    payload = {"version": 1, "slides": merged}
    raw = json.dumps(payload, ensure_ascii=False)
    if len(raw.encode("utf-8")) > MAX_OVERRIDE_BYTES:
        raise ValueError("演示内容过大，请精简后再保存")
    db.ex("""INSERT INTO present_decks(user_id, kind, target_id, data_json, updated_at)
             VALUES(?,?,?,?,?)
             ON CONFLICT(user_id, kind, target_id)
             DO UPDATE SET data_json=excluded.data_json, updated_at=excluded.updated_at""",
          (int(uid or 0), str(kind or ""), int(target_id or 0), raw, db.now()))
    return payload


def clear_override(uid, kind, target_id):
    db.ex("DELETE FROM present_decks WHERE user_id=? AND kind=? AND target_id=?",
          (int(uid or 0), str(kind or ""), int(target_id or 0)))


def clear_slides(uid, kind, target_id, slide_ids):
    """只移除指定页面的覆盖（「仅重置本页」）；其余页面保持原样。

    返回剩余覆盖层数据；若没有剩余覆盖则整行删除。
    """
    existing = load_override(uid, kind, target_id)
    slides = dict(existing.get("slides") or {})
    if not slides:
        return {}
    for sid in slide_ids or []:
        slides.pop(str(sid), None)
    if not slides:
        clear_override(uid, kind, target_id)
        return {}
    payload = {"version": 1, "slides": slides}
    raw = json.dumps(payload, ensure_ascii=False)
    if len(raw.encode("utf-8")) > MAX_OVERRIDE_BYTES:
        raise ValueError("演示内容过大，请精简后再保存")
    db.ex("""UPDATE present_decks SET data_json=?, updated_at=?
             WHERE user_id=? AND kind=? AND target_id=?""",
          (raw, db.now(), int(uid or 0), str(kind or ""), int(target_id or 0)))
    return payload


# -------------------- AI 侧边栏优化 --------------------

PRESENT_AI_SYSTEM = """你是「组会汇报」演示页的内容优化助手。用户正在一个固定模板的演示页上，通过对话优化当前页的内容。

只输出一个 JSON 对象，不要 Markdown 代码块或额外解释，格式：
{"reply": "1～2 句中文说明", "updated": true, "slide": {"title": "新标题", "blocks": [...]}}
如果用户只是提问、讨论或不需要改内容，返回：
{"reply": "简短回答", "updated": false}

硬性规则：
1. 只改写、润色、精简或重排当前页已有的信息；绝不编造当前页没有的数字、指标、实验结果、引用、结论或数据来源。用户要求补充未提供的信息时，保留原内容，并在 reply 中说明需要用户补充什么。
2. 固定模板：只改 title 和 blocks 里的文字。blocks 的数量、顺序、type 必须与【当前页】完全一致；不要新增或删除内容块，不要改图表、页脚、章节标签。
3. table 块：headers、行数、列数必须保持不变，只能修改单元格文字；保留原有列名。
4. bullets 块：items 最多 __MAX_BULLETS__ 条，每条尽量是一句完整的话，可精简、合并或调整顺序。
5. 各块 JSON 形状：text / note 为 {"type": "...", "text": "..."}；bullets 为 {"type": "bullets", "items": ["..."]}；table 为 {"type": "table", "headers": ["..."], "rows": [["..."]]}。
6. 默认用中文，面向组会口头汇报，表达清晰、可信、不过度夸大；保留关键数字、比较对象与限定条件。
7. 如果用户的指令与科研诚信冲突（例如要求编造数据或夸大结论），不要照做；在 reply 中说明原因，并只基于已有内容给出合规改写。
""".replace("__MAX_BULLETS__", str(present_mod.MAX_BULLETS))


def _plain_slide(clean):
    """给模型只看的纯文本视图：不把内联 HTML / 对齐字段塞进提示词。"""
    blocks = []
    for b in clean.get("blocks") or []:
        kind = b.get("type")
        if kind in ("text", "note"):
            blocks.append({"type": kind, "text": b.get("text") or ""})
        elif kind == "bullets":
            blocks.append({"type": "bullets", "items": list(b.get("items") or [])})
        elif kind == "table":
            blocks.append({"type": "table", "headers": list(b.get("headers") or []),
                           "rows": [list(r) for r in (b.get("rows") or [])]})
    return {"title": clean.get("title") or "", "blocks": blocks}


def _ai_messages(clean, instruction, history, deck_title=""):
    msgs = []
    for h in (history or [])[-8:]:
        if not isinstance(h, dict):
            continue
        role = h.get("role")
        content = h.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            msgs.append({"role": role, "content": content.strip()[:2000]})
    current_json = json.dumps(_plain_slide(clean), ensure_ascii=False, indent=2)
    user_msg = (
        "【演示】%s\n【当前页数据（JSON，仅含可编辑字段）】\n%s\n\n用户指令：%s"
        % (deck_title or "组会汇报", current_json, instruction))
    msgs.append({"role": "user", "content": user_msg})
    return msgs


def ai_optimize(base_slide, current_clean, instruction, history=None, deck_title=""):
    """调用模型优化当前页；返回 reply 与可选 proposal（含可应用 HTML）。"""
    instruction = _clean_text(instruction, 1200)
    if not instruction:
        raise AIRequestError("请先输入想让 AI 怎么优化当前页")
    if not llm.is_configured():
        raise AINotConfigured("还没有配置大模型：请先到「设置」填写模型 API Key，"
                              "再回来使用 AI 优化。")
    messages = _ai_messages(current_clean, instruction, history, deck_title=deck_title)
    try:
        data = llm.chat_json(messages, system=PRESENT_AI_SYSTEM,
                             temperature=0.3, max_tokens=2500)
    except Exception as exc:
        raise AIUpstreamError("AI 调用失败：%s" % str(exc))
    if not isinstance(data, dict):
        raise AIFormatError("AI 返回格式异常，请重试")
    reply = data.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        reply = "已按你的指令处理当前页。" if data.get("updated") else "没有需要修改的内容。"
    reply = _clean_text(reply, 600)
    updated = data.get("updated")
    if isinstance(updated, str):
        updated = updated.strip().lower() in ("true", "1", "yes", "y")
    if updated is None:
        updated = isinstance(data.get("slide"), dict)
    if not updated:
        return {"reply": reply, "updated": False, "proposal": None}
    raw_slide = data.get("slide")
    if not isinstance(raw_slide, dict):
        raise AIFormatError("AI 返回的修改内容不完整，请重试")
    clean, err = validate_slide_override(base_slide, raw_slide)
    if err:
        raise AIFormatError("AI 返回的内容不符合固定模板（%s），请重试或换个说法。" % err)
    # AI 只改文字：保留用户已编辑的指标卡、元素位置与章节标签
    if isinstance(current_clean, dict):
        if "metrics" not in raw_slide and current_clean.get("metrics"):
            clean["metrics"] = current_clean["metrics"]
        if "layout" not in raw_slide and current_clean.get("layout"):
            clean["layout"] = current_clean["layout"]
        if "kicker" not in raw_slide and "kicker" in current_clean:
            clean["kicker"] = current_clean.get("kicker") or ""
        if "foot" not in raw_slide and "foot" in current_clean:
            clean["foot"] = current_clean.get("foot") or ""
    merged = merge_slide(base_slide, clean)
    return {
        "reply": reply,
        "updated": True,
        "proposal": {
            "slide_id": base_slide.get("id"),
            "title": merged.get("title") or "",
            "blocks": clean.get("blocks") or [],
            "content_html": present_mod.slide_content_html(merged, editable=True),
            "preview_html": present_mod.slide_content_html(merged, editable=False),
        },
    }
