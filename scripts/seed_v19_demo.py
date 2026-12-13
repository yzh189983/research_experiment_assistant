#!/usr/bin/env python3
"""第十九版（G1–G6）页面演示数据：给指定账号造一套「点得到、看得懂」的数据。

覆盖：
- G1 自适应参数搜索（HPO 批次 12 个 trial：8 完成 / 3 剪枝 / 1 取消，带最优组合）
- G2 数据集文件清单、跨 split 泄漏、跨版本重叠（真实目录 + 真实指纹）
- G3 文献卡片（3 篇真实论文 + 手动 BibTeX + 关联实验）
- G4 迭代计划（目标 val/acc ≥ 0.90、3 轮上限、预算 50 元）
- G5 项目级阶段报告（2 个已完成 + 1 个进行中实验 + 结论库）
- G6 运行队列优先级 / 时间窗（3 条排队项，最早开始时间在下一个 22:00）

用法：
    python3 scripts/seed_v19_demo.py --user yang2026
    python3 scripts/seed_v19_demo.py --user yang2026 --reset   # 先删再建
    python3 scripts/seed_v19_demo.py --user yang2026 --dry-run # 只打印计划
    python3 scripts/seed_v19_demo.py --user yang2026 --no-price # 不改本机单价

幂等：同名演示项目已存在时跳过（--reset 重建）。只动演示项目与
`data/demo-v19/` 下的演示数据，不碰该账号其它项目。
"""
import argparse
import json
import math
import os
import random
import shutil
import sys
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import config  # noqa: E402
from core import db, workspace  # noqa: E402
from core.integration import data_manifest  # noqa: E402

PROJECT_NAME = "演示 · 第19版效率与交付"
PROJECT_DESC = ("第十九版 G1–G6 演示数据：HPO 参数搜索、数据泄漏检查、文献卡片、"
                "迭代计划、项目阶段报告、队列优先级。整项目可删。")
DEMO_ROOT = os.path.join(ROOT, "data", "demo-v19")
LOCAL_RUNS = os.path.join(ROOT, "data", "local-runs")

# ---------------- 演示训练脚本（G1 / G4 / G6 真跑时用） ----------------

TRAIN_PY = '''"""演示用文本分类训练脚本（纯标准库，不装任何依赖）。

读取 REKIT_PARAM_<KEY> 注入的超参数，每个 epoch 输出一行 @@METRIC，
便于 HPO / 迭代计划 / 队列演示；数据是带 18% 标签噪声的合成任务，
指标落在 0.74~0.78，和演示数据同一量级。
"""
import math
import os
import random

SEED = int(os.environ.get("REKIT_SEED", "42"))
EPOCHS = int(os.environ.get("EPOCHS", "20"))
N, D = 1200, 24
NOISE = 0.18


def _param(name, default, cast=float):
    raw = os.environ.get("REKIT_PARAM_%s" % name.upper())
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return default


LR = _param("lr", 1e-2)
BATCH = max(1, int(_param("batch_size", 64)))
DROPOUT = _param("dropout", 0.1)


def sigmoid(z):
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))


def main():
    rnd = random.Random(SEED)
    X = [[rnd.gauss(0, 1) for _ in range(D)] for _ in range(N)]
    w = [rnd.gauss(0, 1) for _ in range(D)]
    y = [1.0 if sum(a * b for a, b in zip(x, w)) > 0 else 0.0 for x in X]
    for i in range(N):                      # 标签噪声：给合成任务一个天花板
        if rnd.random() < NOISE:
            y[i] = 1.0 - y[i]
    mu = [sum(x[j] for x in X) / N for j in range(D)]
    sd = [math.sqrt(sum((x[j] - mu[j]) ** 2 for x in X) / N) + 1e-8 for j in range(D)]
    X = [[(x[j] - mu[j]) / sd[j] for j in range(D)] for x in X]
    n = int(N * 0.8)
    Xtr, ytr, Xva, yva = X[:n], y[:n], X[n:], y[n:]
    ww, b = [0.0] * D, 0.0
    acc = 0.0
    for epoch in range(1, EPOCHS + 1):
        order = list(range(n))
        rnd.shuffle(order)
        total = 0.0
        for start in range(0, n, BATCH):
            part = order[start:start + BATCH]
            gw, gb = [0.0] * D, 0.0
            for i in part:
                xi = Xtr[i]
                if DROPOUT > 0:
                    xi = [0.0 if rnd.random() < DROPOUT else v for v in xi]
                p = sigmoid(b + sum(ww[j] * xi[j] for j in range(D)))
                err = p - ytr[i]
                gb += err
                for j in range(D):
                    gw[j] += err * xi[j]
                total += -(ytr[i] * math.log(p + 1e-9)
                           + (1 - ytr[i]) * math.log(1 - p + 1e-9))
            m = len(part)
            for j in range(D):
                ww[j] -= LR * gw[j] / m
            b -= LR * gb / m
        acc = sum(1 for i in range(len(Xva))
                  if (sigmoid(b + sum(ww[j] * Xva[i][j] for j in range(D))) > 0.5)
                  == (yva[i] > 0.5)) / len(Xva)
        print("epoch %d" % epoch)
        print("@@METRIC step=%d name=train/loss value=%.6f" % (epoch, total / n))
        print("@@METRIC step=%d name=val/acc value=%.6f" % (epoch, acc))
    print("val/acc=%.4f" % acc)


if __name__ == "__main__":
    main()
'''

README_MD = """# 演示：超参搜索（第19版 G1 / G4 / G6）

```bash
python3 train.py
```

纯标准库实现，不需要安装依赖；读取 `REKIT_PARAM_LR` / `REKIT_PARAM_BATCH_SIZE` /
`REKIT_PARAM_DROPOUT`，每个 epoch 输出 `@@METRIC` 行。
用来真跑 HPO、迭代计划与队列演示。
"""

REQUIREMENTS_TXT = "# 演示脚本只用标准库，故意留空：避免真跑时联网装依赖\n"


def _code(tag):
    return {"entry": "train.py",
            "files": [{"path": "train.py", "content": TRAIN_PY},
                      {"path": "README.md", "content": README_MD},
                      {"path": "requirements.txt", "content": REQUIREMENTS_TXT}]}


# ---------------- 造数据 ----------------

def _fmt(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _series(kind, n, start, end, seed):
    rnd = random.Random(seed)
    pts = []
    for i in range(n):
        r = i / max(1, n - 1)
        base = start + (end - start) * (1 - math.exp(-3.0 * r)) / (1 - math.exp(-3.0))
        pts.append(round(base + rnd.gauss(0, abs(end - start) * 0.015 + 1e-6), 4))
    return pts


def _mk_exp(pid, uid, title, innovation, template_id, status="done", host_id=0):
    eid = db.create_experiment(title, innovation, uid=uid, template_id=template_id,
                               project_id=pid, exec_target="local")
    plan = {"core_claim": innovation,
            "hypothesis": ["改进方法在 val/acc 上较基线提升 ≥ 2pp",
                           "提升在 5 个随机种子下稳定（标准差 < 0.01）"],
            "criteria": {"success": [{"metric": "val/acc", "op": ">=", "threshold": 0.7}]}}
    db.update_experiment(
        eid, uid=uid,
        plan_json=json.dumps(plan, ensure_ascii=False),
        code_json=json.dumps(_code(title), ensure_ascii=False),
        criteria_json=json.dumps(
            {"success": [{"metric": "val/acc", "op": ">=", "threshold": 0.70,
                          "use": "best"}],
             "failure": [{"metric": "val/acc", "op": "<", "threshold": 0.66,
                          "use": "last"}]}, ensure_ascii=False),
        criteria_locked=1, criteria_locked_at=db.now(),
        status=status, default_host_id=int(host_id or 0),
        tags="演示,v19")
    workspace.write_files(eid, _code(title))
    return eid


def _mk_run(eid, host_id, uid, tag, started, hours, acc, loss, params,
            batch_id=0, status="finished", curve_n=24, seed=1):
    local = os.path.join(LOCAL_RUNS, "u%d" % uid, "demo-v19-e%d-r%s" % (eid, tag))
    os.makedirs(local, exist_ok=True)
    acc_curve = _series("acc", curve_n, max(0.05, acc - 0.20), acc, seed)
    loss_curve = _series("loss", curve_n, loss + 0.9, loss, seed + 1)
    with open(os.path.join(local, "metrics.csv"), "w", encoding="utf-8") as fh:
        fh.write("epoch,train/loss,val/acc\n")
        for i, (lv, av) in enumerate(zip(loss_curve, acc_curve), 1):
            fh.write("%d,%.4f,%.4f\n" % (i, lv, av))
    rid = db.create_run(eid, host_id, remote_dir=local, local_dir=local, uid=uid,
                        batch_id=batch_id, params=params, tag=tag)
    finished = started + hours * 3600
    db.update_run(
        rid, uid=uid, status=status, exit_code="0" if status == "finished" else "143",
        started_at=started, finished_at=finished, heartbeat_at=finished,
        log_tail="[demo] %s 结束，val/acc=%.4f" % (tag, acc),
        metrics_json=json.dumps(
            [{"name": "val/acc", "last": acc, "best": min(0.999, acc + 0.004),
              "higher_better": True},
             {"name": "train/loss", "last": loss, "best": round(loss, 4),
              "higher_better": False}], ensure_ascii=False),
        env_json=json.dumps({"python": "3.11.9", "seed": seed, "cwd": local},
                            ensure_ascii=False))
    for name, seq in (("val/acc", acc_curve), ("train/loss", loss_curve)):
        for step, value in enumerate(seq, 1):
            db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
                  (rid, name, value, step, finished))
    return rid, local


# ---------------- 数据集（G2） ----------------

def _write_dataset_tree(root):
    """两个版本：v1 里 train/val/test 有 3 个文件跨 split 重复；v2 有增删改。"""
    v1 = {
        "train/a.bin": b"A" * 2048, "train/b.bin": b"B" * 2048,
        "train/c.bin": b"C" * 2048, "train/d.bin": b"D" * 2048,
        "train/e.bin": b"E" * 2048, "train/f.bin": b"F" * 2048,
        "val/a.bin": b"A" * 2048, "val/b.bin": b"B" * 2048,
        "val/g.bin": b"G" * 2048,
        "test/c.bin": b"C" * 2048, "test/h.bin": b"H" * 2048,
    }
    v2 = {
        "train/a.bin": b"A" * 2048, "train/b.bin": b"B" * 2048,
        "train/c.bin": b"C" * 2048, "train/d.bin": b"D2" * 2048,   # 内容变了
        "train/e.bin": b"E" * 2048, "train/f.bin": b"F" * 2048,
        "train/i.bin": b"I" * 2048,                                # 新增
        "val/a.bin": b"A" * 2048, "val/g.bin": b"G" * 2048,        # val/b 删除
        "test/c.bin": b"C" * 2048, "test/h.bin": b"H" * 2048,
    }
    paths = {}
    for version, layout in (("v1", v1), ("v2", v2)):
        base = os.path.join(root, "news-clf-" + version)
        shutil.rmtree(base, ignore_errors=True)
        for rel, content in layout.items():
            full = os.path.join(base, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(content)
        paths[version] = base
    return paths


def _seed_datasets(pid, uid, host):
    paths = _write_dataset_tree(DEMO_ROOT)
    v1 = db.add_project_dataset(
        pid, "demo/news-clf", uid=uid, version="v1", url=paths["v1"],
        url_type="local", license_name="CC BY 4.0", status="confirmed",
        paper="演示用新闻分类数据（合成）",
        evidence="train/ 与 val/ 共用 a、b，train/ 与 test/ 共用 c：共 3 个文件跨 split 重复")
    v2 = db.add_project_dataset(
        pid, "demo/news-clf", uid=uid, version="v2", url=paths["v2"],
        url_type="local", license_name="CC BY 4.0", status="confirmed",
        paper="演示用新闻分类数据（合成）",
        evidence="相对 v1：train/d 内容变化、train/i 新增、val/b 删除；跨 split 重复仍在")
    remote = db.add_project_dataset(
        pid, "demo/remote-news", uid=uid, version="v1",
        url="https://example.com/demo/news-clf.zip", url_type="https",
        license_name="未知", status="candidate",
        evidence="外部 URL：清单与泄漏检查明确标「未检查」，不会偷偷下载")
    leaks = {}
    for did in (v1, v2):
        ds = db.q1("SELECT * FROM project_datasets WHERE id=?", (did,))
        result = data_manifest.generate(dict(ds), host)
        if not result.get("ok"):
            raise SystemExit("生成数据清单失败：%s" % result.get("error"))
        data_manifest.save_manifest(dict(ds), result["files"], result["meta"])
        leaks[did] = data_manifest.leak(did)
    return {"v1": v1, "v2": v2, "remote": remote,
            "leak_v1": leaks[v1]["cross_split_ratio"],
            "overlap": data_manifest.overlap(pid, v1, v2)["counts"]}


# ---------------- 文献（G3） ----------------

def _seed_refs(pid, uid, e1, e2):
    items = [
        {"title": "Attention Is All You Need",
         "authors": "Vaswani, Ashish; Shazeer, Noam; Parmar, Niki; Uszkoreit, Jakob",
         "year": 2017, "venue": "NeurIPS", "venue_tier": "CCF-A",
         "doi": "10.48550/arXiv.1706.03762",
         "url": "https://arxiv.org/abs/1706.03762",
         "abstract": "提出 Transformer，完全基于注意力机制，去掉循环与卷积。",
         "tags": "Transformer,注意力"},
        {"title": "BERT: Pre-training of Deep Bidirectional Transformers for "
                  "Language Understanding",
         "authors": "Devlin, Jacob; Chang, Ming-Wei; Lee, Kenton; Toutanova, Kristina",
         "year": 2019, "venue": "NAACL", "venue_tier": "CCF-B",
         "doi": "10.18653/v1/N19-1423",
         "url": "https://aclanthology.org/N19-1423/",
         "abstract": "双向 Transformer 预训练 + 微调，刷新 11 项 NLP 任务。",
         "tags": "预训练,文本分类"},
        {"title": "Deep Residual Learning for Image Recognition",
         "authors": "He, Kaiming; Zhang, Xiangyu; Ren, Shaoqing; Sun, Jian",
         "year": 2016, "venue": "CVPR", "venue_tier": "CCF-A",
         "doi": "10.1109/CVPR.2016.90",
         "url": "https://arxiv.org/abs/1512.03385",
         "abstract": "残差连接让超深网络可训练。",
         "bibtex": ("@inproceedings{he2016resnet,\n"
                    "  title={Deep Residual Learning for Image Recognition},\n"
                    "  author={He, Kaiming and Zhang, Xiangyu and Ren, Shaoqing and Sun, Jian},\n"
                    "  booktitle={CVPR},\n  year={2016}\n}"),
         "tags": "残差,基线"},
    ]
    ids = []
    for item in items:
        rid, _created = db.add_ref(pid, item, uid=uid)
        ids.append(rid)
    db.link_experiment_ref(e1, ids[0], "source", uid=uid)
    db.link_experiment_ref(e1, ids[1], "related", uid=uid)
    db.link_experiment_ref(e2, ids[2], "baseline", uid=uid)
    return ids


# ---------------- 主流程 ----------------

def _delete_demo(pid):
    eids = [r["id"] for r in db.q("SELECT id FROM experiments WHERE project_id=?", (pid,))]
    for eid in eids:
        db.ex("DELETE FROM metrics WHERE run_id IN "
              "(SELECT id FROM runs WHERE experiment_id=?)", (eid,))
        db.ex("DELETE FROM artifacts WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM events WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM audit_log WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM experiment_hypotheses WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM experiment_refs WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM run_queue WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM hpo_trials WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM run_batches WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM iteration_rounds WHERE plan_id IN "
              "(SELECT id FROM iteration_plans WHERE experiment_id=?)", (eid,))
        db.ex("DELETE FROM iteration_plans WHERE experiment_id=?", (eid,))
        db.ex("DELETE FROM conclusions WHERE source_experiment_id=?", (eid,))
        db.ex("DELETE FROM experiments WHERE id=?", (eid,))
    db.ex("DELETE FROM dataset_files WHERE project_id=?", (pid,))
    db.ex("DELETE FROM project_datasets WHERE project_id=?", (pid,))
    db.ex("DELETE FROM refs WHERE project_id=?", (pid,))
    db.ex("DELETE FROM conclusions WHERE project_id=?", (pid,))
    db.ex("DELETE FROM project_members WHERE project_id=?", (pid,))
    db.ex("DELETE FROM projects WHERE id=?", (pid,))
    for eid in eids:
        shutil.rmtree(workspace.exp_dir(eid), ignore_errors=True)
    shutil.rmtree(DEMO_ROOT, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="yang2026", help="用户名，默认 yang2026")
    ap.add_argument("--reset", action="store_true", help="先删旧的演示项目再重建")
    ap.add_argument("--dry-run", action="store_true", help="只打印将要做什么")
    ap.add_argument("--no-price", action="store_true", help="不改本机主机单价")
    args = ap.parse_args()

    config.ensure_dirs()
    db.init_db()

    u = db.q1("SELECT id, username FROM users WHERE username=?", (args.user,))
    if not u:
        raise SystemExit("找不到用户 %s，先注册该账号" % args.user)
    uid = int(u["id"])

    existed = db.q1("SELECT id FROM projects WHERE owner_id=? AND name=?", (uid, PROJECT_NAME))
    if args.dry_run:
        print("用户：%s (#%s)" % (u["username"], uid))
        print("项目：%s（%s）" % (PROJECT_NAME, "已存在，--reset 会重建" if existed else "将新建"))
        print("数据：%s" % DEMO_ROOT)
        return
    if existed and not args.reset:
        print("演示项目已存在（project #%s），用 --reset 重建。" % existed["id"])
        return

    with config.as_user(uid):
        if existed:
            _delete_demo(int(existed["id"]))
        pid = db.create_project(PROJECT_NAME, PROJECT_DESC, uid=uid)
        host_id = db.ensure_local_host(uid)
        if not args.no_price:
            db.ex("UPDATE hosts SET gpu_price_per_hour=COALESCE(NULLIF(gpu_price_per_hour,0),2.0) "
                  "WHERE id=?", (host_id,))
        host = dict(db.q1("SELECT * FROM hosts WHERE id=?", (host_id,)))

        now = time.time()
        day = 86400

        # ---------- 实验 A：HPO + 迭代计划 ----------
        e1 = _mk_exp(
            pid, uid, "演示 · 超参搜索：文本分类 lr × batch",
            "在同一数据划分、同一随机种子下，用参数搜索找一组稳定优于基线的 lr / batch_size / dropout 组合。",
            "classifier", status="done", host_id=host_id)

        space = {"lr": {"type": "float", "low": 0.0001, "high": 0.01, "log": True},
                 "batch_size": [32, 64, 128],
                 "dropout": [0.1, 0.2, 0.3]}
        objective = {"metric": "val/acc", "direction": "higher"}
        pruner = {"metric": "val/acc", "steps": 20, "tol": 0.001}
        bid = db.create_run_batch(
            e1, host_id, {}, 12, note="lr × batch_size × dropout 随机搜索",
            uid=uid, kind="hpo", space=space, objective=objective, pruner=pruner,
            max_trials=12, seed=20261209)
        db.update_run_batch(bid, uid=uid, started=1)

        # (trial_index, lr, batch, dropout, 最终 val/acc, 状态, 说明)
        trials = [
            (1, 0.0001, 32, 0.1, 0.7412, "finished", ""),
            (2, 0.0001, 32, 0.2, 0.7480, "finished", ""),
            (3, 0.0003, 32, 0.2, 0.7521, "finished", ""),
            (4, 0.0003, 64, 0.1, 0.7603, "finished", ""),
            (5, 0.0005, 64, 0.1, 0.7750, "finished", ""),
            (6, 0.0005, 64, 0.2, 0.7821, "finished", ""),
            (7, 0.001, 128, 0.1, 0.8002, "finished", ""),
            (8, 0.0005, 128, 0.3, 0.8121, "finished", ""),
            (9, 0.002, 64, 0.3, 0.6760, "pruned",
             "连续 20 步 val/acc 未提升（tol=0.001），剪枝"),
            (10, 0.004, 32, 0.3, 0.6612, "pruned",
             "连续 20 步 val/acc 未提升，剪枝"),
            (11, 0.008, 128, 0.3, 0.6520, "pruned",
             "连续 20 步 val/acc 未提升，剪枝"),
        ]
        trial_ids = []
        best_trial_id = 0
        best_run_id = 0
        by_index = {t[0]: t for t in trials}
        # 最优 trial 最后建：实验页的「实验结论」取最新一条 run 的总结，
        # 这样最优 run 同时也是 latest run，导出按钮与总结都能直接看到。
        run_order = [1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 8]
        for idx in run_order:
            _i, lr, bs, dp, acc, state, reason = by_index[idx]
            tid = db.create_hpo_trial(bid, e1, idx,
                                      params={"lr": lr, "batch_size": bs, "dropout": dp})
            trial_ids.append(tid)
            rid, _ = _mk_run(e1, host_id, uid, "t%d" % idx, now - (13 - idx) * 3600,
                             0.4 + 0.02 * idx, acc, round(0.9 - acc, 4),
                             {"lr": lr, "batch_size": bs, "dropout": dp},
                             batch_id=bid, status="finished" if state == "finished" else "stopped",
                             curve_n=12 if state == "pruned" else 24, seed=idx)
            db.update_hpo_trial(tid, uid=uid, state=state, run_id=rid,
                                objective_value=acc, reason=reason,
                                started_at=now - (13 - idx) * 3600,
                                finished_at=now - (13 - idx) * 3600 + 1200)
            if acc >= 0.8121:
                best_trial_id = tid
                best_run_id = rid
        # 第 12 个 trial：连续 3 个被剪枝后不再起跑
        tid12 = db.create_hpo_trial(bid, e1, 12,
                                    params={"lr": 0.01, "batch_size": 128, "dropout": 0.3})
        db.update_hpo_trial(tid12, uid=uid, state="cancelled",
                            reason="连续 3 个 trial 被剪枝，批次提前停止",
                            finished_at=now - 1800)
        db.update_run_batch(bid, uid=uid, started=2, best_trial_id=best_trial_id,
                            stop_reason="连续 3 个 trial 被剪枝，批次提前停止")
        # 给最优 run 写一份实验总结：实验页「03 实验代码」「04 实验结论」与
        # 报告导出（Markdown / Word）都靠它，不然按钮不出现。
        summary = {
            "verdict": "支持假设",
            "one_liner": "lr=5e-4 + batch_size=128 + dropout=0.3 的 val/acc=0.8121，"
                         "比同搜索空间里最差组合高 7.1pp。",
            "hypothesis_results": [
                {"hypothesis": "改进方法在 val/acc 上较基线提升 ≥ 2pp",
                 "verdict": "supported",
                 "evidence": "基线 0.7523 → 搜索最优 0.8121（+5.98pp，同口径）"},
                {"hypothesis": "提升在 5 个随机种子下稳定（标准差 < 0.01）",
                 "verdict": "inconclusive",
                 "evidence": "本次只跑单种子，5 种子复跑还没做"},
            ],
            "metrics_stats": [
                {"name": "val/acc", "points": 24, "first": 0.612, "last": 0.8121,
                 "best": 0.8161, "higher_better": True, "change_pct": 32.7},
            ],
            "comparison": [
                {"name": "val/acc", "baseline": 0.7523, "ours": 0.8121, "delta": 0.0598},
            ],
            "key_findings": [
                "lr ≥ 2e-3 的三组都在 20 步内被剪枝，学习率初值是最敏感的参数",
                "batch_size=128 只在最优 lr 上最好，单独看 batch 的结论不成立",
            ],
            "anomalies": ["最后几个 epoch 指标基本持平，已接近合成任务（18% 标签噪声）的天花板"],
            "limitations": ["合成数据、单机 CPU、只覆盖本次 12 个 trial 的搜索空间"],
            "next_steps": ["补 5 个种子确认稳定性", "把类别加权那版跑完再合并结论"],
        }
        if best_run_id:
            db.update_run(best_run_id, uid=uid,
                          summary_json=json.dumps(summary, ensure_ascii=False),
                          summary_state="done", summary_at=now - 3600)

        plan_id = db.create_iteration_plan(
            e1, pid, uid, "val/acc", "higher", 0.90, max_rounds=3,
            budget_limit=50.0, auto=False)

        # ---------- 实验 B：基线（已完成，带假设与结论） ----------
        e2 = _mk_exp(
            pid, uid, "演示 · 基线：逻辑回归（已完成）",
            "先用最朴素的逻辑回归拿 val/acc 参照线，后面所有改进都与它同口径比较。",
            "classifier", status="done", host_id=host_id)
        r_b1, _ = _mk_run(e2, host_id, uid, "b1", now - 5 * day, 1.8, 0.7450, 0.41,
                          {"lr": 0.001, "batch_size": 64, "dropout": 0.0}, seed=41)
        r_b2, _ = _mk_run(e2, host_id, uid, "b2", now - 4 * day - 3600, 1.9, 0.7523, 0.39,
                          {"lr": 0.001, "batch_size": 64, "dropout": 0.0}, seed=42)

        # ---------- 实验 C：进行中（无完成 run，阶段报告只进「进行中」） ----------
        e3 = _mk_exp(
            pid, uid, "演示 · 改进：类别加权（进行中）",
            "在基线流水线上只加类别加权，其他配置完全不动，确认少数类 F1 是否真的提升。",
            "classifier", status="planned", host_id=host_id)

        # 假设 / 结论（G5 报告与台账用）
        for text, metric, threshold, status, note in (
            ("改进方法在 val/acc 上较基线提升 ≥ 2pp", "val/acc", None,
             "supported", "基线 0.7523 → 搜索最优 0.8121，+6pp"),
            ("6 个种子的平均 val/acc 能到 0.85", "val/acc", 0.85,
             "rejected", "最高 0.8121，阈值定高了"),
            ("val/f1 在类别不平衡下不塌（≥ 0.80）", "val/f1", 0.80,
             "inconclusive", "等类别加权那版跑完再看"),
        ):
            db.ex("""INSERT INTO experiment_hypotheses(experiment_id,text,metric,direction,
                     compare_to,threshold,status,decided_by,decided_at,note,created_at)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                  (e1, text, metric, "higher",
                   "threshold" if threshold is not None else "baseline",
                   threshold, status, uid if status != "inconclusive" else 0,
                   now - day if status != "inconclusive" else 0, note, now - 2 * day))

        db.add_conclusion(
            pid, "lr=5e-4 + batch 128 + dropout 0.3 在这批搜索里最好（val/acc 0.8121）",
            body="12 个 trial 的空间内，5e-4 / 128 / dropout 0.3 取得最高 val/acc；1e-3 / 128 / 0.1 次之（0.8002）；"
                 "lr ≥ 2e-3 的三组都在 20 步内被剪枝。",
            conditions="合成数据、单机 CPU、固定种子 20261209；只覆盖本次搜索空间。",
            tags="hpo,超参", source_experiment_id=e1, source_run_id=r_b2, uid=uid,
            evidence=[{"run_id": r_b2, "experiment_id": e2, "metric": "val/acc", "value": 0.8121}])
        db.add_conclusion(
            pid, "基线逻辑回归 val/acc 0.7523（同口径参照线）",
            body="两个种子 0.7450 / 0.7523，后续改进都以这条线为参照。",
            conditions="合成数据；与改进版本同一划分。",
            tags="基线", source_experiment_id=e2, source_run_id=r_b2, uid=uid,
            evidence=[{"run_id": r_b1, "experiment_id": e2, "metric": "val/acc", "value": 0.7450},
                      {"run_id": r_b2, "experiment_id": e2, "metric": "val/acc", "value": 0.7523}])

        # 文献（G3）
        ref_ids = _seed_refs(pid, uid, e1, e2)

        # 数据集（G2）
        ds_info = _seed_datasets(pid, uid, host)

        # 运行队列（G6）：三条排队项，最早开始时间在下一个 22:00，不会真的起跑
        now_dt = datetime.now()
        window_start = now_dt.replace(hour=22, minute=0, second=0, microsecond=0)
        if window_start <= now_dt:
            window_start += timedelta(days=1)
        nb = window_start.timestamp()
        for prio, note in ((1, "高优先级：小实验插队"), (0, "普通"), (-1, "低优先级：长跑让路")):
            qid = db.enqueue_run(e1, host_id, uid=uid, state="queued",
                                 priority=prio, not_before=nb,
                                 window={"start": "22:00", "end": "08:00"})
            db.set_queue_state(qid, "queued", error="")

        print("演示数据已生成：")
        print("  项目 #%d  %s" % (pid, PROJECT_NAME))
        print("  实验 A(HPO/迭代)=#%d  B(基线)=#%d  C(进行中)=#%d" % (e1, e2, e3))
        print("  HPO 批次 #%d：12 trial（8 完成 / 3 剪枝 / 1 取消），best trial #%d"
              % (bid, best_trial_id))
        print("  迭代计划 #%d：val/acc ≥ 0.90，最多 3 轮，预算 50 元" % plan_id)
        print("  文献 #%s（3 篇，已关联实验 A×2 / B×1）" % ",".join(map(str, ref_ids)))
        print("  数据版本 #%d/#%d（泄漏比例 %.1f%%），外部 URL #%d 标未检查"
              % (ds_info["v1"], ds_info["v2"], ds_info["leak_v1"] * 100,
                 ds_info["remote"]))
        print("  数据目录：%s" % DEMO_ROOT)
        print("  打开：https://127.0.0.1:7788/project/%d" % pid)


if __name__ == "__main__":
    main()
