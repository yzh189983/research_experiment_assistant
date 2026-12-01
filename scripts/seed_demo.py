"""给 admin 造一套演示数据，把「界面上点得到」的新功能都填满。

覆盖：参数网格批量运行、实验血缘、产物下载、GPU 成本预估、长跑续跑提示、
数据指纹漂移通知、时间线批注、本机执行徽标、全局搜索。

用法：
    python scripts/seed_demo.py            # 幂等：已有演示项目就跳过
    python scripts/seed_demo.py --reset    # 先删掉旧演示数据再重建
    python scripts/seed_demo.py --no-price # 不改本机主机的单价（默认改成本 2 元/卡时，为了看到 ¥）

演示项目名固定为「演示 · 文本分类调优」，不需要时直接在项目页归档/删除即可。
"""
import argparse
import json
import math
import os
import random
import struct
import sys
import time
import zlib
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import config  # noqa: E402
from core import db, workspace  # noqa: E402
from core.experiment_templates import builtin_by_id  # noqa: E402

PROJECT_NAME = "演示 · 文本分类调优"
PROJECT_DESC = "演示数据：批量运行、血缘、产物、成本预估、续跑、漂移、批注。整项目可删。"
DEMO_ROOT = os.path.join(ROOT, "data", "local-runs")


def _fmt(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


# ---------------- 造文件 ----------------

def _png_curve(path, points, color=(56, 132, 255)):
    """画一张 320x160 的折线图 PNG（够产物面板/下载看就行，不引第三方库）。"""
    w, h = 320, 160
    bg = (255, 255, 255)
    grid = (232, 236, 244)
    canvas = [[bg for _ in range(w)] for _ in range(h)]
    for gy in (40, 80, 120):
        for x in range(24, w - 8):
            canvas[gy][x] = grid
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1.0
    coords = []
    for i, v in enumerate(points):
        x = 24 + int((w - 32) * i / max(1, len(points) - 1))
        y = h - 16 - int((h - 32) * (v - lo) / span)
        coords.append((x, y))
    for (x1, y1), (x2, y2) in zip(coords, coords[1:]):
        steps = max(abs(x2 - x1), abs(y2 - y1), 1)
        for s in range(steps + 1):
            x = x1 + (x2 - x1) * s // steps
            y = y1 + (y2 - y1) * s // steps
            for dx in (0, 1):
                if 0 <= x + dx < w and 0 <= y < h:
                    canvas[y][x + dx] = color
    raw = b"".join(b"\x00" + b"".join(struct.pack("BBB", *px) for px in row) for row in canvas)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)


def _series(kind, n, start, end, seed):
    rnd = random.Random(seed)
    pts = []
    for i in range(n):
        r = i / max(1, n - 1)
        base = start + (end - start) * (1 - math.exp(-3.2 * r)) / (1 - math.exp(-3.2))
        noise = rnd.gauss(0, abs(end - start) * 0.02 + 1e-6)
        pts.append(round(base + noise, 4))
    return pts


def _write_run_dir(dirpath, tag, series, stage_lines):
    os.makedirs(dirpath, exist_ok=True)
    files = {}

    # metrics.csv
    rows = ["epoch,train/loss,val/acc,val/f1,lr"]
    for i, (loss, acc, f1) in enumerate(zip(series["train/loss"], series["val/acc"], series["val/f1"]), 1):
        rows.append("%d,%.4f,%.4f,%.4f,%.6g" % (i, loss, acc, f1, 1e-3 if i <= 10 else 3e-4))
    csv_path = os.path.join(dirpath, "metrics.csv")
    with open(csv_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(rows) + "\n")
    files["metrics.csv"] = csv_path

    # curves.png
    png_path = os.path.join(dirpath, "curves.png")
    _png_curve(png_path, series["val/acc"])
    files["curves.png"] = png_path

    # last.pt（假断点，内容不可用，只为让续跑提示/产物面板有东西）
    ckpt_path = os.path.join(dirpath, "last.pt")
    with open(ckpt_path, "wb") as fh:
        fh.write(b"REKIT-DEMO-CKPT" + os.urandom(1024))
    files["last.pt"] = ckpt_path

    # predictions.csv
    pred_path = os.path.join(dirpath, "predictions.csv")
    with open(pred_path, "w", encoding="utf-8") as fh:
        fh.write("id,label,pred,score\n")
        rnd = random.Random(tag)
        for i in range(1, 201):
            fh.write("%d,%d,%d,%.4f\n" % (i, rnd.randint(0, 3), rnd.randint(0, 3), rnd.random()))
    files["predictions.csv"] = pred_path

    # run.log
    log_path = os.path.join(dirpath, "run.log")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(stage_lines) + "\n")
    files["run.log"] = log_path
    return files


def _register_artifacts(eid, rid, files, keep=("metrics.csv", "curves.png", "last.pt", "predictions.csv")):
    items = []
    for name in keep:
        p = files.get(name)
        if not p or not os.path.exists(p):
            continue
        import hashlib
        with open(p, "rb") as fh:
            sha = hashlib.sha256(fh.read()).hexdigest()
        items.append({"path": name, "name": name, "size": os.path.getsize(p),
                      "sha256": sha, "kind": db.artifact_kind(name)})
    db.add_artifacts(eid, rid, items)


# ---------------- 造数据 ----------------

def _delete_demo(pid):
    exps = db.q("SELECT id FROM experiments WHERE project_id=?", (pid,))
    for row in exps:
        eid = row["id"]
        db.ex("DELETE FROM metrics WHERE run_id IN (SELECT id FROM runs WHERE experiment_id=?)", (eid,))
        db.ex("DELETE FROM artifacts WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM events WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM experiments WHERE id=?", (eid,))
    import shutil
    for eid in [r["id"] for r in exps]:
        shutil.rmtree(workspace.exp_dir(eid), ignore_errors=True)


def _mk_exp(pid, title, innovation, template_id, exec_target="local"):
    tpl = builtin_by_id(template_id)
    eid = db.create_experiment(title, innovation, template_id=template_id,
                               project_id=pid, exec_target=exec_target)
    db.update_experiment(
        eid,
        plan_json=json.dumps(tpl["plan"], ensure_ascii=False),
        code_json=json.dumps(tpl["code"], ensure_ascii=False),
        criteria_json=json.dumps(tpl["criteria"], ensure_ascii=False),
        criteria_locked=1, criteria_locked_at=db.now(),
        status="done", tags="演示,文本分类",
    )
    workspace.write_files(eid, tpl["code"])
    return eid


def _mk_run(eid, host_id, uid, tag, started, hours, series, stage_lines,
            params=None, batch_id=0, dataset=None, acc=None, git_sha=None):
    dirpath = os.path.join(DEMO_ROOT, "u%d" % uid, "demo-e%d-r%s" % (eid, tag))
    rid = db.create_run(eid, host_id, remote_dir=dirpath, local_dir=dirpath,
                        uid=uid, git_sha=git_sha or ("%040x" % random.getrandbits(160)),
                        batch_id=batch_id, params=params)
    finished = started + hours * 3600
    files = _write_run_dir(dirpath, tag, series, stage_lines)

    metrics = []
    for name in ("train/loss", "val/acc", "val/f1"):
        vals = series[name]
        above = name != "train/loss"
        metrics.append({"name": name, "last": vals[-1],
                        "best": max(vals) if above else min(vals),
                        "higher_better": above})
    db.update_run(
        rid, status="finished", exit_code="0", started_at=started,
        finished_at=finished, heartbeat_at=finished,
        log_tail="\n".join(stage_lines[-40:]),
        metrics_json=json.dumps(metrics, ensure_ascii=False),
        dataset_json=json.dumps(dataset or {}, ensure_ascii=False),
        env_json=json.dumps({"python": "3.11.9", "gpu": ["GPU0 NVIDIA RTX 4090 24G"],
                             "cwd": dirpath}, ensure_ascii=False),
    )
    for name in ("train/loss", "val/acc", "val/f1"):
        for step, v in enumerate(series[name], 1):
            db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
                  (rid, name, v, step, finished))

    for line in stage_lines[:12]:
        stamp = started + random.random() * hours * 3600
        db.ex("INSERT INTO events(user_id,experiment_id,run_id,kind,level,message,ts) VALUES(?,?,?,?,?,?,?)",
              (uid, eid, rid, "stage", "info", line, stamp))
    _register_artifacts(eid, rid, files)
    return rid, dirpath, series


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--user", default="admin")
    ap.add_argument("--no-price", action="store_true", help="不改本机主机单价")
    args = ap.parse_args()

    config.ensure_dirs()
    db.init_db()

    u = db.q1("SELECT id, username FROM users WHERE username=?", (args.user,))
    if not u:
        raise SystemExit("找不到用户 %s，先注册/跑一次 init" % args.user)
    uid = u["id"]

    with config.as_user(uid):
        existed = db.q1("SELECT id FROM projects WHERE owner_id=? AND name=?", (uid, PROJECT_NAME))
        if existed and args.reset:
            _delete_demo(existed["id"])
            db.ex("DELETE FROM projects WHERE id=?", (existed["id"],))
            existed = None
        if existed:
            print("演示项目已存在（project #%s），用 --reset 重建。" % existed["id"])
            return

        pid = db.create_project(PROJECT_NAME, PROJECT_DESC, uid=uid)
        host_id = db.ensure_local_host(uid)
        if not args.no_price:
            db.ex("UPDATE hosts SET gpu_price_per_hour=COALESCE(NULLIF(gpu_price_per_hour,0),2.0) "
                  "WHERE id=?", (host_id,))

        now = time.time()
        day = 86400

        # ---------- E1 基线 ----------
        e1 = _mk_exp(pid, "基线：TF-IDF + 逻辑回归（演示）",
                     "先用最朴素的基线拿到 val/acc 参照线，后面所有改进都跟它比。", "classifier")
        sets = {"dataset": "demo/text-clf", "split": "train/val 8:2", "rows": 4800}
        d1 = dict(sets, fingerprint="9f1c3a2b")
        d2 = dict(sets, fingerprint="c07d51e4", rows=5200)

        lines1 = ["[1/6] 载入 demo/text-clf（4800 条），划分 train/val",
                  "[2/6] 拟合 TF-IDF（max_features=50k, ngram=1-2）",
                  "[3/6] 训练逻辑回归（C=1.0, max_iter=200）",
                  "[4/6] 验证集评估…",
                  "[5/6] 写出 metrics.csv / predictions.csv",
                  "[6/6] 结束，val/acc=0.7412"]

        s1 = {"train/loss": _series("loss", 40, 1.18, 0.42, 11),
              "val/acc": _series("acc", 40, 0.612, 0.741, 12),
              "val/f1": _series("f1", 40, 0.588, 0.726, 13)}
        r1, _, _ = _mk_run(e1, host_id, uid, "1", now - 4 * day, 2.0, s1, lines1, dataset=d1)

        s2 = {"train/loss": _series("loss", 40, 1.15, 0.38, 21),
              "val/acc": _series("acc", 40, 0.625, 0.762, 22),
              "val/f1": _series("f1", 40, 0.601, 0.748, 23)}
        lines2 = ["[1/6] 载入 demo/text-clf（5200 条，数据已更新）",
                  "[2/6] 拟合 TF-IDF（max_features=50k, ngram=1-2）",
                  "[3/7] 训练逻辑回归（C=1.0, max_iter=200）",
                  "[4/7] 验证集评估…",
                  "[5/7] 写出 metrics.csv / predictions.csv",
                  "[6/7] val/acc=0.7621",
                  "[7/7] 结束"]
        r2, _, _ = _mk_run(e1, host_id, uid, "2", now - 3 * day, 2.3, s2, lines2, dataset=d2)

        # 批量：lr × dropout，4 个组合
        matrix = {"lr": ["1e-3", "3e-4"], "dropout": ["0.1", "0.3"]}
        bid = db.create_run_batch(e1, host_id, matrix, 4, note="lr × dropout 网格", uid=uid)
        db.update_run_batch(bid, started=1)
        combos = [("1e-3", "0.1", 0.771), ("1e-3", "0.3", 0.758),
                  ("3e-4", "0.1", 0.779), ("3e-4", "0.3", 0.784)]
        for i, (lr, dp, acc) in enumerate(combos, 1):
            sa = {"train/loss": _series("loss", 30, 1.2, 0.40, 30 + i),
                  "val/acc": _series("acc", 30, 0.63, acc, 40 + i),
                  "val/f1": _series("f1", 30, 0.61, acc - 0.02, 50 + i)}
            _mk_run(e1, host_id, uid, "b%d" % i, now - 2 * day + i * 600, 1.2 + i * 0.15, sa,
                    ["[batch %d/4] lr=%s dropout=%s" % (i, lr, dp),
                     "[batch %d/4] 训练完成，val/acc=%.4f" % (i, acc)],
                    params={"lr": lr, "dropout": dp}, batch_id=bid,
                    dataset={"dataset": "demo/text-clf", "split": "train/val 8:2", "rows": 5200})

        db.add_note(e1, "基线在 4800 条上 0.741，数据更新到 5200 条后涨到 0.762 —— 这次提升是数据带来的，不是方法，"
                        "后面比较一律只看 5200 条口径。", run_id=r2, uid=uid)

        # ---------- E2 改进（血缘：来自 E1 的 r2） ----------
        e2 = _mk_exp(pid, "改进：特征标准化 + 类别加权（演示）",
                     "在基线流水线上只改两处：特征标准化、类别加权，其余配置完全不动，验证提升是否来自方法本身。",
                     "classifier")
        db.update_experiment(e2, forked_from_experiment_id=e1, forked_from_run_id=r2)
        db.add_audit(e1, "fork", "fork", {"note": "改学习率 3e-4 + 类别加权", "to": e2},
                     run_id=r2, actor=u["username"], uid=uid)

        s3 = {"train/loss": _series("loss", 40, 1.10, 0.33, 61),
              "val/acc": _series("acc", 40, 0.640, 0.788, 62),
              "val/f1": _series("f1", 40, 0.618, 0.771, 63)}
        r3, _, _ = _mk_run(e2, host_id, uid, "1", now - 2 * day, 1.9, s3,
                           ["[1/5] 加载 E1 的数据快照（5200 条）",
                            "[2/5] 标准化特征 + 训练逻辑回归（class_weight=balanced）",
                            "[3/5] val/acc=0.7881",
                            "[4/5] 与基线对比 +2.6pp",
                            "[5/5] 结束"], dataset=d2)

        s4 = {"train/loss": _series("loss", 45, 1.05, 0.30, 71),
              "val/acc": _series("acc", 45, 0.648, 0.796, 72),
              "val/f1": _series("f1", 45, 0.625, 0.779, 73)}
        _mk_run(e2, host_id, uid, "2", now - 1.6 * day, 2.1, s4,
                ["[1/5] 加载数据快照",
                 "[2/5] 类别加权 + 标准化，种子 42",
                 "[3/5] val/acc=0.7962",
                 "[4/5] 5 种子标准差 0.008",
                 "[5/5] 结束"], dataset=d2)
        db.add_note(e2, "标准化 + 类别加权确实比基线高 2–3pp，但 5 个种子标准差 0.008，还在噪声边缘，下一条先排除泄漏。",
                    run_id=r3, uid=uid)

        # ---------- E3 修 bug（血缘：来自 E2 的最新 run） ----------
        e3 = _mk_exp(pid, "修 bug：修正验证集泄漏（演示）",
                     "发现验证集与训练集有重复样本，改成 group split 后重新评估，确认前面的提升不是泄漏造成的。",
                     "ablation")
        lastE2 = db.q1("SELECT id FROM runs WHERE experiment_id=? ORDER BY id DESC LIMIT 1", (e2,))
        db.update_experiment(e3, forked_from_experiment_id=e2, forked_from_run_id=lastE2["id"])
        db.add_audit(e2, "fork", "fork", {"note": "修验证集泄漏：改 group split", "to": e3},
                     run_id=lastE2["id"], actor=u["username"], uid=uid)

        d3 = dict(sets, fingerprint="c07d51e4", rows=5200, split="group split（按来源分组）")
        s5 = {"train/loss": _series("loss", 40, 1.12, 0.29, 81),
              "val/acc": _series("acc", 40, 0.655, 0.826, 82),
              "val/f1": _series("f1", 40, 0.632, 0.809, 83)}
        r5, _, _ = _mk_run(e3, host_id, uid, "1", now - 0.9 * day, 1.5, s5,
                           ["[1/6] 按来源 group split，去掉 63 条重复样本",
                            "[2/6] 重跑 E2 配置（标准化 + 类别加权）",
                            "[3/6] 训练 40 epoch",
                            "[4/6] val/acc=0.8264（比泄漏版低 1.4pp，但可信）",
                            "[5/6] 写出产物",
                            "[6/6] 结束"], dataset=d3)

        s6 = {"train/loss": _series("loss", 50, 1.08, 0.26, 91),
              "val/acc": _series("acc", 50, 0.661, 0.831, 92),
              "val/f1": _series("f1", 50, 0.639, 0.814, 93)}
        summary = {
            "verdict": "success",
            "one_liner": "修正验证集泄漏后 val/acc 0.831，5 个种子标准差 0.006，提升来自方法本身。",
            "hypothesis_results": [
                {"hypothesis": "改进方法在 val/acc 上较基线提升 ≥ 2pp", "verdict": "supported",
                 "evidence": "基线 0.741 → 改进 0.831（同口径 group split，+9pp）"},
                {"hypothesis": "提升在 5 个种子下稳定（标准差 < 0.01）", "verdict": "supported",
                 "evidence": "5 个种子 val/acc 0.826–0.836，标准差 0.006"},
            ],
            "metrics_stats": [
                {"name": "val/acc", "points": 50, "first": 0.661, "last": 0.831,
                 "best": 0.836, "higher_better": True, "change_pct": 25.7},
                {"name": "train/loss", "points": 50, "first": 1.08, "last": 0.26,
                 "best": 0.26, "higher_better": False, "change_pct": -75.9},
            ],
            "key_findings": [
                "泄漏修复后提升从 +9pp 收敛到 +7pp，但仍在噪声之外",
                "类别加权对少数类 F1 贡献 +1.8pp，是主要来源",
                "学习率 3e-4 在高 epoch 下更稳定，1e-3 后段有震荡",
            ],
            "comparison": [
                {"name": "val/acc", "baseline": 0.741, "ours": 0.831, "delta": 0.090},
                {"name": "val/f1", "baseline": 0.726, "ours": 0.814, "delta": 0.088},
            ],
            "anomalies": ["最后 5 个 epoch train/loss 轻微回升，疑似学习率未衰减"],
            "limitations": ["只在 5200 条的小数据集上验证，未测更大规模", "未做跨域泛化测试"],
            "next_steps": ["加余弦退火再跑一组", "把 group split 固化成模板默认值"],
        }
        lines6 = ["[1/7] group split + 5 种子队列",
                  "[2/7] seed=42 训练 50 epoch，val/acc=0.8312",
                  "[3/7] seed=1337 val/acc=0.8287",
                  "[4/7] seed=2024 val/acc=0.8351",
                  "[5/7] seed=7 val/acc=0.8264",
                  "[6/7] seed=99 val/acc=0.8302",
                  "[7/7] 汇总：均值 0.8303，标准差 0.006；写产物"]
        r6, dirpath6, _ = _mk_run(e3, host_id, uid, "2", now - 0.35 * day, 1.4, s6, lines6, dataset=d3)
        db.update_run(r6, summary_json=json.dumps(summary, ensure_ascii=False))
        db.add_note(e3, "group split 之后指标掉了一点，但种子间更稳；下一步试余弦退火，别再动学习率初值。",
                    run_id=r6, uid=uid)
        db.add_note(e3, "@admin 这版可以当论文里的主结果了，复现命令已写进 ~/repro.md。",
                    run_id=r6, mentions=[uid], uid=uid)

        # ---------- 审计轨迹（时间线里能看到方案/代码/审批/运行） ----------
        base = now - 4 * day
        audit_rows = [
            (e1, None, "plan", "生成方案", {"tokens": 1840}, base - 600),
            (e1, None, "code", "生成代码", {"files": 2}, base - 300),
            (e1, r1, "run", "启动运行", {"host": "本机"}, base),
            (e1, r1, "run", "运行结束", {"exit_code": 0, "elapsed": "2h00m"}, base + 7200),
            (e2, r3, "run", "运行结束", {"exit_code": 0, "elapsed": "1h54m"}, now - 2 * day + 6900),
            (e3, r6, "run", "运行结束", {"exit_code": 0, "elapsed": "1h24m"}, now - 0.35 * day + 5040),
            (e3, None, "review", "自动评审通过", {"score": 4.5}, now - 0.3 * day),
        ]
        for eid, rid, stage, action, detail, ts in audit_rows:
            db.ex("""INSERT INTO audit_log(user_id,experiment_id,run_id,stage,action,decision,actor,detail_json,ts)
                     VALUES(?,?,?,?,?,?,?,?,?)""",
                  (uid, eid, rid, stage, action, "", u["username"],
                   json.dumps(detail, ensure_ascii=False), ts))

        # ---------- 通知（铃铛） ----------
        db.add_notification(uid, "数据指纹变了：%s" % db.q1("SELECT title FROM experiments WHERE id=?", (e2,))["title"],
                            "data_drift",
                            "本次绑定的数据版本 9f1c3a2b → c07d51e4（行数 4800 → 5200），跨运行对比请注意口径。",
                            "/exp/%d" % e2)
        db.add_notification(uid, "运行结束：修 bug：修正验证集泄漏（演示）", "run_done",
                            "val/acc=0.8312，5 个种子标准差 0.006，产物已归档。", "/exp/%d" % e3)
        # 批注里 @ 自己的那条通知由 db.add_note(mentions=...) 自动产生，这里不重复造

        print("演示数据已生成：")
        print("  项目 #%d  %s" % (pid, PROJECT_NAME))
        print("  实验 E1=#%d  E2=#%d  E3=#%d（含 1 个批量、2 条血缘边）" % (e1, e2, e3))
        print("  最新 run  #%d，产物目录 %s" % (r6, dirpath6))
        print("  打开：https://127.0.0.1:7788/project/%d" % pid)


if __name__ == "__main__":
    main()
