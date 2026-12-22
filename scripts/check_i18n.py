#!/usr/bin/env python3
"""I18N 覆盖检查：扫描 templates/ 与 static/js/，对照 I18N_MAP + DICT 找未覆盖中文。

这是 I7「英文界面覆盖回归」的本地守卫：
  * 只扫描界面字符串（模板文本/关键属性、JS 字符串字面量里的 HTML 文本节点）；
  * 跳过 data-i18n 元素（由 DICT 负责）、data-i18n-raw（用户数据）、script/style/注释；
  * 对照 i18n.map.js 与 i18n.js 的 DICT 中文值，输出未覆盖清单；
  * 当前已知尚未补齐的条目放在 scripts/i18n_baseline.txt（白名单/存量基线），
    新出现的未覆盖中文会让退出码变为 1，用于 CI 或提交前检查。

用法：
  python scripts/check_i18n.py                 # 只报新增（基线外）缺失，非 0 表示有新增
  python scripts/check_i18n.py --show-all      # 连存量基线一起打印
  python scripts/check_i18n.py --strict        # 任何未覆盖都算失败（用于冲 100% 覆盖）
  python scripts/check_i18n.py --update-baseline  # 重新生成存量基线（慎用）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAP_PATH = ROOT / "static" / "js" / "i18n.map.js"
DICT_PATH = ROOT / "static" / "js" / "i18n.js"
BASELINE_PATH = ROOT / "scripts" / "i18n_baseline.txt"
SCAN_DIRS = [ROOT / "templates", ROOT / "static" / "js"]
EXCLUDE_NAMES = {"i18n.js", "i18n.map.js"}
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
WS_RE = re.compile(r"\s+")
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
SKIP_TAGS = {"script", "style", "title", "noscript"}
ATTR_KEYS = {
    "title": "data-i18n-title",
    "placeholder": "data-i18n-ph",
    "aria-label": "data-i18n-aria",
}
MAX_CANDIDATE = 500


def _js_unescape(s: str) -> str:
    """能处理常见 JS 字符串转义的轻量还原（够用于字典匹配）。"""
    return (
        s.replace("\\'", "'")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
        .replace("\\n", "\n")
        .replace("\\t", "\t")
    )


def load_map():
    src = MAP_PATH.read_text(encoding="utf-8")
    pairs = re.findall(r'^ "((?:[^"\\]|\\.)*)": "((?:[^"\\]|\\.)*)",?$', src, re.M)
    out = {}
    for k, v in pairs:
        out[json.loads('"' + k + '"')] = json.loads('"' + v + '"')
    return out


def load_dict():
    src = DICT_PATH.read_text(encoding="utf-8")
    start = src.index("var DICT = {")
    end = src.index("var KEY = 'rekit-lang';")
    block = src[start:end]
    zh_start = block.index("'zh-CN': {")
    en_start = block.index("en: {")
    zh_block = block[zh_start:en_start]
    en_block = block[en_start:]
    pat = re.compile(r"'((?:[^'\\]|\\.)*)': '((?:[^'\\]|\\.)*)'")

    def kvs(text):
        return {_js_unescape(k): _js_unescape(v) for k, v in pat.findall(text)}

    return kvs(zh_block), kvs(en_block)


class _HTMLTextScanner(HTMLParser):
    """从模板或 JS 里的 HTML 片段抽取可见文本与关键属性。"""

    def __init__(self, skip_title=False):
        super().__init__(convert_charrefs=True)
        self.stack = []  # (tag, attrs)
        self.out = []    # (kind, text)
        self.skip_title = skip_title

    def _in(self, attr):
        return any(attr in attrs for _, attrs in self.stack)

    def _in_tag(self, names):
        return any(tag in names for tag, _ in self.stack)

    def handle_starttag(self, tag, attrs):
        ad = {k: (v or "") for k, v in attrs}
        raw = self._in("data-i18n-raw")
        if not raw:
            for attr, key_attr in ATTR_KEYS.items():
                v = ad.get(attr, "").strip()
                if v and CJK_RE.search(v) and key_attr not in ad:
                    self._add("attr:" + attr, v)
        if tag in VOID_TAGS or tag in ("script", "style"):
            return
        if self.skip_title and tag == "title":
            return
        if not raw and tag not in SKIP_TAGS:
            self.stack.append((tag, ad))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if not data or not CJK_RE.search(data):
            return
        if self._in("data-i18n-raw") or self._in("data-i18n"):
            return
        if self._in_tag(SKIP_TAGS):
            return
        s = data.strip()
        if s:
            self._add("text", s)

    def _add(self, kind, text):
        if len(text) <= MAX_CANDIDATE:
            self.out.append((kind, text))


def _strip_template_jinja(src: str) -> str:
    # 控制块不产生可见文本；注释整段去掉。{{ 表达式 }} 保留，由基线承接动态串。
    src = re.sub(r"\{%.*?%\}", "", src, flags=re.S)
    src = re.sub(r"\{#.*?#\}", "", src, flags=re.S)
    return src


def scan_template_text(src: str):
    scanner = _HTMLTextScanner(skip_title=True)
    try:
        scanner.feed(_strip_template_jinja(src))
        scanner.close()
    except Exception:
        pass
    return scanner.out


def _iter_js_strings(src: str):
    """扫描 JS/CSS 字符串字面量，跳过注释；不试图解析脚本语法。"""
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in "'\"`":
            q = c
            j = i + 1
            buf = []
            while j < n:
                if src[j] == "\\":
                    buf.append(src[j:j + 2])
                    j += 2
                    continue
                if src[j] == q:
                    break
                buf.append(src[j])
                j += 1
            yield "".join(buf)
            i = j + 1
            continue
        i += 1


def scan_js_text(src: str):
    out = []
    for lit in _iter_js_strings(src):
        if not CJK_RE.search(lit):
            continue
        if "<" in lit and ">" in lit:
            scanner = _HTMLTextScanner()
            try:
                scanner.feed(lit)
                scanner.close()
            except Exception:
                continue
            out.extend(scanner.out)
        else:
            s = lit.strip()
            if s and len(s) <= MAX_CANDIDATE:
                out.append(("text", s))
    return out


def iter_source_files():
    files = []
    for base in SCAN_DIRS:
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.suffix not in (".html", ".js"):
                continue
            if p.name in EXCLUDE_NAMES:
                continue
            files.append(p)
    return files


def scan_file(path: Path):
    src = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".html":
        return scan_template_text(src)
    return scan_js_text(src)


def norm_text(text: str) -> str:
    return WS_RE.sub(" ", text).strip()


def _is_covered(text: str, map_data, covered_values) -> bool:
    # 运行时 tr() 会先 trim、再按行处理；这里用同样的口径判断。
    if text in map_data or text in covered_values:
        return True
    merged = norm_text(text)
    if merged in map_data or merged in covered_values:
        return True
    if "\n" in text:
        lines = [norm_text(x) for x in text.split("\n") if x.strip()]
        if lines and all(x in map_data or x in covered_values for x in lines):
            return True
    return False


def collect(map_data, dict_zh):
    covered_values = set(dict_zh.values())
    uncovered = {}  # normalized text -> set(files)
    covered = 0
    total = 0
    for path in iter_source_files():
        rel = path.relative_to(ROOT).as_posix()
        for _kind, text in scan_file(path):
            total += 1
            if _is_covered(text, map_data, covered_values):
                covered += 1
                continue
            uncovered.setdefault(norm_text(text), set()).add(rel)
    return uncovered, total, covered


def load_baseline():
    if not BASELINE_PATH.exists():
        return set()
    lines = []
    for line in BASELINE_PATH.read_text(encoding="utf-8").splitlines():
        line = line.rstrip("\n")
        if line and not line.lstrip().startswith("#"):
            lines.append(line)
    return set(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="I18N coverage checker")
    ap.add_argument("--show-all", action="store_true", help="连存量基线一起打印")
    ap.add_argument("--strict", action="store_true", help="任何未覆盖都失败（忽略基线）")
    ap.add_argument("--update-baseline", action="store_true", help="重新生成存量基线")
    ap.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    args = ap.parse_args(argv)

    map_data = load_map()
    dict_zh, _dict_en = load_dict()
    uncovered, total, covered = collect(map_data, dict_zh)
    baseline = load_baseline()
    new = sorted(set(uncovered) - baseline)
    # 基线里已经补上的条目从文件里清掉，保持基线只代表“仍未覆盖”。
    stale = sorted(baseline - set(uncovered))

    if args.update_baseline:
        BASELINE_PATH.write_text(
            "# I7 英文覆盖存量基线：已确认尚未补完的界面串（检查脚本的 whitelist）。\n"
            "# 新增中文若不在本文件里，check_i18n.py 会以退出码 1 报错。\n"
            + "\n".join(sorted(uncovered)) + "\n",
            encoding="utf-8",
        )
        print(f"baseline rewritten: {len(uncovered)} entries")
        return 0

    if args.json:
        print(json.dumps({
            "files": len(iter_source_files()),
            "candidates": total,
            "covered": covered,
            "uncovered": len(uncovered),
            "baseline": len(baseline),
            "new": new,
            "stale": stale,
        }, ensure_ascii=False, indent=2))
        return 1 if (strict_new := (new or (args.strict and uncovered))) else 0

    print(f"scanned {len(iter_source_files())} files · {total} candidates · "
          f"{covered} covered · {len(uncovered)} uncovered · "
          f"{len(baseline)} in baseline · {len(new)} new")
    if args.strict:
        print(f"strict mode: {len(uncovered)} uncovered (baseline ignored)")
    if args.show_all or args.strict:
        by_file = defaultdict(list)
        for text, files in uncovered.items():
            for rel in files:
                by_file[rel].append(text)
        for rel in sorted(by_file):
            print(f"\n## {rel} ({len(by_file[rel])})")
            for text in sorted(by_file[rel]):
                print(f"   {text}")
    elif new:
        by_file = defaultdict(list)
        for text in new:
            for rel in sorted(uncovered[text]):
                by_file[rel].append(text)
        print("\nNEW uncovered Chinese (not in baseline):")
        for rel in sorted(by_file):
            print(f"\n## {rel}")
            for text in sorted(by_file[rel]):
                print(f"   {text}")
    if stale:
        print(f"\n{len(stale)} baseline entries are now covered and can be removed.")
    if new or (args.strict and uncovered):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
