"""适配器公共工具：指标行清洗与 draft 结构。"""
import json
import time


def clean_metric_rows(rows, limit=200000):
    out = []
    for row in (rows or []):
        try:
            name = str(row[0]).strip()
            value = float(row[1])
            step = row[2]
        except (TypeError, ValueError, IndexError):
            continue
        if not name or value != value or value in (float("inf"), float("-inf")):
            continue
        try:
            step = float(step) if step not in (None, "") else None
        except (TypeError, ValueError):
            step = None
        out.append({"name": name[:120], "value": value, "step": step})
        if len(out) >= limit:
            break
    return out


def draft(external_id, metrics=None, params=None, dataset=None, env=None,
          summary=None, started_at=None, finished_at=None, source="imported",
          filename="", url=""):
    t = time.time()
    return {
        "external_id": str(external_id or "")[:200],
        "params": params if isinstance(params, dict) else {},
        "dataset": dataset if isinstance(dataset, list) else [],
        "env": env if isinstance(env, dict) else {},
        "metrics": clean_metric_rows(metrics),
        "summary": summary if isinstance(summary, dict) else {},
        "started_at": float(started_at or t),
        "finished_at": float(finished_at or t),
        "external_json": json.dumps({
            "source": source, "filename": filename, "url": url,
            "imported_at": t,
        }, ensure_ascii=False),
    }
