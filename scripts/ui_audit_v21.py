#!/usr/bin/env python3
"""第21版界面审计（本地可选工具）：横向溢出 / 小字号 / 对比度 / 重复 id。

用法（需要本机已安装 Playwright 与 Chromium；未安装时脚本会提示并退出）：
  python scripts/ui_audit_v21.py --base-url https://127.0.0.1:7788 \
      --username admin --password '***' --pages / /hosts /settings /project/3 /exp/5

默认检查 390×844、768×1024、1440×900 三个视口。
退出码 0 表示未发现问题；1 表示发现溢出 / 重复 id / 低对比文本 / 小于 12px 的中文信息。
终端深色页面（/terminal*）不参与对比度扫描。
"""
import argparse
import json
import sys

DEFAULT_PAGES = ["/", "/projects", "/project/3", "/exp/5", "/settings", "/hosts",
                 "/notifications", "/admin", "/calendar", "/search"]
VIEWPORTS = [(390, 844), (768, 1024), (1440, 900)]

CHECK_JS = r"""
() => {
  function parse(c) {
    const m = (c || '').match(/rgba?\(([\d.]+),\s*([\d.]+),\s*([\d.]+)(?:,\s*([\d.]+))?\)/);
    if (!m) return null;
    return { r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4] };
  }
  function blend(f, b) {
    const a = f.a;
    return { r: f.r * a + b.r * (1 - a), g: f.g * a + b.g * (1 - a), b: f.b * a + b.b * (1 - a), a: 1 };
  }
  function lum(c) {
    const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
  }
  function ratio(a, b) {
    const l1 = lum(a), l2 = lum(b);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  }
  function bgOf(el) {
    let bg = { r: 255, g: 255, b: 255, a: 1 };
    const stack = [];
    let p = el;
    while (p && p.nodeType === 1) {
      const cs = getComputedStyle(p);
      if (cs.backgroundImage && cs.backgroundImage !== 'none') return null;
      const c = parse(cs.backgroundColor);
      if (c && c.a > 0) { stack.push(c); if (c.a >= 1) break; }
      p = p.parentElement;
    }
    for (let i = stack.length - 1; i >= 0; i--) bg = blend(stack[i], bg);
    return bg;
  }
  const de = document.documentElement;
  const cw = de.clientWidth;
  const ids = {}, dup = [];
  document.querySelectorAll('[id]').forEach(e => {
    if (ids[e.id]) dup.push(e.id);
    ids[e.id] = 1;
  });
  const over = [];
  document.querySelectorAll('body *').forEach(el => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    if (r.width > 0 && r.right > cw + 2 && cs.position !== 'fixed'
        && !el.closest('.cmdk,.toast-stack,.skip-link')) {
      let p = el.parentElement, scrollable = false;
      while (p && p !== document.body) {
        const ps = getComputedStyle(p);
        if (/auto|scroll/.test(ps.overflowX) && p.scrollWidth > p.clientWidth + 2) { scrollable = true; break; }
        p = p.parentElement;
      }
      if (!scrollable) {
        over.push((el.id ? '#' + el.id : (el.className && '.' + String(el.className).split(' ').slice(0, 2).join('.')) || el.tagName)
          + ' right=' + Math.round(r.right));
      }
    }
  });
  const small = [], contrast = [];
  const seen = {};
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = w.nextNode())) {
    const t = (n.nodeValue || '').trim();
    if (!t) continue;
    const el = n.parentElement;
    if (!el || !el.getClientRects().length) continue;
    if (el.closest('.sr-only,script,style,[aria-hidden="true"],.term-page,.term-app,.logbox,[hidden]')) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) continue;
    const cjk = /[\u4e00-\u9fff]/.test(t);
    if (cjk) {
      const fs = parseFloat(cs.fontSize);
      if (fs < 12 && !el.closest('[data-i18n-raw]')) {
        const key = 's' + fs + t.slice(0, 12);
        if (!seen[key]) { seen[key] = 1; small.push(fs + 'px :: ' + t.slice(0, 24)); }
      }
    }
    if (el.closest('[data-i18n-raw]') || el.closest('[disabled]') || el.matches(':disabled')) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    const bg = bgOf(el);
    const fg0 = parse(cs.color);
    if (!bg || !fg0) continue;
    const fg = fg0.a < 1 ? blend(fg0, bg) : fg0;
    const fs = parseFloat(cs.fontSize), bold = parseInt(cs.fontWeight, 10) >= 600;
    const need = (fs >= 24 || (fs >= 18.66 && bold)) ? 3 : 4.5;
    const cr = ratio(fg, bg);
    if (cr < need - 0.02) {
      const key = 'c' + el.tagName + el.className + cs.color + Math.round(cr * 10);
      if (!seen[key]) {
        seen[key] = 1;
        contrast.push(cr.toFixed(2) + ' < ' + need + ' :: ' + el.tagName.toLowerCase()
          + (el.id ? '#' + el.id : '') + ' :: ' + t.slice(0, 24));
      }
    }
  }
  return {
    scrollWidth: de.scrollWidth, clientWidth: cw, overflow: over.slice(0, 15),
    duplicateIds: [...new Set(dup)], small: small.slice(0, 20), contrast: contrast.slice(0, 20)
  };
}
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:7790")
    ap.add_argument("--username", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--pages", nargs="*", default=DEFAULT_PAGES)
    args = ap.parse_args()
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover - 依赖缺失时给出可执行提示
        sys.stderr.write("需要 Playwright：pip install playwright && playwright install chromium\n%s\n" % exc)
        return 2
    bad = 0
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for width, height in VIEWPORTS:
            ctx = browser.new_context(viewport={"width": width, "height": height},
                                      ignore_https_errors=True)
            page = ctx.new_page()
            page.goto(args.base_url + "/login")
            page.fill("#u", args.username)
            page.fill("#p", args.password)
            page.click("#pane-login button[type=submit]")
            page.wait_for_load_state("networkidle")
            for path in args.pages:
                page.goto(args.base_url + path)
                page.wait_for_timeout(900)
                info = page.evaluate(CHECK_JS)
                issues = []
                if info["scrollWidth"] > info["clientWidth"] + 1:
                    issues.append("横向溢出 %s/%s %s" % (info["scrollWidth"], info["clientWidth"], info["overflow"]))
                if info["duplicateIds"]:
                    issues.append("重复 id %s" % info["duplicateIds"])
                if info["small"]:
                    issues.append("小字号中文 %s" % info["small"])
                if info["contrast"]:
                    issues.append("低对比 %s" % info["contrast"])
                print("%dx%d %s: %s" % (width, height, path, "OK" if not issues else "FAIL"))
                for x in issues:
                    print("   " + x)
                    bad += 1
            ctx.close()
        browser.close()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
