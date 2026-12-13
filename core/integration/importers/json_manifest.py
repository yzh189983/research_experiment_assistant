"""JSON 清单导入：一个 run / 一组 run 的参数、数据、环境、指标摘要。

形态：
    {"run_id": "exp-1", "params": {...}, "dataset": [...], "env": {...},
     "metrics": [{"name": "acc", "value": 0.87, "step": 1}], "summary": {...}}
或 `[...]`（每个元素一条）。`metrics` 也支持 `{"acc": 0.87}` 这种摘要。
"""
import json

from core.integration.importers.base import draft as _draft


def _metrics(raw):
    rows = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            rows.append((item.get("name") or item.get("metric") or "",
                         item.get("value"), item.get("step")))
    elif isinstance(raw, dict):
        for name, value in raw.items():
            if isinstance(value, dict):
                rows.append((name, value.get("value"), value.get("step")))
            else:
                rows.append((name, value, None))
    return rows


def _one(obj, filename):
    ext = str(obj.get("run_id") or obj.get("id") or obj.get("external_id")
              or obj.get("name") or filename)
    return _draft(
        ext, metrics=_metrics(obj.get("metrics")),
        params=obj.get("params") or obj.get("config") or {},
        dataset=obj.get("dataset") or obj.get("datasets") or [],
        env=obj.get("env") or obj.get("environment") or {},
        summary=obj.get("summary") or {},
        started_at=obj.get("started_at"), finished_at=obj.get("finished_at"),
        source=str(obj.get("source") or "json"), filename=filename,
        url=str(obj.get("url") or ""),
    )


def parse(filename, data, text=None):
    raw = text if text is not None else data
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8-sig")
        except Exception:
            raw = raw.decode("gb18030", "replace")
    try:
        obj = json.loads(raw)
    except Exception as exc:
        raise ValueError("JSON 解析失败：%s" % exc)
    objs = obj if isinstance(obj, list) else [obj]
    runs = []
    warnings = []
    for item in objs:
        if not isinstance(item, dict):
            continue
        draft = _one(item, filename)
        if not draft["metrics"]:
            warnings.append("清单 %s 没有指标，曲线会是空的" % draft["external_id"])
        runs.append(draft)
    if not runs:
        raise ValueError("JSON 清单里没有 run")
    return {"format": "json-manifest", "runs": runs, "warnings": warnings}
