"""CSV 导入：长表（run_id,step,metric,value）与宽表（每列一个指标）。

只读文本，不做任何网络访问；字段别名容忍 `name/value`、`Step/Value` 等常见写法。
"""
import csv
import io
import json

from core.integration.importers.base import draft as _draft

_ALIASES = {
    "run": ("run", "run_id", "runid", "run name", "run_name", "id"),
    "step": ("step", "steps", "epoch", "iter", "iteration", "x", "_step"),
    "metric": ("metric", "metrics", "key", "name", "tag", "indicator"),
    "value": ("value", "val", "score", "y", "_value"),
}


def _decode(data, text=None):
    if text is not None:
        return str(text)
    if isinstance(data, str):
        return data
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return str(data)


def _pick(header, key):
    lows = {str(h).strip().lower(): h for h in header}
    for alias in _ALIASES[key]:
        if alias in lows:
            return lows[alias]
    return ""


def _read(text):
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except Exception:
        dialect = csv.excel
    return list(csv.DictReader(io.StringIO(text), dialect=dialect))


def parse(filename, data, text=None, mapping=None):
    content = _decode(data, text=text)
    if not content.strip():
        raise ValueError("CSV 是空的")
    rows = _read(content)
    if not rows:
        raise ValueError("CSV 没有数据行")
    header = list(rows[0].keys())
    mapping = mapping or {}
    run_col = mapping.get("run_id") or _pick(header, "run")
    step_col = mapping.get("step") or _pick(header, "step")
    metric_col = mapping.get("metric") or _pick(header, "metric")
    value_col = mapping.get("value") or _pick(header, "value")
    long_format = bool(metric_col and value_col)

    if long_format:
        groups = {}
        for row in rows:
            name = str(row.get(metric_col) or "").strip()
            if not name:
                continue
            try:
                value = float(row.get(value_col))
            except (TypeError, ValueError):
                continue
            group = str(row.get(run_col) or "").strip() if run_col else ""
            groups.setdefault(group, []).append(
                (name, value, row.get(step_col) if step_col else None))
        runs = []
        for group, metrics in groups.items():
            ext = group or filename
            if run_col and group:
                ext = "%s:%s" % (filename, group)
            runs.append(_draft(ext, metrics=metrics, source="csv",
                               filename=filename, params={"run": group} if group else {}))
        if not runs:
            raise ValueError("长表里没有可用的 metric/value 行")
        return {"format": "csv-long", "runs": runs, "warnings": []}

    # 宽表：第一列 / step 列是 x，其余列每个指标一列
    if not step_col and header:
        # 没有显式 step 列时，把第一列当横轴（常见导出是空列名或 epoch）
        step_col = header[0]
    columns = [h for h in header if h not in (step_col, run_col)]
    if not columns:
        raise ValueError("宽表里没有可识别的指标列")
    metrics = []
    for row in rows:
        step = row.get(step_col) if step_col else None
        for col in columns:
            raw = row.get(col)
            if raw in (None, ""):
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            metrics.append((col, value, step))
    if not metrics:
        raise ValueError("宽表里没有可解析的数值")
    draft = _draft(filename, metrics=metrics, source="csv", filename=filename)
    draft["external_json"] = json.dumps(
        {"source": "csv", "filename": filename, "format": "wide",
         "imported_at": draft["started_at"]}, ensure_ascii=False)
    return {"format": "csv-wide", "runs": [draft], "warnings": []}
