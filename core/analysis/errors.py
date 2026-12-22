"""第二十二版 J2：错误分析台（样本级错误分析）。

只读已有预测文件（CSV / JSONL），不改原产物、不执行文件内容、不调用 LLM；
标签是自由文本 + 补全，不预置强分类法；跨 run 对齐只给四类计数与样本跳转，
不自动判「显著」。所有权限由路由层校验。
"""
import csv
import io
import json
import random
import re

from core import db

MAX_BYTES = 32 * 1024 * 1024         # 单文件上限 32MB
MAX_ROWS = 20000                     # 单次分析行数上限
MAX_TEXT = 4000
DEFAULT_SAMPLE = 50
WRONG_FILTERS = ("wrong", "all", "threshold", "topk")
STATUS_LABELS = {"new": "待复核", "reviewed": "已复核",
                 "fixed": "已修复", "wontfix": "不修"}
COLUMN_KEYS = ("sample_id", "text", "label", "prediction", "score", "meta")


# -------------------- 解析与列映射 --------------------

def _decode(data):
    if isinstance(data, str):
        return data
    try:
        return bytes(data or b"").decode("utf-8-sig")
    except UnicodeDecodeError:
        return bytes(data or b"").decode("utf-8", "replace")


def _check_filename(filename):
    name = str(filename or "").strip()
    low = name.lower()
    if not low.endswith((".csv", ".jsonl", ".ndjson")):
        raise ValueError("只支持 CSV / JSONL 预测文件（当前：%s）" % (name or "未命名"))
    return name


def parse_bytes(data, filename):
    """解析上传 / 远端读到的预测文件 → {"columns": [...], "rows": [...], "format"}。

    坏 CSV / 坏 JSONL / 空文件 / 超大 / 超行数都抛 ValueError（文案可直接展示）。
    """
    name = _check_filename(filename)
    if len(data or b"") > MAX_BYTES:
        raise ValueError("文件超过 %dMB 上限，请抽稀后上传或下载后本地筛选"
                         % (MAX_BYTES // (1024 * 1024)))
    text = _decode(data)
    if not text.strip():
        raise ValueError("文件为空，无法分析")
    rows = []
    if name.lower().endswith(".csv"):
        try:
            reader = csv.reader(io.StringIO(text))
            header = next(reader, None)
            if not header:
                raise ValueError("CSV 没有表头")
            columns = [str(c or "").strip() for c in header]
            if not any(columns):
                raise ValueError("CSV 表头为空")
            for raw in reader:
                if raw is None:
                    continue
                if len(raw) == 1 and raw[0].strip() == "":
                    continue
                row = {}
                for i, col in enumerate(columns):
                    if not col:
                        continue
                    row[col] = raw[i] if i < len(raw) else ""
                if any(str(v or "").strip() for v in row.values()):
                    rows.append(row)
                if len(rows) > MAX_ROWS:
                    raise ValueError("文件超过 %d 行上限，请拆分或先行抽样" % MAX_ROWS)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("CSV 解析失败：%s" % str(exc)[:160])
        if not rows:
            raise ValueError("CSV 没有数据行")
        fmt = "csv"
    else:
        columns, seen = [], set()
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception as exc:
                raise ValueError("JSONL 第 %d 行不是合法 JSON：%s"
                                 % (lineno, str(exc)[:120]))
            if not isinstance(obj, dict):
                raise ValueError("JSONL 第 %d 行必须是对象（{...}）" % lineno)
            for k in obj:
                if str(k) not in seen:
                    seen.add(str(k))
                    columns.append(str(k))
            rows.append({str(k): v for k, v in obj.items()})
            if len(rows) > MAX_ROWS:
                raise ValueError("文件超过 %d 行上限，请拆分或先行抽样" % MAX_ROWS)
        if not rows:
            raise ValueError("JSONL 没有数据行")
        if not columns:
            raise ValueError("JSONL 没有可识别的字段")
        fmt = "jsonl"
    # 让每行都补齐列
    for r in rows:
        for c in columns:
            r.setdefault(c, "")
    return {"columns": columns, "rows": rows, "format": fmt}


def normalize_mapping(columns, available):
    """显式列映射校验：不替用户猜列；识别不出标签列时给可读错误。"""
    if not isinstance(columns, dict) or not columns:
        raise ValueError("请显式选择列映射（sample_id / text / label / prediction 或 score）")
    avail = list(available or [])
    out = {}
    for key in COLUMN_KEYS:
        raw = columns.get(key)
        val = str(raw or "").strip()
        if val and val not in avail:
            raise ValueError("列映射里的列不存在：%s（文件里没有这一列）" % val)
        out[key] = val
    if not out["label"]:
        raise ValueError("识别不出标签列：请显式选择 label 列")
    if not out["prediction"] and not out["score"]:
        raise ValueError("识别不出预测列：请显式选择 prediction 或 score 列")
    if out["prediction"] and out["prediction"] not in avail and out["prediction"]:
        raise ValueError("列映射里的列不存在：%s" % out["prediction"])
    return out


def _s(v, limit=300):
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        v = json.dumps(v, ensure_ascii=False)
    return str(v).strip()[:limit]


def _score(v):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    try:
        x = float(v)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


def _cmp(x, op, target):
    if x is None:
        return False
    if op == ">":
        return x > target
    if op == ">=":
        return x >= target
    if op == "<":
        return x < target
    if op == "<=":
        return x <= target
    if op == "==":
        return x == target
    if op == "!=":
        return x != target
    return False


def normalize_filter(raw):
    """筛选 / 抽样规则。mode 默认 wrong；支持 all / threshold / topk。"""
    f = raw if isinstance(raw, dict) else {}
    mode = str(f.get("mode") or "wrong").strip().lower()
    if mode not in WRONG_FILTERS:
        mode = "wrong"
    out = {"mode": mode}
    if mode == "threshold":
        op = str(f.get("op") or "<=").strip()
        if op not in (">", ">=", "<", "<=", "==", "!="):
            op = "<="
        try:
            val = float(f.get("value"))
        except (TypeError, ValueError):
            raise ValueError("分数阈值筛选需要填写数字 value")
        out.update({"op": op, "value": val})
    elif mode == "topk":
        try:
            k = int(f.get("k") or 0)
        except (TypeError, ValueError):
            k = 0
        if k < 1:
            raise ValueError("top-k 筛选需要 k ≥ 1")
        out["k"] = k
        out["direction"] = "highest" if str(f.get("direction") or "") == "highest" else "lowest"
    return out


def build_cases(rows, mapping, filter_cfg=None):
    """逐行抽样 → cases 列表与计数。filter 决定错误集合（默认 label != prediction）。"""
    mapping = mapping or {}
    filt = normalize_filter(filter_cfg)
    label_col = mapping.get("label")
    pred_col = mapping.get("prediction")
    score_col = mapping.get("score")
    sample_col = mapping.get("sample_id")
    text_col = mapping.get("text")
    mode = filt.get("mode") or "wrong"

    if mode == "wrong" and not pred_col:
        raise ValueError("没有 prediction 列，无法按「label != prediction」筛选错误样本；"
                         "请选择 prediction 列，或改用分数阈值 / top-k")
    if mode in ("threshold", "topk") and not score_col:
        raise ValueError("按分数筛选需要显式选择 score 列")

    cases = []
    for i, row in enumerate(rows or [], 1):
        label = _s(row.get(label_col)) if label_col else ""
        pred = _s(row.get(pred_col)) if pred_col else ""
        sc = _score(row.get(score_col)) if score_col else None
        if mode == "threshold":
            matched = _cmp(sc, filt.get("op"), filt.get("value"))
        elif mode == "topk":
            matched = sc is not None
        elif mode == "wrong":
            matched = bool(pred_col) and label != pred
        else:
            matched = False
        if mode in ("threshold", "topk"):
            wrong = bool(matched)
        elif pred_col:
            wrong = label != pred
        else:
            wrong = False
        cases.append({
            "row_no": i,
            "sample_id": _s(row.get(sample_col)) if sample_col else "",
            "text": _s(row.get(text_col), MAX_TEXT) if text_col else "",
            "label": label, "prediction": pred, "score": sc,
            "is_wrong": wrong,
        })
    if mode == "topk" and cases:
        k = int(filt.get("k") or 0)
        scored = [c for c in cases if c.get("score") is not None]
        reverse = filt.get("direction") == "highest"
        picked = sorted(scored, key=lambda c: (c["score"] if reverse else -c["score"]))[:k]
        wrong_ids = {c["row_no"] for c in picked}
        # top-k 下 is_wrong 仅表示被分数筛选选中；未选中行保留供「全部样本」查看
        for c in cases:
            c["is_wrong"] = c["row_no"] in wrong_ids
            if mode == "topk":
                pass
    return cases, filt


def _filter_counts(cases, filt):
    """total / wrong 按所有行统计；wrong 由错误集合决定。"""
    total = len(cases or [])
    wrong = sum(1 for c in (cases or []) if c.get("is_wrong"))
    return total, wrong


def _norm_text(v):
    return re.sub(r"\s+", " ", _s(v)).strip()


def case_view(row):
    if not row:
        return None
    d = dict(row)
    if not isinstance(d.get("tags"), list):
        try:
            d["tags"] = json.loads(d.get("tags_json") or "[]")
        except Exception:
            d["tags"] = []
    d["is_wrong"] = bool(d.get("is_wrong"))
    d["status_label"] = STATUS_LABELS.get(d.get("status") or "new", d.get("status") or "")
    return d


# -------------------- 列表 / 抽样 / 统计 --------------------

def list_case_page(rid, filter_key="all", sample=DEFAULT_SAMPLE, page=1, seed=None,
                   tag="", status="", offset=None):
    """服务端抽样 + 分页；浏览器拿到的永远是当前页这些样本。"""
    review = db.get_error_review(rid)
    if not review:
        return None
    rows = [case_view(c) for c in db.error_review_cases(rid)]
    key = str(filter_key or "all").lower()
    if key == "wrong":
        matched = [c for c in rows if c.get("is_wrong")]
    elif key in ("new", "unreviewed"):
        matched = [c for c in rows if (c.get("status") or "new") == "new"]
    elif key == "wrong_unreviewed":
        matched = [c for c in rows if c.get("is_wrong") and (c.get("status") or "new") == "new"]
    else:
        matched = rows
    if status and status in STATUS_LABELS:
        matched = [c for c in matched if (c.get("status") or "new") == status]
    if tag:
        matched = [c for c in matched if tag in (c.get("tags") or [])]
    total_matched = len(matched)
    try:
        n = int(sample if sample is not None else DEFAULT_SAMPLE)
    except (TypeError, ValueError):
        n = DEFAULT_SAMPLE
    n = max(1, min(500, n))
    page = max(1, int(page or 1))
    if total_matched <= n:
        # 样本数不超过每页条数：全部返回（按行号稳定排序，便于测试 / 对照）
        picked = list(matched)
        picked.sort(key=lambda c: (c.get("row_no") or 0, c.get("id") or 0))
    else:
        # 服务端随机抽样：先随机打乱，再按页切片（同一 seed / 页稳定）
        if str(seed or "").strip():
            rnd = random.Random(str(seed))
            rnd.shuffle(matched)
        else:
            random.SystemRandom().shuffle(matched)
        picked = list(matched)
    if offset is not None:
        off = max(0, int(offset))
        picked = picked[off:off + n]
    else:
        start = (page - 1) * n
        picked = picked[start:start + n]
    stats = db.error_review_stats(rid)
    return {
        "review": review, "stats": stats, "cases": picked,
        "matched": total_matched, "filter": key, "sample": n,
        "page": page, "total": review.get("total") or 0,
        "wrong": review.get("wrong") or 0,
        "tags": db.error_review_tags(review.get("experiment_id") or 0),
        "status_labels": STATUS_LABELS,
    }


# -------------------- 跨 run 对比 --------------------

def _compatible(a, b):
    ca, cb = a.get("columns") or {}, b.get("columns") or {}
    missing = []
    if not ca.get("sample_id") or not cb.get("sample_id"):
        missing.append("sample_id")
    for key in ("label",):
        if not ca.get(key) or not cb.get(key):
            missing.append(key)
    if not (ca.get("prediction") or ca.get("score")) or not (cb.get("prediction") or cb.get("score")):
        missing.append("prediction/score")
    return missing


def compare_reviews(left_id, right_id, experiment_id=None):
    """按 sample_id 对齐两个 review 的四类计数（交集 / 并集）与标签汇总。

    缺 sample_id、映射不兼容、sample_id 重复都返回 {"ok": False, "error": ...}，
    不错配；四类计数之和恒等于并集大小。
    """
    left = db.get_error_review(left_id)
    right = db.get_error_review(right_id)
    if not left or not right:
        return {"ok": False, "error": "找不到要对比的 review"}
    if experiment_id is not None:
        if int(left.get("experiment_id") or 0) != int(experiment_id) or \
                int(right.get("experiment_id") or 0) != int(experiment_id):
            return {"ok": False, "error": "两个 review 必须属于同一个实验"}
    missing = _compatible(left, right)
    if missing:
        msg = "缺少 sample_id 列，无法安全对齐（不会按行号猜配对）" if "sample_id" in missing \
            else "两个 review 的列映射不兼容（缺少 %s）" % "、".join(missing)
        return {"ok": False, "error": msg}
    lc = [case_view(c) for c in db.error_review_cases(left_id)]
    rc = [case_view(c) for c in db.error_review_cases(right_id)]

    def _index(cases, side):
        out = {}
        dup = []
        for c in cases:
            sid = str(c.get("sample_id") or "").strip()
            if not sid:
                continue
            if sid in out:
                dup.append(sid)
            out[sid] = c
        return out, dup, sum(1 for c in cases if not str(c.get("sample_id") or "").strip())

    mi, dup_i, empty_i = _index(lc, "A")
    mj, dup_j, empty_j = _index(rc, "B")
    if not mi or not mj or empty_i or empty_j:
        return {"ok": False, "error": "缺少 sample_id 列（或有样本的 sample_id 为空），无法安全对齐，不会错配"}
    if dup_i or dup_j:
        dup = (dup_i or dup_j)[:5]
        return {"ok": False, "error": "sample_id 有重复（%s），请先保证每个样本 id 唯一，避免错配"
                                      % "、".join(dup)}
    union = sorted(set(mi) | set(mj))
    buckets = {"both_wrong": [], "fixed": [], "new_wrong": [], "both_right": []}
    tag_summary = {"fixed": {}, "new_wrong": {}, "both_wrong": {}, "both_right": {}}

    def _add_cnt(d, tags):
        for t in (tags or []):
            d[t] = d.get(t, 0) + 1

    for sid in union:
        a = mi.get(sid)
        b = mj.get(sid)
        aw = bool(a and a.get("is_wrong"))
        bw = bool(b and b.get("is_wrong"))
        if aw and bw:
            key = "both_wrong"
        elif aw and not bw:
            key = "fixed"
        elif (not aw) and bw:
            key = "new_wrong"
        else:
            key = "both_right"
        buckets[key].append(sid)
        if key == "fixed" and a:
            _add_cnt(tag_summary["fixed"], a.get("tags"))
        elif key == "new_wrong" and b:
            _add_cnt(tag_summary["new_wrong"], b.get("tags"))
        elif key == "both_wrong":
            _add_cnt(tag_summary["both_wrong"], list(a.get("tags") or []) if a else [])
            _add_cnt(tag_summary["both_wrong"], list(b.get("tags") or []) if b else [])
        elif key == "both_right":
            _add_cnt(tag_summary["both_right"], list(a.get("tags") or []) if a else [])

    def _sample_items(key, limit=30):
        out = []
        for sid in buckets[key][:limit]:
            a, b = mi.get(sid), mj.get(sid)
            item = {"sample_id": sid,
                    "a": {"case_id": (a or {}).get("id"), "label": (a or {}).get("label"),
                          "prediction": (a or {}).get("prediction"),
                          "tags": (a or {}).get("tags") or [],
                          "is_wrong": bool(a and a.get("is_wrong")),
                          "text": (a or {}).get("text") or ""},
                    "b": {"case_id": (b or {}).get("id"), "label": (b or {}).get("label"),
                          "prediction": (b or {}).get("prediction"),
                          "tags": (b or {}).get("tags") or [],
                          "is_wrong": bool(b and b.get("is_wrong")),
                          "text": (b or {}).get("text") or ""}}
            out.append(item)
        return out

    counts = {k: len(v) for k, v in buckets.items()}
    return {
        "ok": True,
        "left": {"id": left["id"], "run_id": left.get("run_id"),
                 "source_name": left.get("source_name")},
        "right": {"id": right["id"], "run_id": right.get("run_id"),
                  "source_name": right.get("source_name")},
        "union": len(union),
        "only_left": len(set(mi) - set(mj)),
        "only_right": len(set(mj) - set(mi)),
        "counts": counts,
        "sum_counts": sum(counts.values()),
        "labels": {"both_wrong": "两次都错", "fixed": "A 错 B 对（修好）",
                   "new_wrong": "A 对 B 错（新坏）", "both_right": "两次都对"},
        "tags": {k: [{"tag": t, "n": n} for t, n in
                     sorted(v.items(), key=lambda kv: (-kv[1], kv[0]))]
                 for k, v in tag_summary.items()},
        "samples": {k: _sample_items(k) for k in buckets},
        "note": "只给计数与样本跳转，不自动判显著；四类计数之和等于并集大小。",
    }


# -------------------- 导出 / 报告 --------------------

def _examples_for_review(review, cases, per_tag=3):
    tags = {}
    untagged = []
    for c in cases:
        if not c.get("is_wrong"):
            continue
        cts = c.get("tags") or []
        if not cts:
            untagged.append(c)
        for t in cts:
            tags.setdefault(t, []).append(c)
    out = []
    for t, items in sorted(tags.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        out.append({"tag": t, "count": len(items), "examples": items[:per_tag]})
    if untagged:
        out.append({"tag": "（未打标签）", "count": len(untagged),
                    "examples": untagged[:per_tag]})
    if not out:
        out.append({"tag": "（无错误样本）", "count": 0, "examples": []})
    return out


def review_brief(review, for_paper=False):
    if not review:
        return None
    cases = [case_view(c) for c in db.error_review_cases(review["id"])]
    stats = db.error_review_stats(review["id"])
    return {
        "id": review["id"],
        "experiment_id": review.get("experiment_id"),
        "run_id": review.get("run_id") or 0,
        "artifact_id": review.get("artifact_id") or 0,
        "source_name": review.get("source_name") or "",
        "source_kind": review.get("source_kind") or "",
        "source_path": review.get("source_path") or "",
        "columns": review.get("columns") or {},
        "filter": review.get("filter") or {},
        "total": review.get("total") or 0,
        "wrong": review.get("wrong") or 0,
        "attach_report": bool(review.get("attach_report")),
        "attach_paper_kit": bool(review.get("attach_paper_kit")),
        "created_at": review.get("created_at"),
        "stats": stats,
        "examples": _examples_for_review(review, cases),
        "sampling_rule": _sampling_rule_text(review, cases),
    }


def _sampling_rule_text(review, cases=None):
    f = review.get("filter") or {}
    mode = f.get("mode") or "wrong"
    if mode == "threshold":
        rule = "按 score %s %s 判定错误样本" % (f.get("op") or "<=", f.get("value"))
    elif mode == "topk":
        rule = "按 score 取 %s %s 条为错误样本" % (
            f.get("k") or 0, "最高" if f.get("direction") == "highest" else "最低")
    elif mode == "all":
        rule = "错误样本 = label != prediction（全部行纳入）"
    else:
        rule = "默认错误样本 = label != prediction"
    cols = review.get("columns") or {}
    mapping = "、".join("%s←%s" % (k, v) for k, v in cols.items() if v)
    return ("列映射：%s；筛选规则：%s；共 %s 行，错误 %s 行"
            % (mapping or "未记录", rule, review.get("total") or 0,
               review.get("wrong") or 0))


def markdown(review, cases=None, limit_examples=3):
    """导出 Markdown：错误类型分布 + 每类 2–3 个例子 + 来源 / 抽样规则。"""
    cases = cases if cases is not None else [case_view(c)
                                             for c in db.error_review_cases(review["id"])]
    stats = db.error_review_stats(review["id"])
    out = ["# 错误分析 · review #%s" % review["id"], "",
           "- 来源 run：%s" % ("#%s" % review.get("run_id") if review.get("run_id") else "—"),
           "- 产物 / 文件：%s（%s）" % (review.get("source_name") or "—",
                                    review.get("source_kind") or "—"),
           "- 产物路径：%s" % (review.get("source_path") or "—"),
           "- %s" % _sampling_rule_text(review, cases),
           "- 抽样：页面默认随机抽 50 条（可调），服务端抽样；导出为全量逐行样本。",
           "", "## 错误类型分布", "",
           "| 标签 | 错误条数 |", "|---|---|"]
    dist = stats.get("tag_counts") or []
    if dist:
        for item in dist:
            out.append("| %s | %s |" % (item["tag"], item["n"]))
    else:
        out.append("| （还没有标签） | — |")
    out.append("")
    out.append("状态：待复核 %s · 已复核 %s · 已修复 %s · 不修 %s" % tuple(
        (stats.get("status") or {}).get(k, 0)
        for k in ("new", "reviewed", "fixed", "wontfix")))
    out.append("")
    out.append("## 每类示例")
    out.append("")
    for item in _examples_for_review(review, cases, per_tag=limit_examples):
        out.append("### %s（%s 条）" % (item["tag"], item["count"]))
        if not item["examples"]:
            out.append("（无样例）")
        for c in item["examples"]:
            out.append("- sample=%s　label=%s　prediction=%s%s%s" % (
                c.get("sample_id") or "—", c.get("label") or "—",
                c.get("prediction") or "—",
                ("　score=%s" % c.get("score")) if c.get("score") is not None else "",
                ("　备注：%s" % c.get("note")) if c.get("note") else ""))
            if c.get("text"):
                out.append("  > %s" % str(c.get("text"))[:300].replace("\n", " "))
        out.append("")
    out.append("> 只列出事实与统计，不调用 LLM 生成原因。")
    return "\n".join(out)


def csv_rows(review, cases=None):
    cases = cases if cases is not None else db.error_review_cases(review["id"])
    header = ["review_id", "row_no", "sample_id", "label", "prediction", "score",
              "is_wrong", "tags", "note", "status", "text"]
    rows = []
    for c in cases:
        tags = c.get("tags")
        if tags is None:
            try:
                tags = json.loads(c.get("tags_json") or "[]")
            except Exception:
                tags = []
        rows.append([review["id"], c.get("row_no"), c.get("sample_id"),
                     c.get("label"), c.get("prediction"), c.get("score"),
                     1 if c.get("is_wrong") else 0, "|".join(tags or []),
                     c.get("note") or "", c.get("status") or "new",
                     c.get("text") or ""])
    return header, rows


def report_section(experiment_id, for_paper=False):
    """勾选附到报告 / 论文素材包的错误分析（未勾选时为空列表）。"""
    key = "attach_paper_kit" if for_paper else "attach_report"
    out = []
    for review in db.attached_error_reviews(experiment_id):
        if not int(review.get(key) or 0):
            continue
        brief = review_brief(review, for_paper=for_paper)
        if brief:
            out.append(brief)
    return out


def report_markdown_lines(items):
    """实验报告「错误分析」小节（由人勾选；未勾选时无输出）。"""
    if not items:
        return []
    out = ["**错误分析**", ""]
    for it in items:
        out.append("review #%s · 来源 run %s · 来源文件 %s（%s） · %s" % (
            it.get("id"),
            "#%s" % it["run_id"] if it.get("run_id") else "—",
            it.get("source_name") or "—", it.get("source_path") or "—",
            it.get("sampling_rule") or ""))
        dist = (it.get("stats") or {}).get("tag_counts") or []
        if dist:
            out += ["", "| 错误类型 | 条数 |", "|---|---|"]
            for d in dist:
                out.append("| %s | %s |" % (d["tag"], d["n"]))
        out.append("")
        for ex in (it.get("examples") or []):
            if not ex.get("examples"):
                continue
            out.append("- %s（%s 条）示例：%s" % (
                ex["tag"], ex["count"],
                "；".join("sample=%s label=%s prediction=%s" % (
                    c.get("sample_id") or "—", c.get("label") or "—",
                    c.get("prediction") or "—") for c in ex["examples"][:3])))
        out.append("")
        out.append("> 错误分析为人工标注与统计，不调用 LLM 生成原因。")
        out.append("")
    return out


def paper_tex_section(experiment_id):
    """论文素材包里的错误分析小节（未勾选时返回 None，不改变素材包输出）。"""
    items = report_section(experiment_id, for_paper=True)
    if not items:
        return None
    from core.analysis import report_tex
    esc = report_tex.tex_escape
    lines = ["\\section{错误分析}"]
    for it in items:
        lines.append("review #%s，来源 run %s，来源文件 %s（%s）。%s。" % (
            it["id"], ("#%s" % it["run_id"]) if it.get("run_id") else "--",
            esc(it.get("source_name") or "--"), esc(it.get("source_path") or "--"),
            esc(it.get("sampling_rule") or "")))
        dist = (it.get("stats") or {}).get("tag_counts") or []
        if dist:
            lines.append(report_tex._tex_table(
                ["错误类型", "条数"], [[d["tag"], d["n"]] for d in dist],
                "错误类型分布（review #%s）" % it["id"]))
        for ex in (it.get("examples") or [])[:3]:
            if not ex.get("examples"):
                continue
            lines.append("\\paragraph{%s（%s 条）}" % (esc(ex["tag"]), ex["count"]))
            for c in ex["examples"][:3]:
                lines.append("\\begin{itemize}\\item %s" % esc(
                    "sample=%s label=%s prediction=%s" % (
                        c.get("sample_id") or "--", c.get("label") or "--",
                        c.get("prediction") or "--")))
                lines.append("\\end{itemize}")
    lines.append("")
    return "\n".join(lines) + "\n"
