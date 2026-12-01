"""数据指纹漂移提醒。

`runs.dataset_json` 已经是 run 级数据快照（F1），E8 也会在跨实验对比时标冲突。
这里补的是"开跑当下就提醒"：两次 run 之间数据被换过，指标差异就不能只归因于代码。

只提醒、不拦截 —— 换数据常常是故意的（补样本、重切分）。
"""
from __future__ import annotations

import json
import logging

from core import db
from core.integration import notify

log = logging.getLogger(__name__)


def _snapshot(run):
    try:
        row = run if isinstance(run, dict) else dict(run or {})
        data = json.loads(row.get("dataset_json") or "[]")
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    return {str(d.get("name")): (d.get("version") or "v1", d.get("hash") or "") for d in data}


def describe_drift(experiment_id, run_id):
    """本次 run 与同实验上一次 run 相比，哪些数据集的版本/指纹变了。"""
    cur_run = db.q1("SELECT id, dataset_json FROM runs WHERE id=?", (int(run_id),))
    cur = _snapshot(cur_run)
    if not cur:
        return []
    prev_run = db.q1("SELECT id, dataset_json FROM runs WHERE experiment_id=? AND id<? "
                     "ORDER BY id DESC LIMIT 1", (int(experiment_id), int(run_id)))
    prev = _snapshot(prev_run) if prev_run else None
    if not prev:
        return []
    diffs = []
    for name, (ver, h) in cur.items():
        old = prev.get(name)
        if old is None:
            continue
        if old[1] != h:
            diffs.append({"name": name, "before": old[0] or old[1][:8],
                          "after": ver or h[:8]})
    for name, (ver, h) in prev.items():
        if name not in cur:
            diffs.append({"name": name, "before": ver or h[:8], "after": "本次未绑定"})
    return diffs


def warn_on_start(experiment_id, run_id, uid=None):
    """开跑后检查数据漂移，写站内通知 + 发 webhook，返回差异列表。"""
    try:
        diffs = describe_drift(experiment_id, int(run_id))
    except Exception as exc:
        log.warning("数据漂移检查失败（run %s）：%s", run_id, exc)
        return []
    if not diffs:
        return []
    owner = uid
    if not owner:
        owner = (db.q1("SELECT user_id FROM experiments WHERE id=?", (experiment_id,)) or {}).get("user_id")
    exp = db.get_experiment(experiment_id, uid=owner) or {}
    shown = "、".join("%s（%s → %s）" % (d["name"], d["before"], d["after"])
                     for d in diffs[:3])
    more = "" if len(diffs) <= 3 else " 等 %d 个" % len(diffs)
    title = "数据集指纹变了：%s" % (exp.get("title") or "实验 %s" % experiment_id)
    body = ("%s%s。与上一次 run 相比数据版本不同，指标差异不能只归因于代码改动。"
            % (shown, more))
    link = "/experiment/%d" % int(experiment_id)
    try:
        db.add_notification(owner or 0, title, kind="data_drift", body=body, link=link)
    except Exception as exc:
        log.warning("数据漂移通知写入失败：%s", exc)
    try:
        if owner:
            notify.send_to_user(owner, "data_drift", body, title=title, url_path=link)
    except Exception as exc:
        log.warning("数据漂移 webhook 发送失败：%s", exc)
    return diffs
