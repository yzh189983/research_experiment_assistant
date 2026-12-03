"""给第 13 版（实验台账）造演示数据，追加到「演示 · 文本分类调优」项目里。

覆盖 N1–N8 在界面上能看到的东西：

- N1 假设台账：E9 挂 3 条假设（建议支持 / 已判不支持 / 已判证据不足）
- N2 组合矩阵：3 个新实验（基线 / 改进 / 消融），指标、Δ、判据命中、缺失项都有
- N3 失败聚类：E10 里 5 条失败 run，分 2 类（OOM、文件缺失）
- N4 参数敏感性：E10 的 6 条 run 扫 lr / batch_size / dropout；E8、E9 参数固定，展示「样本不足」
- N5 步骤流水线：E9 上 3 条流水线（完成 / 中途失败 / 排队中），带步骤时间线
- N6 差异归因：E10 相邻两条 run 的数据版本、代码、超参都不同
- N7 跨实验合并：E8、E9 各自前 3 条 run 作 A 组、后 3 条作 B 组，两个实验可合并（k=2）
- N8 成本-收益：所有 run 都带主机单价与时长，ROI 有数

用法：
    python scripts/seed_demo_v13.py           # 幂等：已存在 v13 演示实验就跳过
    python scripts/seed_demo_v13.py --reset   # 先删旧的 v13 演示数据再重建
"""
import argparse
import json
import os
import random
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
os.chdir(ROOT)

import config  # noqa: E402
from core import db, gitlineage, workspace  # noqa: E402
import seed_demo as demo  # noqa: E402

TAG = "v13demo"
PROJECT_NAME = demo.PROJECT_NAME
# runs.dataset_json 的标准结构是「数据版本清单」（F1），N6 归因靠 name/version/hash 比对
DATASET_V1 = [{"id": 1, "name": "demo/text-clf", "version": "v1", "rows": 5200,
               "hash": "c07d51e4", "url": "", "status": "ok"}]
DATASET_V2 = [{"id": 1, "name": "demo/text-clf", "version": "v2", "rows": 4800,
               "hash": "9f1c3a2b", "url": "", "status": "ok"}]
HOURLY = 2.0

CRITERIA = {"success": [{"metric": "val/acc", "op": "gte", "threshold": 0.82}],
            "failure": [{"metric": "val/acc", "op": "lte", "threshold": 0.78}]}


def _blob(acc_last, seed, loss_last=0.31):
    """12 个点的指标序列，末点精确等于给定值（便于假设/矩阵判定）。"""
    rnd = random.Random(seed)
    accs, losses, f1s = [], [], []
    for i in range(12):
        r = i / 11.0
        acc = acc_last - (1 - r) * 0.03 + rnd.gauss(0, 0.0006)
        accs.append(round(acc, 4))
        losses.append(round(loss_last + (1 - r) * 0.12 + rnd.gauss(0, 0.001), 4))
        f1s.append(round(acc - 0.021 + rnd.gauss(0, 0.0005), 4))
    accs[-1] = round(acc_last, 4)
    return {"train/loss": losses, "val/acc": accs, "val/f1": f1s}


def _new_experiment(pid, uid, title, innovation, src_eid):
    src = db.q1("SELECT plan_json, code_json FROM experiments WHERE id=?", (int(src_eid),)) or {}
    eid = db.ex("""INSERT INTO experiments(user_id,project_id,title,innovation,plan_json,
                     code_json,status,tags,exec_target,default_host_id,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (uid, pid, title, innovation, src.get("plan_json") or "{}",
                 src.get("code_json") or "{}", "done", TAG, "local", 1, db.now(), db.now()))
    return int(eid)


def _lock_criteria(eid, uid):
    db.update_experiment(eid, uid=uid,
                         criteria_json=json.dumps(CRITERIA, ensure_ascii=False),
                         criteria_locked=1, criteria_locked_at=db.now())


def _mk(eid, uid, tag, started, hours, acc, params, dataset, seed, sha, lines):
    rid, dirpath, _ = demo._mk_run(
        eid, 1, uid, tag, started, hours, _blob(acc, seed),
        lines, params=params, dataset=dataset, git_sha=sha)
    return rid, dirpath


def _code_of(eid):
    exp = db.get_experiment(int(eid)) or {}
    try:
        return json.loads(exp.get("code_json") or "{}")
    except ValueError:
        return {}


def _variant(code, pairs):
    """复制一份代码，按 (旧串, 新串) 逐条替换，制造真实可 diff 的代码差异。"""
    out = json.loads(json.dumps(code))
    for f in out.get("files") or []:
        body = f.get("content") or ""
        for old, new in pairs:
            if old in body:
                body = body.replace(old, new, 1)
        f["content"] = body
    return out


def _commit(eid, code, message):
    """写进工作区并提交一次快照，返回真实 commit SHA —— N6 归因靠它算代码差异。"""
    workspace.write_files(int(eid), code)
    return gitlineage.commit_snapshot(int(eid), code, None, message=message)


def _kill_run(eid, host_id, uid, tag, started, lines, git_sha=""):
    dirpath = os.path.join(demo.DEMO_ROOT, "u%d" % uid, "demo-e%d-r%s" % (eid, tag))
    os.makedirs(dirpath, exist_ok=True)
    rid = db.create_run(eid, host_id, remote_dir=dirpath, local_dir=dirpath, uid=uid,
                        git_sha=git_sha or ("%040x" % random.getrandbits(160)))
    db.update_run(rid, status="failed", exit_code="2", started_at=started,
                  finished_at=started + 420, heartbeat_at=started + 420,
                  log_tail="\n".join(lines[-40:]),
                  dataset_json=json.dumps(DATASET_V1, ensure_ascii=False),
                  env_json=json.dumps({"python": "3.11.9", "cuda": "12.1",
                                       "gpu": ["GPU0 NVIDIA RTX 4090 24G"],
                                       "cwd": dirpath}, ensure_ascii=False))
    return rid


def _cleanup():
    ids = [int(r["id"]) for r in db.q(
        "SELECT id FROM experiments WHERE COALESCE(tags,'') LIKE ?", (f"%{TAG}%",))]
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    runs = [int(r["id"]) for r in db.q(f"SELECT id FROM runs WHERE experiment_id IN ({ph})",
                                       tuple(ids))]
    if runs:
        p = ",".join("?" * len(runs))
        for table in ("metrics", "artifacts", "events"):
            db.ex(f"DELETE FROM {table} WHERE run_id IN ({p})", tuple(runs))
    for table in ("run_queue", "run_batches", "experiment_hypotheses", "runs",
                  "events", "audit_log"):
        db.ex(f"DELETE FROM {table} WHERE experiment_id IN ({ph})", tuple(ids))
    db.ex(f"DELETE FROM conclusions WHERE source_experiment_id IN ({ph})", tuple(ids))
    db.ex(f"DELETE FROM experiments WHERE id IN ({ph})", tuple(ids))
    return ids


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="先删掉旧的 v13 演示实验")
    ap.add_argument("--user", default="admin")
    args = ap.parse_args()

    config.ensure_dirs()
    db.init_db()
    u = db.q1("SELECT id FROM users WHERE username=?", (args.user,))
    if not u:
        raise SystemExit("找不到用户 %s" % args.user)
    uid = int(u["id"])
    pid_row = db.q1("SELECT id FROM projects WHERE owner_id=? AND name=?", (uid, PROJECT_NAME))
    if not pid_row:
        raise SystemExit("先跑 python scripts/seed_demo.py 造演示项目")
    pid = int(pid_row["id"])

    with config.as_user(uid):
        if _cleanup():
            print("已清理旧的 v13 演示实验")
        elif db.q("SELECT 1 FROM experiments WHERE COALESCE(tags,'') LIKE ?", (f"%{TAG}%",)):
            print("v13 演示实验已存在，跳过（加 --reset 可重建）")
            return

        now = time.time()
        day = 86400
        src = [int(r["id"]) for r in db.q(
            "SELECT id FROM experiments WHERE project_id=? AND id NOT IN "
            "(SELECT id FROM experiments WHERE COALESCE(tags,'') LIKE ?) ORDER BY id", (pid, f"%{TAG}%"))]
        if len(src) < 3:
            raise SystemExit("演示项目里的实验不足 3 个，先跑 seed_demo.py")

        # ---------- 三个实验 ----------
        e8 = _new_experiment(pid, uid, "基线 vs 小步改进（v13 演示）",
                             "前 3 个种子 lr=1e-3，后 3 个 lr=7e-4，给跨实验合并当 A/B 组。", src[0])
        e9 = _new_experiment(pid, uid, "改进 · lr=7e-4（v13 演示）",
                             "同一实验内 lr=1e-3 vs 7e-4，与上一个实验做同一对比的跨实验合并。", src[1])
        e10 = _new_experiment(pid, uid, "消融 · 去 dropout（v13 演示）",
                              "对比 dropout 0 vs 0.2，顺便记录两次 CUDA OOM。", src[2])
        for eid in (e8, e9):
            _lock_criteria(eid, uid)

        # 真实 commit：E8/E9 各一次（代码不变，只换超参），E10 两次（第二版关了类别加权）
        sha8 = _commit(e8, _code_of(e8), "基线代码")
        sha9 = _commit(e9, _code_of(e9), "特征标准化 + 类别加权")
        code10 = _code_of(e10)
        sha10a = _commit(e10, code10, "消融 v1：开着类别加权")
        sha10b = _commit(e10, _variant(code10, [("USE_CLASS_WEIGHT = True",
                                                 "USE_CLASS_WEIGHT = False"),
                                                ("EPOCHS = 120", "EPOCHS = 160")]),
                         "消融 v2：关掉类别加权")

        base = now - 2 * day
        # ---------- E8：前 3 条 lr=1e-3（A 组）、后 3 条 lr=7e-4（B 组） ----------
        for i, (lr, acc) in enumerate(((0.001, 0.7965), (0.001, 0.7982), (0.001, 0.7975),
                                       (0.0007, 0.8010), (0.0007, 0.8025), (0.0007, 0.8040))):
            _mk(e8, uid, "b%d" % (i + 1), base + i * 3 * 3600, 1.5, acc,
                {"lr": lr, "batch_size": 32, "dropout": 0.1, "seed": 42 + i},
                DATASET_V1, 100 + i, sha8,
                ["[1/4] 加载 demo/text-clf（5200 行）",
                 "[2/4] 拟合 TF-IDF + 逻辑回归，lr=%g" % lr,
                 "[3/4] seed=%d val/acc=%.4f" % (42 + i, acc),
                 "[4/4] 写 metrics.csv / curves.png"])

        # ---------- E9：前 3 条 lr=1e-3（A 组）、后 3 条 lr=7e-4（B 组） ----------
        e9_runs = []
        for i, (lr, acc) in enumerate(((0.001, 0.8115), (0.001, 0.8128), (0.001, 0.8122),
                                       (0.0007, 0.8351), (0.0007, 0.8368), (0.0007, 0.8359))):
            rid, _ = _mk(e9, uid, "s%d" % (i + 1), base + day + i * 2.5 * 3600, 2.0, acc,
                         {"lr": lr, "batch_size": 32, "dropout": 0.1, "seed": 42 + i},
                         DATASET_V1, 200 + i, sha9,
                         ["[1/5] lr=%g batch_size=32" % lr,
                          "[2/5] seed=%d 训练 12 epoch" % (42 + i),
                          "[3/5] val/acc=%.4f" % acc,
                          "[4/5] 写 metrics.csv / predictions.csv",
                          "[5/5] 完成"])
            e9_runs.append(rid)

        # ---------- E10：参数扫描（敏感性）+ 数据版本变化（归因）+ 5 条失败（聚类） ----------
        db.update_experiment(e10, uid=uid,
                             criteria_json=json.dumps(CRITERIA, ensure_ascii=False))
        scan = ((0.0008, 32, 0.0, 0.8125), (0.0008, 64, 0.2, 0.8150),
                (0.0008, 32, 0.2, 0.8135), (0.0005, 32, 0.0, 0.8360),
                (0.0005, 64, 0.2, 0.8390), (0.0005, 64, 0.0, 0.8375))
        for i, (lr, bs, dropout, acc) in enumerate(scan):
            dataset = DATASET_V1 if i < 3 else DATASET_V2
            _mk(e10, uid, "a%d" % (i + 1), base + 1.5 * day + i * 3600, 1.0, acc,
                {"lr": lr, "batch_size": bs, "dropout": dropout, "seed": 42 + i},
                dataset, 300 + i, sha10a if i < 3 else sha10b,
                ["[1/4] lr=%g batch_size=%d dropout=%g" % (lr, bs, dropout),
                 "[2/4] 数据 %s %s（%d 行，hash %s）" % (dataset[0]["name"], dataset[0]["version"],
                                                        dataset[0]["rows"], dataset[0]["hash"]),
                 "[3/4] val/acc=%.4f" % acc,
                 "[4/4] 完成"])
        oom = ["[2/3] 载入 train.csv（5200 行）",
               "RuntimeError: CUDA out of memory. Tried to allocate 2.00 GiB "
               "(GPU 0; 23.65 GiB total capacity)"]
        for j in range(3):
            _kill_run(e10, 1, uid, "o%d" % (j + 1), base + 0.6 * day + j * 1800,
                      oom + ["[3/3] 进程结束 exit_code=2"], git_sha=sha10b)
        missing = ["[1/3] 读 /data/demo/val.csv",
                   "FileNotFoundError: [Errno 2] No such file or directory: "
                   "'/data/demo/val.csv'"]
        for j in range(2):
            _kill_run(e10, 1, uid, "m%d" % (j + 1), base + 0.8 * day + j * 1800,
                      missing + ["[3/3] 进程结束 exit_code=2"], git_sha=sha10b)

        # ---------- N1 假设台账（挂 E9） ----------
        db.add_hypothesis(e9, "lr=7e-4 的 val/acc 比 lr=1e-3 基线高 ≥1pp",
                          metric="val/acc", direction="higher",
                          compare_to="baseline", note="核心假设，6 个种子足够", uid=uid)
        db.add_hypothesis(e9, "6 个种子的平均 val/acc 能到 0.85",
                          metric="val/acc", direction="higher",
                          compare_to="threshold", threshold=0.85,
                          note="冲指标用，不达就换模型", uid=uid)
        h3 = db.add_hypothesis(e9, "val/f1 也应在 0.83 以上（类别不平衡下不塌）",
                               metric="val/f1", direction="higher",
                               compare_to="threshold", threshold=0.83, uid=uid)
        h2 = db.q1("SELECT id FROM experiment_hypotheses WHERE experiment_id=? AND metric='val/acc' "
                   "AND compare_to='threshold' ORDER BY id DESC LIMIT 1", (e9,))
        if h2:
            db.update_hypothesis(int(h2["id"]), status="rejected", decided_by=uid,
                                 decided_at=db.now(), note="最高 0.8368，阈值定高了，先不改")
        if h3:
            db.update_hypothesis(int(h3), status="inconclusive", decided_by=uid,
                                 decided_at=db.now(),
                                 note="0.8148 只在边缘，等类别加权那版跑完再看")

        # ---------- N5 流水线（挂 E9） ----------
        t0 = now - 3 * 3600
        p1 = [{"name": "prepare", "entry": "train.py", "depends_on": [], "index": 0,
               "status": "done", "run_id": e9_runs[0], "error": "",
               "started_at": t0, "finished_at": t0 + 380},
              {"name": "train", "entry": "train.py", "depends_on": ["prepare"], "index": 1,
               "status": "done", "run_id": e9_runs[1], "error": "",
               "started_at": t0 + 380, "finished_at": t0 + 2900},
              {"name": "eval", "entry": "eval.py", "depends_on": ["train"], "index": 2,
               "status": "done", "run_id": e9_runs[2], "error": "",
               "started_at": t0 + 2900, "finished_at": t0 + 3380}]
        b1 = db.create_run_batch(e9, 1, {}, 3, note="预处理 → 训练 → 评测（v13 演示）",
                                 uid=uid, kind="pipeline", steps=p1)
        p2 = [{"name": "prepare", "entry": "train.py", "depends_on": [], "index": 0,
               "status": "done", "run_id": e9_runs[3], "error": "",
               "started_at": t0 - 7200, "finished_at": t0 - 6900},
              {"name": "train", "entry": "train.py", "depends_on": ["prepare"], "index": 1,
               "status": "failed", "run_id": e9_runs[4], "error": "退出码 2，步骤失败",
               "started_at": t0 - 6900, "finished_at": t0 - 6600},
              {"name": "eval", "entry": "eval.py", "depends_on": ["train"], "index": 2,
               "status": "skipped", "run_id": 0,
               "error": "因 train（failed）未完成，未执行",
               "started_at": None, "finished_at": t0 - 6600}]
        b2 = db.create_run_batch(e9, 1, {}, 3, note="训练挂了，评测被跳过（v13 演示）",
                                 uid=uid, kind="pipeline", steps=p2)
        p3 = [{"name": "prepare", "entry": "train.py", "depends_on": [], "index": 0,
               "status": "pending", "run_id": 0},
              {"name": "train", "entry": "train.py", "depends_on": ["prepare"], "index": 1,
               "status": "pending", "run_id": 0},
              {"name": "eval", "entry": "eval.py", "depends_on": ["train"], "index": 2,
               "status": "pending", "run_id": 0}]
        b3 = db.create_run_batch(e9, 1, {}, 3, note="排队中，可点「取消流水线」（v13 演示）",
                                 uid=uid, kind="pipeline", steps=p3)
        db.update_run_batch(b1, started=2)
        db.update_run_batch(b2, started=2)
        for bid, steps in ((b1, p1), (b2, p2), (b3, p3)):
            for s in steps:
                qid = db.enqueue_run(e9, 1, [], uid=uid)
                db.queue_bind_batch(qid, bid, s["index"])
                if s["status"] == "pending":
                    continue          # 保持 queued，「取消流水线」才有效
                db.set_queue_state(qid, "done" if s["status"] == "done" else
                                   ("failed" if s["status"] == "failed" else "skipped"),
                                   run_id=s.get("run_id") or None,
                                   error=s.get("error") or "")

        db.add_event(e9, None, "v13 演示数据已造好：3 条假设、3 条流水线", kind="stage")

        print("第 13 版演示数据已生成：")
        print("  项目 #%d  %s" % (pid, PROJECT_NAME))
        print("  实验 E8=#%d（A/B 各 3 runs）  E9=#%d（A/B 各 3 runs）  E10=#%d（扫描 6 + 失败 5）"
              % (e8, e9, e10))
        print("  流水线批次 B1=#%d  B2=#%d  B3=#%d" % (b1, b2, b3))
        print("  打开：https://127.0.0.1:7788/project/%d?tab=experiments" % pid)
        print("  实验页：https://127.0.0.1:7788/exp/%d" % e9)


if __name__ == "__main__":
    main()
