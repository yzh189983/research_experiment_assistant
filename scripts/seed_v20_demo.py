#!/usr/bin/env python3
"""第二十版（H1–H6）页面演示数据：给指定账号造一套「点得到」的数据。

覆盖：
- H1 研究想法池：3 个收件箱 + 1 个评估中（带评分与文献）+ 1 个已放弃（带原因）
- H2 数据集同步：1 个已完成（校验通过、可登记版本）+ 1 个进行中（进度条）
- H3 开跑前试跑：一条通过的 smoke run（含 @@SMOKE_OK 与指标摘要）
- H4 运行进度预测：源 run 的实际时长 + 一条正在跑的 run 的 ETA 区间
- H5 检查点登记：4 个 checkpoint（step / 指标 / best / last）+ 1 个 .joblib 待确认
- H6 多种子重复：kind='replication' 批次 #1（3 个不同 seed 的 run 与汇总）

用法：
    python3 scripts/seed_v20_demo.py --user yang2026
    python3 scripts/seed_v20_demo.py --user yang2026 --reset   # 先删再建

幂等：同名演示项目已存在时跳过（--reset 重建）。只动演示项目与
数据根下 `demo-v20/` 的演示文件，不碰该账号其它项目。
"""
import argparse
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import config  # noqa: E402
from core import db  # noqa: E402
from core.analysis import eta as eta_mod, replication as repl  # noqa: E402
from core.execution import smoke as smoke_mod  # noqa: E402
from core.infra import workspace  # noqa: E402
from core.integration import artifacts as artifacts_mod, checkpoints as ckpt  # noqa: E402

PROJECT_NAME = "演示 · 第20版从想法到重复"
PROJECT_DESC = ("第二十版 H1–H6 演示数据：想法池、数据同步、试跑、ETA、"
                "检查点登记、多种子重复。整项目可删。")
def _demo_root(uid):
    """演示文件放本机执行工作目录下：检查点保鲜检查按 host.workdir 解析相对路径。"""
    return os.path.join(config.DATA_DIR, "local-runs", "u%d" % int(uid), "demo-v20")

CODE = {
    "entry": "main.py",
    "files": [
        {"path": "main.py", "content": (
            "import os\n"
            "SMOKE = os.environ.get('REKIT_SMOKE') == '1'\n"
            "STEPS = 2 if SMOKE else 20\n"
            "for step in range(1, STEPS + 1):\n"
            "    print(f'@@METRIC name=val/acc value={0.60 + step * 0.01:.4f} "
            "step={step}', flush=True)\n"
            "print('@@SMOKE_OK' if SMOKE else 'done', flush=True)\n")},
        {"path": "requirements.txt", "content": "# 纯标准库\n"},
    ],
}

PLAN = {
    "title": "反事实一致性 × 医学 VQA",
    "core_claim": "AIC 比单一置信度更能区分幻觉样本",
    "metrics": [{"name": "val/acc", "higher_better": True}],
    "datasets": [{"name": "SLAKE"}],
}


def _user(username):
    row = db.q1("SELECT * FROM users WHERE username=?", (username,))
    if row:
        return dict(row)
    row = db.q1("SELECT * FROM users ORDER BY id LIMIT 1")
    if not row:
        raise SystemExit("库里没有用户：先注册一个账号再跑演示数据")
    print("用户 %s 不存在，改用 %s" % (username, row["username"]))
    return dict(row)


def _reset(pid):
    """只删演示项目相关的行；先删子表，再删主表。"""
    with db.transaction():
        db.ex("DELETE FROM data_transfers WHERE project_id=?", (pid,))
        db.ex("DELETE FROM idea_refs WHERE idea_id IN "
              "(SELECT id FROM research_ideas WHERE project_id=?)", (pid,))
        db.ex("DELETE FROM research_ideas WHERE project_id=?", (pid,))
        for r in db.q("SELECT id FROM experiments WHERE project_id=?", (pid,)):
            eid = int(r["id"])
            db.ex("DELETE FROM metrics WHERE run_id IN "
                  "(SELECT id FROM runs WHERE experiment_id=?)", (eid,))
            db.ex("DELETE FROM events WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM experiment_refs WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM artifacts WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM checkpoint_meta WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM run_leases WHERE run_id IN "
                  "(SELECT id FROM runs WHERE experiment_id=?)", (eid,))
            db.ex("DELETE FROM run_batches WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM runs WHERE experiment_id=?", (eid,))
            db.ex("DELETE FROM experiments WHERE id=?", (eid,))
        db.ex("DELETE FROM project_datasets WHERE project_id=?", (pid,))
        db.ex("DELETE FROM refs WHERE project_id=?", (pid,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (pid,))
        db.ex("DELETE FROM projects WHERE id=?", (pid,))


def _make_files(uid):
    """给检查点造几个真实存在的远端文件，避免一打开就全是「已失效」。"""
    demo_root = _demo_root(uid)
    if os.path.isdir(demo_root):
        shutil.rmtree(demo_root, ignore_errors=True)
    run_dir = os.path.join(demo_root, "run1", "outputs")
    os.makedirs(run_dir, exist_ok=True)
    sizes = {"checkpoint-5.pt": 2 * 1024 ** 2, "checkpoint-10.pt": 2 * 1024 ** 2,
             "checkpoint-15.pt": 2 * 1024 ** 2, "checkpoint-20.pt": 2 * 1024 ** 2,
             "model_main.joblib": 4096}
    for name, size in sizes.items():
        with open(os.path.join(run_dir, name), "wb") as f:
            f.truncate(size)
    return os.path.join(demo_root, "run1")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="yang2026")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    db.init_db()
    user = _user(args.user)
    uid = int(user["id"])
    config.set_current_uid(uid)   # 让默认 uid 的 db 调用也归到该账号
    host_id = db.ensure_local_host(uid)
    now = db.now()
    pid = int((db.q1("SELECT id FROM projects WHERE owner_id=? AND name=?",
                     (uid, PROJECT_NAME)) or {}).get("id") or 0)
    if args.dry_run:
        print("计划：项目「%s」（已存在 #%s），用户 %s" % (PROJECT_NAME, pid or "新建",
                                                        user["username"]))
        return
    if pid and not args.reset:
        print("演示项目已存在（#%s）：加 --reset 重建" % pid)
        return
    if pid:
        _reset(pid)
        pid = 0
    run_dir = _make_files(uid)
    # 本机主机的 sftp 替身以 workdir 为根：remote_dir 存相对 workdir 的路径，
    # 检查点保鲜检查与产物下载才找得到文件。
    host_row = db.get_host(host_id) or {}
    workdir = str(host_row.get("workdir") or "")
    remote_rel = os.path.relpath(run_dir, workdir) if workdir else run_dir

    with db.transaction():
        pid = db.ex("INSERT INTO projects(owner_id,name,description,created_at,updated_at) "
                    "VALUES(?,?,?,?,?)", (uid, PROJECT_NAME, PROJECT_DESC, now, now))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (pid, uid, "owner", now))
        eid = db.ex("""INSERT INTO experiments(user_id,project_id,title,innovation,status,
                        mode,exec_target,default_host_id,created_at,updated_at,
                        plan_json,code_json,criteria_json)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (uid, pid, "演示 · 反事实一致性：医学 VQA 幻觉检测",
                     "在医学 VQA 上，把反事实问题下的答案一致性（AIC）与 epistemic 信号"
                     "组合起来，能否比单一置信度更好地把幻觉样本区分出来？",
                     "done", "autonomous", "local", host_id, now, now,
                     json.dumps(PLAN, ensure_ascii=False), json.dumps(CODE),
                     json.dumps({"success": ["val/acc 提升 1 个点"]})))
    workspace.write_files(eid, CODE)

    # H1 想法池
    ref1 = db.ex("INSERT INTO refs(project_id,title,authors,year,venue,added_by,created_at) "
                 "VALUES(?,?,?,?,?,?,?)",
                 (pid, "Counterfactual Consistency for Hallucination Detection",
                  "Li et al.", 2023, "ACL", uid, now))
    ref2 = db.ex("INSERT INTO refs(project_id,title,authors,year,venue,added_by,created_at) "
                 "VALUES(?,?,?,?,?,?,?)",
                 (pid, "Epistemic Uncertainty in Medical VQA", "Wang et al.", 2024,
                  "MICCAI", uid, now))
    idea_main = db.create_idea(
        pid, "用反事实一致性检测医学 VQA 幻觉", uid=uid,
        pitch="把反事实问题下的答案一致性作为幻觉信号",
        detail="在 SLAKE / VQA-RAD 上构造反事实问题，比较 AIC 与原始置信度的区分能力。",
        source="组会 12-08 讨论", tags="幻觉检测,医学VQA", status="evaluating",
        novelty=4, feasibility=4, data_ready=3, cost_level=2)
    db.link_idea_ref(idea_main, ref1, "source")
    db.link_idea_ref(idea_main, ref2, "related")
    db.create_idea(pid, "小样本下的 LoRA 秩选择", uid=uid,
                   pitch="秩不是越大越好，想验证 4/8/16 在小样本上的差异",
                   tags="LoRA,小样本", status="inbox")
    db.create_idea(pid, "把训练日志做失败聚类", uid=uid,
                   pitch="按报错签名聚类，先修最常出现的一类", tags="工程",
                   status="inbox")
    db.create_idea(pid, "跨数据集迁移的校准", uid=uid, tags="校准", status="dropped",
                   decision_note="数据拿不到，先搁置")
    db.create_idea(pid, "反事实一致性用于报告生成", uid=uid, pitch="已有基线可改",
                   tags="生成", status="inbox")

    # H2 数据集 + 同步任务
    dsid = db.add_project_dataset(pid, "SLAKE 1.0", uid=uid, version="v1",
                                  url="/data/slake", url_type="path",
                                  license_name="CC BY 4.0", status="confirmed")
    files = []
    for split, n in (("train", 6), ("val", 2), ("test", 2)):
        for k in range(n):
            files.append({"rel_path": "%s/f%d.jpg" % (split, k), "size": 1024 + k,
                          "mtime": now, "sha256": "%064x" % (k + len(split)),
                          "sampled": 0})
    db.replace_dataset_files(dsid, pid, files, {"source": "data_sync",
                                                "host": "GPU-01", "root": "/data/slake"})
    db.create_transfer({
        "user_id": uid, "project_id": pid, "dataset_id": dsid, "direction": "push",
        "source_host_id": 0, "target_host_id": host_id,
        "source_path": os.path.join(_demo_root(uid), "SLAKE"),
        "target_path": "/data/slake", "state": "done",
        "files_total": 10, "files_done": 10,
        "bytes_total": 2 * 1024 ** 3, "bytes_done": 2 * 1024 ** 3,
        "manifest_json": json.dumps({"root": "/data/slake", "host": "本机",
                                     "files": 10, "bytes": 2 * 1024 ** 3,
                                     "sample": files}),
        "verify_json": json.dumps({"ok": True, "checked_files": 10, "missing": [],
                                   "size_diff": [], "hash_diff": [],
                                   "extra_in_target": 0, "sampled": 0}),
        "started_at": now - 300, "finished_at": now - 240})
    db.create_transfer({
        "user_id": uid, "project_id": pid, "direction": "push",
        "source_host_id": 0, "target_host_id": host_id,
        "source_path": os.path.join(_demo_root(uid), "VQA-RAD"),
        "target_path": "/data/vqa-rad", "state": "running",
        "files_total": 4200, "files_done": 1720,
        "bytes_total": 18 * 1024 ** 3, "bytes_done": 7 * 1024 ** 3,
        "started_at": now - 600})

    # H5 源 run + 检查点
    source = db.create_run(eid, host_id, remote_dir=remote_rel, local_dir="", uid=uid)
    db.update_run(source, uid=uid, status="finished", started_at=now - 7200,
                  finished_at=now - 3600, git_sha="deadbeef1234",
                  env_json=json.dumps({"seed": 123}),
                  dataset_json=json.dumps([{"id": dsid, "name": "SLAKE 1.0",
                                            "version": "v1"}], ensure_ascii=False),
                  metrics_json=json.dumps([{"name": "val/acc", "last": 0.812,
                                            "best": 0.812, "points": 20,
                                            "last_step": 20}]))
    for step, value in ((5, 0.74), (10, 0.78), (15, 0.80), (20, 0.812)):
        db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
              (source, "val/acc", value, step, now - 7200 + step * 180))
    artifacts_mod.register(source, eid, uid=uid, items=[
        {"path": "outputs/checkpoint-%d.pt" % step, "name": "checkpoint-%d.pt" % step,
         "size": 2 * 1024 ** 2, "kind": "model", "sha256": "%064x" % step}
        for step in (5, 10, 15, 20)] + [
        {"path": "outputs/model_main.joblib", "name": "model_main.joblib",
         "size": 4096, "kind": "other", "sha256": "%064x" % 99},
        {"path": "outputs/plot.png", "name": "plot.png", "size": 2048,
         "kind": "figure"}])
    ckpt.sync_run(source, eid, uid=uid)
    for c in db.list_checkpoints(run_id=source):
        if c["step"] == 20:
            db.set_checkpoint_role(c["id"], "best")
        elif c["step"] == 5:
            db.set_checkpoint_role(c["id"], "last")

    # H3 试跑
    smoke_run = db.create_run(eid, host_id, remote_dir="", local_dir="",
                              purpose="smoke", uid=uid)
    log = ["[smoke] 试跑模式：步数截短、跳过外部副作用",
           "@@METRIC name=val/acc value=0.6100 step=1", "@@SMOKE_OK"]
    db.update_run(smoke_run, uid=uid, status="finished", started_at=now - 900,
                  finished_at=now - 840, log_tail="\n".join(log))
    result = smoke_mod.result_from_log(log, exit_code="0", duration=60)
    result["checked_at"] = now
    db.update_run(smoke_run, uid=uid, smoke_json=json.dumps(result, ensure_ascii=False))

    # H6 多种子重复
    bid = db.create_run_batch(eid, host_id, {"seeds": [11, 22, 33]}, 3, uid=uid,
                              kind="replication", note="多种子重复 x3",
                              source_run_id=source, n=3, seed_policy="fixed_list")
    for i, seed in enumerate((11, 22, 33)):
        value = (0.806, 0.815, 0.809)[i]
        rid = db.create_run(eid, host_id, remote_dir="", local_dir="",
                            batch_id=bid, params={"lr": "1e-3"}, tag="重复验证",
                            uid=uid)
        db.update_run(rid, uid=uid, status="finished", started_at=now - 3600 + i * 120,
                      finished_at=now - 3500 + i * 120, git_sha="deadbeef1234",
                      replicate_of_run_id=source, env_json=json.dumps({"seed": seed}),
                      dataset_json=json.dumps([{"id": dsid, "name": "SLAKE 1.0",
                                                "version": "v1"}], ensure_ascii=False),
                      metrics_json=json.dumps([{"name": "val/acc", "last": value,
                                                "best": value, "points": 20}]))
    db.update_run_batch(bid, uid=uid, started=2,
                        summary_json=json.dumps(repl.summary(bid), ensure_ascii=False))
    # H4 ETA：正在跑的一条（最后创建，页面默认选中的就是它）
    running = db.create_run(eid, host_id, remote_dir="", local_dir="", uid=uid)
    db.update_run(running, uid=uid, status="running", started_at=now - 1800,
                  heartbeat_at=now, git_sha="deadbeef1234",
                  env_json=json.dumps({"seed": 777}),
                  dataset_json=json.dumps([{"id": dsid, "name": "SLAKE 1.0",
                                            "version": "v1"}], ensure_ascii=False),
                  log_tail="step 30/100\n", deadline_at=now + 3600)
    for step, ago in ((10, 1500), (20, 1200), (30, 900)):
        db.ex("INSERT INTO metrics(run_id,name,value,step,ts) VALUES(?,?,?,?,?)",
              (running, "val/acc", 0.7 + step / 200, step, now - ago))
    # 演示 run 没有真实进程：占一个长效租约，执行器轮询就不会把它当失联接管
    db.acquire_lease(running, "demo-v20", ttl=7 * 86400)
    eta_mod.save(running, eta_mod.estimate(db.get_run(running),
                                           log_lines=["step 30/100"]))

    # 最新 run 还在跑：实验状态与页面一致
    db.ex("UPDATE experiments SET status='running' WHERE id=?", (eid,))
    print("演示项目 #%s：实验 #%s、想法 #%s、源 run #%s、试跑 #%s、ETA run #%s、重复批次 #%s"
          % (pid, eid, idea_main, source, smoke_run, running, bid))


if __name__ == "__main__":
    main()
