#!/usr/bin/env python3
"""为 yang2026 生成 F1–F12（功能层）演示数据。

用法：python3 scripts/seed_f1_f12_demo.py
幂等：同名演示项目会被清空重建，不影响其它项目。
"""
import json
import os
import random
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from core import db, workspace            # noqa: E402
from core.analysis import stats           # noqa: E402

UID = 2                                   # yang2026
PNAME = "F1–F12 功能演示（yang2026）"
NOW = time.time()
H = 3600.0
HOST_ID = 2                               # yang2026 名下「实验室4090」
GPU_INDEX = 1                             # 0 已被项目 5 占用


def clean_old():
    row = db.q1("SELECT id FROM projects WHERE owner_id=? AND name=?", (UID, PNAME))
    if not row:
        return None
    pid = int(row["id"])
    for e in db.q("SELECT id FROM experiments WHERE project_id=?", (pid,)):
        eid = int(e["id"])
        workspace.cleanup(eid)
        db.delete_experiment(eid, uid=UID)
    try:
        db.ex("DELETE FROM conclusion_refs WHERE conclusion_id IN "
              "(SELECT id FROM conclusions WHERE project_id=?)", (pid,))
    except Exception:
        pass
    for t in ("project_datasets", "conclusions", "project_templates",
              "project_gpu_reservations", "project_gpu_resources",
              "project_join_requests", "project_messages"):
        try:
            db.ex("DELETE FROM %s WHERE project_id=?" % t, (pid,))
        except Exception:
            pass
    for t in ("project_events", "project_audits"):
        try:
            db.ex("DELETE FROM %s WHERE project_id=?" % t, (pid,))
        except Exception:
            pass
    db.ex("DELETE FROM project_members WHERE project_id=?", (pid,))
    db.ex("DELETE FROM projects WHERE id=?", (pid,))
    return pid


def mk_run(eid, start_h, dur_min, status="finished", target_acc=0.71, target_f1=0.67,
           sha="", dataset=None, seed=42, summary=None, diagnosis=None):
    """造一条 run：20 个采样点 × 3 指标，末值精确等于 target。"""
    rid = db.create_run(eid, HOST_ID, "/root/rekit/exp_%d" % eid,
                        "/root/rekit/exp_%d" % eid, uid=UID, git_sha=sha)
    rng = random.Random(seed)
    acc, f1, loss = target_acc - 0.08, target_f1 - 0.08, 1.35
    for i in range(20):
        k = (i + 1) / 20.0
        acc = target_acc - 0.08 * (1 - k) ** 2
        f1 = target_f1 - 0.08 * (1 - k) ** 2
        loss = 0.42 + 0.9 * (1 - k) ** 2
        jitter = 0.0 if i == 19 else 0.0
        db.add_metric(rid, "val/acc", round(acc + jitter, 4), step=(i + 1) * 50)
        db.add_metric(rid, "val/f1", round(f1 + jitter, 4), step=(i + 1) * 50)
        db.add_metric(rid, "train/loss", round(loss, 4), step=(i + 1) * 50)
    st = NOW - start_h * H
    fin = st + dur_min * 60
    fields = dict(
        status=status, started_at=st, finished_at=fin, host_id=HOST_ID,
        env_json=json.dumps({"python": "3.10.12", "torch": "2.1.2", "cuda": "12.1",
                             "seed": seed}, ensure_ascii=False),
        dataset_json=json.dumps(dataset or [], ensure_ascii=False),
        metrics_json=json.dumps([
            {"name": "val/acc", "value": round(target_acc, 4), "step": 1000},
            {"name": "val/f1", "value": round(target_f1, 4), "step": 1000},
            {"name": "train/loss", "value": 0.42, "step": 1000},
        ], ensure_ascii=False))
    if status == "finished":
        fields["exit_code"] = "0"
        fields["summary_json"] = json.dumps(summary, ensure_ascii=False) if summary else ""
    elif status == "failed":
        fields["exit_code"] = "1"
    if diagnosis:
        fields["diagnosis_json"] = json.dumps(diagnosis, ensure_ascii=False)
    db.update_run(rid, uid=UID, **fields)
    return rid


SUMMARY = {
    "verdict": "提升显著",
    "one_liner": "反事实增强让验证集 acc 稳定提升 6 个百分点，跨 4 次重复运行方差很小。",
    "hypothesis_results": [{"hypothesis": "反事实增强能提升医学 VQA 准确率",
                            "verdict": "supported", "evidence": "acc 0.653 → 0.711"}],
    "key_findings": ["acc 由 0.653 提升到 0.711（+5.8pp）",
                     "4 次重复运行标准差仅 0.002，结果稳定",
                     "推理耗时增加 12%，仍在预算内"],
    "comparison": "与消融组（去掉反事实约束）对比，提升幅度大于随机种子波动。",
    "anomalies": [],
    "limitations": ["只在 VQA-RAD 上验证，尚未在 MedVQA-Bench 上复现。"],
    "next_steps": ["换 MedVQA-Bench 数据版本再跑一轮", "把反事实强度加入参数扫描"],
    "paper_paragraph": "我们在 VQA-RAD 2.0 上验证了反事实增强对医学 VQA 的作用……",
}


def main():
    old = clean_old()
    if old:
        print("[清理] 旧演示项目 id=%s 已删除" % old)

    pid = db.create_project(PNAME, "覆盖 F1–F12 的可点样例数据：可删可重建，"
                                   "运行 python3 scripts/seed_f1_f12_demo.py 刷新。", uid=UID)
    print("[项目] id=%s name=%s" % (pid, PNAME))
    if not db.q1("SELECT id FROM project_members WHERE project_id=? AND user_id=?",
                 (pid, UID)):
        db.ex("INSERT INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (pid, UID, "owner", NOW))

    # ---------- F11：团队模板 ----------
    plan = {
        "title": "反事实增强医学 VQA",
        "core_claim": "在放射影像 VQA 中加入反事实样本，可以提升模型对关键病灶词的鲁棒性。",
        "novelty": "把反事实改写与病灶区域掩码绑定，而不是随机替换问题词。",
        "hypothesis": ["加入反事实样本后 val/acc 提升 ≥3pp",
                       "提升不是来自训练步数增加"],
        "datasets": [{"name": "VQA-RAD 2.0", "note": "3,515 张放射影像问答，70/30 划分"}],
        "metrics": [{"name": "val/acc", "desc": "验证集准确率", "higher_better": True},
                    {"name": "val/f1", "desc": "宏平均 F1", "higher_better": True}],
        "baselines": ["标准微调（无增强）"],
        "ablations": ["去掉反事实约束", "随机词替换替代病灶掩码"],
        "variables": {"independent": "是否加入反事实样本",
                      "dependent": "val/acc",
                      "controlled": "骨干网络、学习率、batch、随机种子"},
        "implementation": {"framework": "PyTorch", "steps": [
            "构建病灶掩码与反事实改写对",
            "在 LoRA 上做 3 epoch 微调",
            "按 val/acc、val/f1 上报指标"],
            "estimated_runtime": "单卡 4090 约 2.5 小时"},
        "success_criteria": "val/acc ≥ 0.70 且相对基线提升 ≥3pp",
        "failure_criteria": "val/acc 低于基线，或提升 <1pp",
        "risks": ["反事实样本引入噪声，需要人工抽检 50 条"],
        "parameter_grid": {"lr": [1e-4, 3e-4], "batch": [8, 16]},
    }
    code = {"entry": "train.py", "notes": "无人值守可运行，按 REKIT 协议上报指标。",
            "files": [{"path": "train.py",
                       "content": "import os\n\n"
                                  "SEED = int(os.environ.get('SEED', 42))\n"
                                  "LR = float(os.environ.get('LR', 1e-4))\n\n"
                                  "def main():\n"
                                  "    # 演示代码：真实训练请替换\n"
                                  "    print({'val/acc': 0.71, 'val/f1': 0.67, 'seed': SEED, 'lr': LR})\n\n"
                                  "if __name__ == '__main__':\n    main()\n"},
                      {"path": "requirements.txt", "content": "torch==2.1.2\ntransformers==4.38.0\n"},
                      {"path": "README.md", "content": "# 反事实增强医学 VQA\n\nREKIT 演示实验。\n"}]}
    criteria = {"success": [{"metric": "val/acc", "op": ">=", "threshold": 0.70, "use": "last"}],
                "failure": [{"metric": "val/acc", "op": "<", "threshold": 0.66, "use": "last"}]}
    tid = db.add_project_template(pid, "反事实增强基线（团队模板）",
                                  innovation=plan["core_claim"], plan=plan, code=code,
                                  criteria=criteria, uid=UID)
    tpl = "p%d" % tid if tid else ""
    print("[F11 模板] id=%s" % tpl)

    # ---------- 项目数据集（F1） ----------
    d1 = db.add_project_dataset(pid, "VQA-RAD 2.0", uid=UID, version="v1",
                                paper="Lau et al., 2018", evidence="3,515 张问答，70/30 划分",
                                url="https://huggingface.co/datasets/VQA-RAD", url_type="hf",
                                license_name="CC BY 4.0", status="in_use")
    d2 = db.add_project_dataset(pid, "MedVQA-Bench", uid=UID, version="v1",
                                paper="Benchmark 2024", evidence="2,000 张跨模态问答",
                                url="https://huggingface.co/datasets/MedVQA-Bench", url_type="hf",
                                license_name="MIT", status="candidate")
    snap = db.dataset_snapshot(pid, [d1, d2])
    # 「数据已更新」提示要求同一条记录被升级：run 先锁 v1 快照，之后 v1 记录更新为 v2
    sha_old, sha_new = "a1b2c3d4", "e5f6a7b8"

    # ---------- 实验骨架 ----------
    def new_exp(title, innovation, status="planned", tpl_id="", locked=0, crit=True):
        eid = db.create_experiment(title, innovation, uid=UID, template_id=tpl_id,
                                   project_id=pid)
        db.ex("UPDATE experiments SET status=?, criteria_json=?, criteria_locked=?, "
              "plan_json=?, code_json=?, updated_at=? WHERE id=?",
              (status, json.dumps(criteria if crit else {}, ensure_ascii=False),
               1 if locked else 0, json.dumps(plan, ensure_ascii=False),
               json.dumps(code, ensure_ascii=False), NOW, eid))
        workspace.write_files(eid, code)
        return eid

    e_base = new_exp("基线：反事实增强 VQA（acc 基准）",
                     "在放射影像 VQA 中加入与病灶掩码绑定的反事实样本，验证准确率提升",
                     status="done", tpl_id=tpl, locked=1)
    e_abl = new_exp("消融：去掉反事实约束",
                    "移除反事实约束，仅保留问题改写，用于对照基线判断提升来源",
                    status="done")
    e_guard = new_exp("护栏演示：acc 达标即停",
                      "验证指标护栏与失败自动处置：阈值触发后自动停止并诊断",
                      status="stopped")
    e_todo = new_exp("待补判据：新数据版本实验",
                     "切换到 MedVQA-Bench 新版本，先补成功判据再启动",
                     status="planned", locked=0, crit=False)
    e_chain = new_exp("下游：换新数据版本复跑",
                      "沿用基线代码换到数据版本 v2，检查结论是否仍然成立",
                      status="done")

    db.ex("UPDATE experiments SET forked_from_experiment_id=?, forked_from_run_id=?, "
          "updated_at=? WHERE id IN (?,?)",
          (e_base, 0, NOW, e_abl, e_chain))

    # ---------- 运行数据 ----------
    base_runs, abl_runs, scan_runs = [], [], []
    for i, (h, acc) in enumerate([(48, 0.710), (36, 0.713), (24, 0.709), (12, 0.714)]):
        base_runs.append(mk_run(e_base, h, 30, target_acc=acc, target_f1=acc - 0.04,
                                sha=sha_new if i == 3 else sha_old, dataset=snap,
                                seed=100 + i, summary=SUMMARY))
    for i, (h, acc) in enumerate([(40, 0.652), (30, 0.655), (26, 0.650), (10.5, 0.654)]):
        abl_runs.append(mk_run(e_abl, h, 30, target_acc=acc, target_f1=acc - 0.04,
                               sha=sha_old, dataset=snap, seed=200 + i, summary=SUMMARY))
    db.ex("UPDATE experiments SET forked_from_run_id=? WHERE id IN (?,?)",
          (base_runs[2], e_abl, e_chain))

    grid = [("lr1e-4-b8", 5.0, 0.720, 1e-4, 8), ("lr1e-4-b16", 4.8, 0.684, 1e-4, 16),
            ("lr3e-4-b8", 4.6, 0.751, 3e-4, 8), ("lr3e-4-b16", 3.2, 0.632, 3e-4, 16),
            ("lr5e-4-b8", 4.4, 0.699, 5e-4, 8), ("lr5e-4-b16", 4.2, 0.772, 5e-4, 16)]
    for i, (name, h, acc, lr, bs) in enumerate(grid):
        eid = new_exp("扫描 %s" % name,
                      "参数扫描：学习率 %s × batch %s，寻找最优组合" % (lr, bs),
                      status="done", tpl_id=tpl, locked=1)
        db.ex("UPDATE experiments SET forked_from_experiment_id=?, forked_from_run_id=? WHERE id=?",
              (e_base, base_runs[3], eid))
        rid = mk_run(eid, h, 20 if i != 3 else 120, target_acc=acc, target_f1=acc - 0.04,
                     sha=sha_new, dataset=snap, seed=300 + i,
                     summary=None if i == 0 else SUMMARY)
        scan_runs.append(rid)
    scan_s4 = scan_runs[3]      # 覆盖 GPU 预约 w1 的那条

    # 护栏实验：一条失败无诊断（看板待办）、一条失败已诊断（F9）、一条停止（超时占用）
    g1 = mk_run(e_guard, 9, 6, status="failed", target_acc=0.61, target_f1=0.57,
                sha=sha_new, dataset=snap, seed=400)
    g3 = mk_run(e_guard, 8.5, 6, status="failed", target_acc=0.62, target_f1=0.58,
                sha=sha_new, dataset=snap, seed=401,
                diagnosis={"signature": "CUDA out of memory",
                           "cause": "batch=32 超出 24G 显存",
                           "suggestion": "batch 降到 16 或开启梯度累积",
                           "category": "oom"})
    g2 = mk_run(e_guard, 6.5, 60, status="stopped", target_acc=0.90, target_f1=0.86,
                sha=sha_new, dataset=snap, seed=402,
                summary=dict(SUMMARY, verdict="按护栏停止"))
    db.ex("UPDATE experiments SET status='stopped' WHERE id=?", (e_guard,))
    db.set_guard_config(e_guard, [
        {"type": "threshold", "metric": "val/acc", "op": ">=", "value": 0.9, "window": 1},
        {"type": "no_improve", "metric": "val/f1", "steps": 10, "direction": "max"},
    ], auto_heal=True)

    # ---------- F9：独立失败实验（最新 run 失败才显示诊断框，护栏实验最新是 stopped，盖住了诊断） ----------
    e_f9 = db.create_experiment("F9 演示：CUDA 显存溢出失败诊断",
                                "验证失败自动诊断：从日志识别 OOM，定位日志行并给出修复动作",
                                uid=UID, project_id=pid)
    f9_rid = mk_run(e_f9, 0.2, 3, status="failed", sha=sha_new, dataset=snap, seed=403)
    db.update_run(f9_rid, uid=UID, exit_code="1", log_tail="\n".join([
        "[stage] train epoch=1 batch=32",
        "[metric] val/acc=0.512 val/f1=0.478",
        "[metric] train/loss=0.913",
        "[error] RuntimeError: CUDA out of memory. Tried to allocate 2.00 GiB "
        "(GPU 0; 23.65 GiB total capacity; 21.90 GiB already allocated)",
        "[exit] code=1",
    ]))
    from core.ai import diagnose as _diag
    _dg = _diag.diagnose_run(f9_rid) or {}
    db.ex("UPDATE runs SET diagnosis_json=? WHERE id=?",
          (json.dumps(_dg, ensure_ascii=False), f9_rid))
    db.update_experiment(e_f9, uid=UID, status="failed")

    chain_runs = [mk_run(e_chain, 2, 30, target_acc=0.700, target_f1=0.660,
                         sha=sha_new, dataset=snap, seed=500, summary=SUMMARY)]

    # ---------- F1：同一条数据集记录升级到 v2，run 仍锁 v1 快照 → 页面提示「数据已更新」 ----------
    db.update_project_dataset(d1, pid, {
        "version": "v2",
        "evidence": "v2：补充 620 张 pediatric 问答，划分比例不变"}, uid=UID)

    # ---------- F5：统计对比写入最新 run ----------
    res = stats.compare_many("val/acc", {"基线（反事实增强）": [
        db.get_run(r, uid=UID) for r in base_runs],
        "消融（去约束）": [db.get_run(r, uid=UID) for r in abl_runs]}, method="holm")
    db.update_run(base_runs[-1], uid=UID, stats_json=json.dumps(res, ensure_ascii=False))
    print("[F5 统计] ok=%s n=%s" % (res.get("ok"), res.get("n_comparisons")))

    # ---------- F7：结论卡 ----------
    c1 = db.add_conclusion(pid, "反事实增强让 VQA-RAD 准确率稳定 +5.8pp",
                           body="4 次重复运行 acc 由 0.653 提升到 0.711，标准差 0.002。",
                           conditions="VQA-RAD 2.0 / LoRA 微调 / batch≥8",
                           counterexamples="batch=16 且 lr=3e-4 时提升消失",
                           tags="反事实,医学VQA,消融",
                           evidence=[{"run_id": base_runs[3], "metric": "val/acc", "value": 0.714},
                                     {"run_id": base_runs[2], "metric": "val/acc", "value": 0.709}],
                           source_experiment_id=e_base, source_run_id=base_runs[3], uid=UID)
    c2 = db.add_conclusion(pid, "去掉反事实约束后准确率回落到 0.65",
                           body="消融组 4 条 run 平均 0.653，提升确实来自反事实约束。",
                           conditions="同骨干、同数据版本", tags="消融",
                           evidence=[{"run_id": abl_runs[-1], "metric": "val/acc", "value": 0.654}],
                           source_experiment_id=e_abl, source_run_id=abl_runs[-1], uid=UID)
    print("[F7 结论卡] %s, %s" % (c1, c2))

    # ---------- F12：GPU 预约对账 ----------
    res_id = db.add_project_gpu_resource(pid, HOST_ID, GPU_INDEX, name="RTX 4090 #1",
                                         memory_mb=24576, note="演示用卡位", uid=UID)
    w1 = db.add_project_gpu_reservation(pid, res_id, NOW - 3 * H, NOW - 1 * H,
                                        experiment_id=e_base, note="基线复跑（应 100% 使用）",
                                        uid=UID)
    w2 = db.add_project_gpu_reservation(pid, res_id, NOW - 20 * H, NOW - 18 * H,
                                        experiment_id=e_todo, note="爽约示例（窗口内无 run）",
                                        uid=UID)
    w3 = db.add_project_gpu_reservation(pid, res_id, NOW - 7 * H, NOW - 6 * H,
                                        experiment_id=e_guard, note="超时占用示例", uid=UID)
    rec = db.gpu_reconcile(pid, days=14)
    print("[F12 对账] 资源=%s 预约=%s 爽约=%s 平均使用率=%s" % (
        res_id, len(rec["windows"]), rec["noshow"], rec["avg_utilization"]))

    # ---------- F6：待办里的加入申请 ----------
    db.ex("INSERT INTO project_join_requests(project_id,user_id,invite_id,role,message,"
          "status,created_at) VALUES(?,?,?,?,?,?,?)",
          (pid, 10002, 0, "editor", "想复现 VQA 那组实验，申请加入", "pending", NOW))

    # ---------- F10：订阅 ----------
    db.save_notify_subscription({"on_finish": True, "on_fail": True, "on_guard": True,
                                 "email": False, "webhook": "https://example.com/rekit-demo-hook"},
                                uid=UID)

    # ---------- 汇总 ----------
    board = db.project_board(pid)
    summary = {
        "project_id": pid,
        "base_experiment": e_base, "ablation_experiment": e_abl,
        "guard_experiment": e_guard, "todo_experiment": e_todo,
        "chain_experiment": e_chain,
        "template_id": tpl,
        "scan_experiments": "6 个（首页批量对比卡片）",
        "runs": {"base": base_runs, "ablation": abl_runs, "scan": scan_runs,
                 "guard": [g1, g3, g2], "chain": chain_runs},
        "dataset_ids": [d1, d2],
        "conclusions": [c1, c2],
        "gpu_resource": res_id, "gpu_reservations": [w1, w2, w3],
        "board_todo": {k: len(v) for k, v in board.items()},
    }
    print("\n=== 完成 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
