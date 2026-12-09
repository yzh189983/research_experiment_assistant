"""第十九版 G3：文献卡片与引用闭环。

只沉淀检索接口真实返回的元数据与用户手贴的 BibTeX；不抓全文、不解析 PDF、
不自动编造引用条目。报告 / 素材包按这里生成的编号与 key 引用。
"""
import re

from core import db
from core.ai import venue_rank

_RELATION_LABELS = {"source": "来源", "related": "相关工作", "baseline": "基线"}


def relation_label(value):
    return _RELATION_LABELS.get(str(value or "source"), "来源")


def normalize_metadata(d):
    """统一检索结果 / 手填字段；DOI 去掉 URL 前缀，年份转 int。"""
    d = dict(d or {})
    doi = str(d.get("doi") or "").strip()
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi, flags=re.I)
    url = str(d.get("url") or "").strip()
    if not doi and "doi.org/" in url:
        doi = re.sub(r"^.*doi\.org/", "", url, flags=re.I)
    try:
        year = int(d.get("year") or 0)
    except (TypeError, ValueError):
        year = 0
    venue = str(d.get("venue") or "").strip()
    return {
        "title": re.sub(r"\s+", " ", str(d.get("title") or "")).strip()[:500],
        "authors": str(d.get("authors") or "").strip()[:1000],
        "year": year,
        "venue": venue[:300],
        "venue_tier": str(d.get("venue_tier") or venue_rank.rank_venue(venue))[:60],
        "doi": doi[:300],
        "url": url[:1000],
        "abstract": str(d.get("abstract") or "").strip()[:4000],
        "bibtex": str(d.get("bibtex") or "").strip()[:8000],
        "tags": str(d.get("tags") or "").strip()[:300],
    }


def _first_surname(authors):
    text = str(authors or "").split(",")[0].strip()
    token = re.sub(r"[^A-Za-z\u4e00-\u9fff]", "", text.split()[-1] if text.split() else "")
    return token.lower() or "ref"


def _first_word(title):
    for word in re.findall(r"[A-Za-z]{3,}", str(title or "")):
        if word.lower() not in ("the", "and", "for", "with", "from", "using", "based"):
            return word.lower()
    return "paper"


def bibtex_key(ref):
    return "%s%s%s" % (_first_surname(ref.get("authors")),
                       ref.get("year") or "", _first_word(ref.get("title")))


def bibtex_entry(ref):
    """没有手贴 BibTeX 时按元数据生成 @article；有就原样使用（不重复包一层）。"""
    stored = str(ref.get("bibtex") or "").strip()
    if stored:
        return stored
    fields = [("title", ref.get("title")), ("author", ref.get("authors")),
              ("year", ref.get("year") or ""), ("journal", ref.get("venue") or ""),
              ("doi", ref.get("doi")), ("url", ref.get("url"))]
    lines = ["@article{%s," % bibtex_key(ref)]
    for key, value in fields:
        if value in (None, ""):
            continue
        lines.append("  %s = {%s}," % (key, str(value).replace("{", "").replace("}", "")))
    lines.append("}")
    return "\n".join(lines)


def to_bibtex(refs):
    return "\n\n".join(bibtex_entry(r) for r in (refs or [])) + ("\n" if refs else "")


def parse_bibtex(text):
    """解析 BibTeX（@type{key, field = {..} / ".."}），返回元数据列表。

    只取引用需要的字段；解析失败返回空列表，由路由给出可读错误。
    """
    entries = []
    for match in re.finditer(r"@(\w+)\s*\{\s*([^,\s]+)\s*,", text or ""):
        start = match.end()
        depth, i = 1, start
        while i < len(text) and depth:
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
        body = text[start:i - 1]
        fields = {}
        for fm in re.finditer(
                r"(\w+)\s*=\s*(\{(?:[^{}]|\{[^{}]*\})*\}|\"[^\"]*\"|[^,\n]+)", body):
            key = fm.group(1).lower()
            value = fm.group(2).strip()
            if value.startswith("{") and value.endswith("}"):
                value = value[1:-1]
            elif value.startswith('"') and value.endswith('"'):
                value = value[1:-1]
            value = re.sub(r"\s+", " ", value.replace("{", "").replace("}", "")).strip()
            fields[key] = value
        if not fields.get("title"):
            continue
        venue = fields.get("journal") or fields.get("booktitle") or fields.get("publisher") or ""
        entries.append(normalize_metadata({
            "title": fields.get("title"),
            "authors": (fields.get("author") or "").replace(" and ", ", "),
            "year": fields.get("year"),
            "venue": venue,
            "doi": fields.get("doi"),
            "url": fields.get("url"),
            "abstract": fields.get("abstract"),
            "bibtex": text[match.start():i].strip(),
        }))
    return entries


def add_metadata(project_id, data, uid=None):
    meta = normalize_metadata(data)
    if not meta["title"]:
        return None, False
    if not meta["bibtex"]:
        meta["bibtex"] = bibtex_entry(meta)
    return db.add_ref(project_id, meta, uid=uid)


def add_from_bibtex(project_id, text, uid=None):
    parsed = parse_bibtex(text)
    if not parsed:
        raise ValueError("没有解析出合法的 BibTeX 条目（需要 @article{key, title = {...}, ...}）")
    out = []
    for meta in parsed:
        rid, created = db.add_ref(project_id, meta, uid=uid)
        if rid:
            out.append({"id": rid, "created": created, "title": meta["title"]})
    return out


def experiment_refs(eid):
    return db.list_experiment_refs(eid)


def markdown_section(refs):
    """编号列表，只列被引用的；返回 (lines, keys)。"""
    if not refs:
        return [], []
    lines = ["## 参考文献", ""]
    keys = []
    for i, ref in enumerate(refs, 1):
        keys.append(bibtex_key(ref))
        authors = str(ref.get("authors") or "").strip()
        year = ref.get("year") or ""
        venue = str(ref.get("venue") or "").strip()
        tail = "，".join(x for x in (venue, str(year) if year else "", ref.get("doi") or "")
                         if x)
        lines.append("%d. %s. **%s**. %s%s" % (
            i, authors or "佚名", ref.get("title") or "（无标题）", tail,
            "" if ref.get("url") else ""))
        if ref.get("url"):
            lines.append("   - %s" % ref["url"])
        rel = relation_label(ref.get("relation"))
        if rel != "来源":
            lines.append("   - 关系：%s" % rel)
    lines.append("")
    return lines, keys


def tex_section(refs):
    """LaTeX 参考文献：正文用 \\cite，末尾用 thebibliography 展开。"""
    if not refs:
        return [], []
    keys = [bibtex_key(r) for r in refs]
    items = []
    for ref in refs:
        authors = str(ref.get("authors") or "").strip()
        venue = str(ref.get("venue") or "").strip()
        year = ref.get("year") or ""
        items.append("\\bibitem{%s} %s. %s. %s%s." % (
            bibtex_key(ref), authors or "佚名",
            _tex_escape_text(ref.get("title") or "（无标题）"),
            _tex_escape_text(venue), (", " + str(year)) if year else ""))
    return keys, ["\\begin{thebibliography}{99}"] + items + ["\\end{thebibliography}", ""]


def _tex_escape_text(text):
    from core.analysis.report_tex import tex_escape
    return tex_escape(text)
