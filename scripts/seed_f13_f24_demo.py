#!/usr/bin/env python3
"""F13–F24 演示数据：一条命令把新增功能的可点样例灌进库。

用法：
    python3 scripts/seed_f13_f24_demo.py                # 默认给 yang2026
    python3 scripts/seed_f13_f24_demo.py --user admin   # 给指定账号
    python3 scripts/seed_f13_f24_demo.py --clean-only   # 只删演示项目

幂等：只清理名字以「F13–F24 演示」/「F16 跨项目演示」开头的项目。
时间按「现在」相对偏移，任何时候跑都落在近 14 天 / 本月内。

覆盖 F13 / F14 / F16 / F17 / F18 / F19 / F20 / F21 / F23 / F24；
F15（复现包校验）与 F22（排队）在页面上点两下就能触发，不预置数据。
"""
import argparse
import json
import os
import random
import sys
import time
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from core import db, workspace  # noqa: E402

NOW = time.time()
H = 3600.0
PRICE = 6.0
BUDGET = 50.0
P_NAME = "F13–F24 演示项目（可删）"
P2_NAME = "F16 跨项目演示（可删）"

PLAN = {
    "title": "KL 约束下的指令微调稳定性",
    "core_claim": "指令微调里加 KL 约束，用极小的精度代价换更稳的重复性。",
    "novelty": "KL 系数与数据筛选规则绑定，而不是固定 β。",
    "hypothesis": ["加 KL 后重复运行的 acc 方差变小", "acc 均值损失不超过 1pp"],
    "datasets": [{"name": "InstrSet-v3", "note": "18k 条指令，7:3 划分"}],
    "metrics": [{"name": "val/acc", "desc": "验证集准确率", "higher_better": True},
                {"name": "val/loss", "desc": "验证损失", "higher_better": False}],
    "baselines": ["无 KL 约束的标准微调"],
    "ablations": ["去掉 KL 约束", "β 0.1 → 0.5"],
    "variables": {"independent": "KL 系数 β", "dependent": "val/acc 均值与方差",
                  "controlled": "骨干、数据版本、学习率"},
    "implementation": {"framework": "PyTorch",
                       "steps": ["按 v3 规则筛数据", "LoRA 微调 3 epoch",
                                 "每 500 步上报 val/acc、val/loss"],
                       "estimated_runtime": "单卡 4090 约 1.5 小时"},
    "success_criteria": "val/acc ≥ 0.70 且 6 次重复标准差 < 0.01",
    "failure_criteria": "val/acc < 0.68 或方差没变小",
    "risks": ["KL 太强会让输出变保守"],
    "parameter_grid": {"seed": ["{{seed}}"], "lr": ["{{lr}}"]},
}
CODE = {
    "entry": "train.py",
    "notes": "演示代码：读 SEED / LR 环境变量，按 REKIT 协议上报指标。",
    "files": [
        {"path": "train.py",
         "content": "import os\n\nSEED = int(os.environ.get('SEED', 42))\n"
                    "LR = float(os.environ.get('LR', 1e-4))\n\n"
                    "def main():\n    print({'val/acc': 0.71, 'val/loss': 0.42,\n"
                    "           'seed': SEED, 'lr': LR})\n\n"
                    "if __name__ == '__main__':\n    main()\n"},
        {"path": "requirements.txt", "content": "torch==2.1.2\ntransformers==4.38.0\n"},
        {"path": "README.md", "content": "# KL 约束指令微调\n\nF13–F24 演示实验。\n"},
    ],
}
CRITERIA = {
    "success": [{"metric": "val/acc", "op": ">=", "threshold": 0.70, "use": "last"}],
    "failure": [{"metric": "val/acc", "op": "<", "threshold": 0.68, "use": "last"}],
}
SUMMARY = {
    "verdict": "提升显著",
    "one_liner": "加 KL 后 6 次重复 acc 均值 0.712、标准差 0.008，比无约束组稳得多。",
    "hypothesis_results": [
        {"hypothesis": "加 KL 后方差变小", "verdict": "supported",
         "evidence": "标准差 0.008 vs 0.019"},
        {"hypothesis": "均值损失不超过 1pp", "verdict": "supported",
         "evidence": "0.712 vs 0.715"}],
    "key_findings": ["6 次重复 acc 0.700–0.722，标准差 0.008",
                     "无 KL 组同条件下标准差 0.019",
                     "KL 组训练耗时略增 6%"],
    "comparison": "与消融组（β=0）比：均值差 0.003，方差差一个量级。",
    "anomalies": [],
    "limitations": ["只在 InstrSet-v3 上验证"],
    "next_steps": ["换 InstrSet-v4 复跑", "把 β 加入参数扫描"],
    "paper_paragraph": "我们在 InstrSet-v3 上验证了 KL 约束对重复性的作用……",
}
FAILURES = [
    ("CUDA out of memory", "batch=32 超出 24G 显存",
     ["把 batch 降到 16", "开启梯度累积 4 步"], "high", True),
    ("ModuleNotFoundError: No module named 'flash_attn'", "依赖没写进 requirements.txt",
     ["补 flash-attn==2.5.8 并重装 venv"], "medium", True),
    ("Loss became NaN at step 1200", "lr=5e-4 太大，梯度爆炸",
     ["lr 降到 1e-4", "加 1.0 的梯度裁剪"], "high", False),
]


def _q1(sql, args=()):
    return db.q1(sql, args)


def _wipe_project(pid):
    for e in db.q("SELECT id FROM experiments WHERE project_id=?", (pid,)):
        eid = int(e["id"])
        try:
            workspace.cleanup(eid)
        except Exception:
            pass
        try:
            db.delete_experiment(eid, uid=None)
        except Exception:
            db.ex("DELETE FROM experiments WHERE id=?", (eid,))
    try:
        db.ex("DELETE FROM conclusion_refs WHERE conclusion_id IN "
              "(SELECT id FROM conclusions WHERE project_id=?)", (pid,))
    except Exception:
        pass
    for t in ("project_datasets", "conclusions", "project_templates",
              "project_gpu_reservations", "project_gpu_resources",
              "project_join_requests", "project_messages", "dataset_stats",
              "project_events", "project_audits", "project_members",
              "exp_plans"):
        try:
            db.ex("DELETE FROM %s WHERE project_id=?" % t, (pid,))
        except Exception:
            pass
    db.ex("DELETE FROM projects WHERE id=?", (pid,))


def clean_agent_tasks(uid):
    """清掉本脚本造过的智能体历史（按 goal 前缀识别，不碰真实记录）。"""
    like = "看看 /root/rekit-demo%"
    try:
        db.ex("DELETE FROM agent_steps WHERE task_id IN "
              "(SELECT id FROM agent_tasks WHERE user_id=? AND goal LIKE ?)",
              (uid, like))
        db.ex("DELETE FROM agent_tasks WHERE user_id=? AND goal LIKE ?", (uid, like))
    except Exception:
        pass


def clean_old():
    for name in (P_NAME, P2_NAME):
        row = _q1("SELECT id FROM projects WHERE name=?", (name,))
        if row:
            _wipe_project(int(row["id"]))
            print("[清理] %s（id=%s）" % (name, row["id"]))


def ensure_run_host(uid):
    """跑 run 用：优先用已有主机，没有就建一台（不要求真能连）。"""
    row = _q1("SELECT id,name,gpu_price_per_hour FROM hosts WHERE user_id=? "
              "ORDER BY id LIMIT 1", (uid,))
    if row:
        hid = int(row["id"])
        if float(row["gpu_price_per_hour"] or 0) <= 0:
            db.set_host_price(hid, PRICE, uid=uid)
        return hid, row["name"]
    hid = db.add_host({"name": "演示主机（不可连）", "host": "127.0.0.1",
                       "username": "demo", "workdir": "~/rekit-demo",
                       "gpu": 2, "gpu_price_per_hour": PRICE}, uid=uid)
    return int(hid), "演示主机（不可连）"


def ensure_slot_host(uid):
    """卡位用：固定一台两卡的演示机，避免和已有项目的卡位抢同一个「主机+卡号」。"""
    name = "演示卡位机（不可连）"
    row = _q1("SELECT id FROM hosts WHERE user_id=? AND name=?", (uid, name))
    if row:
        return int(row["id"])
    return int(db.add_host({"name": name, "host": "127.0.0.2", "username": "demo",
                            "workdir": "~/rekit-demo", "gpu": 2,
                            "gpu_price_per_hour": PRICE}, uid=uid))


def mk_run(eid, hid, uid, start_h, dur_h, status="finished", acc=0.71, loss=0.42,
           seed=42, dataset=None, summary=None, diag=None, log_tail="",
           git_sha="a1b2c3d4"):
    rid = db.create_run(eid, hid, "/root/rekit/exp_%d" % eid,
                        "/root/rekit/exp_%d" % eid, uid=uid, git_sha=git_sha)
    db.add_metric(rid, "val/acc", round(acc, 4), step=1500)
    db.add_metric(rid, "val/loss", round(loss, 4), step=1500)
    rng = random.Random(seed)
    for i in range(10):
        k = (i + 1) / 10.0
        db.add_metric(rid, "val/acc",
                      round(acc - 0.05 * (1 - k) ** 2 + rng.uniform(-0.002, 0.002), 4),
                      step=(i + 1) * 150)
    st = NOW - float(start_h) * H
    fin = st + float(dur_h) * H
    fields = dict(
        status=status, started_at=st, heartbeat_at=fin,
        finished_at=fin if status in ("finished", "failed", "stopped", "canceled") else None,
        host_id=hid,
        env_json=json.dumps({"python": "3.10.12", "torch": "2.1.2",
                             "cuda": "12.1", "seed": seed}, ensure_ascii=False),
        dataset_json=json.dumps(dataset or [], ensure_ascii=False),
        metrics_json=json.dumps([
            {"name": "val/acc", "value": round(acc, 4), "step": 1500},
            {"name": "val/loss", "value": round(loss, 4), "step": 1500},
        ], ensure_ascii=False))
    if status == "finished":
        fields["exit_code"] = "0"
        fields["summary_json"] = json.dumps(summary or SUMMARY, ensure_ascii=False)
    elif status == "failed":
        fields["exit_code"] = "1"
    if diag:
        fields["diagnosis_json"] = json.dumps(diag, ensure_ascii=False)
    if log_tail:
        fields["log_tail"] = log_tail
    db.update_run(rid, uid=uid, **fields)
    return rid


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="yang2026", help="账号名，默认 yang2026")
    ap.add_argument("--clean-only", action="store_true", help="只删演示项目")
    args = ap.parse_args()

    db.init_db()
    u = _q1("SELECT id,username FROM users WHERE username=?", (args.user,))
    if not u:
        print("用户不存在：%s（用 --user 指定）" % args.user)
        return 1
    uid = int(u["id"])
    print("目标用户：%s（uid=%s）" % (u["username"], uid))

    clean_old()
    clean_agent_tasks(uid)
    if args.clean_only:
        return 0

    hid, host_name = ensure_run_host(uid)
    hid_slot = ensure_slot_host(uid)
    print("跑 run 的主机：%s（id=%s，单价 %.0f 元/卡时）；卡位机 id=%s"
          % (host_name, hid, PRICE, hid_slot))

    # ---------- 项目 ----------
    pid = db.create_project(
        P_NAME, "F13–F24 的可点样例：预约 / 成本 / 功效 / 数据集 diff / 失败知识库 / "
                "报告 / 模板 / 日历。重跑 scripts/seed_f13_f24_demo.py 可重建。", uid=uid)
    db.ex("UPDATE projects SET monthly_budget=?, reservation_auto_start=0 WHERE id=?",
          (BUDGET, pid))
    db.ex("INSERT OR IGNORE INTO project_members(project_id,user_id,role,created_at) VALUES(?,?,?,?)",
          (pid, uid, "owner", NOW))
    pid2 = db.create_project(P2_NAME, "另一个项目，用来演示「跨项目结论检索」。", uid=uid)
    db.ex("INSERT OR IGNORE INTO project_members(project_id,user_id,role,created_at) VALUES(?,?,?,?)",
          (pid2, uid, "owner", NOW))
    print("项目：%s（id=%s）、%s（id=%s）" % (P_NAME, pid, P2_NAME, pid2))

    # ---------- F21 模板 ----------
    tpl_id = db.add_project_template(
        pid, "KL 约束基线（{{seed}} / {{lr}}）", innovation=PLAN["core_claim"],
        plan=PLAN, code=CODE, criteria=CRITERIA, host_id=hid,
        command="SEED={{seed}} LR={{lr}} python train.py", uid=uid)
    print("[F21] 模板 id=%s（首页新建实验选它 → 出现「模板参数」表单）" % tpl_id)

    # ---------- F18 数据集两版本 ----------
    ds1 = db.add_project_dataset(pid, "InstrSet-v3", uid=uid, paper="InstrSet 2025",
                                 evidence="18k 条指令，7:3 划分",
                                 url="https://huggingface.co/datasets/instrset-v3",
                                 url_type="hf", license_name="Apache-2.0", status="in_use")
    ds2 = db.add_project_dataset(pid, "InstrSet-v3", uid=uid, paper="InstrSet 2025",
                                 evidence="v2：补 620 条儿科问答，新增 pediatric 字段，去掉 image_path",
                                 url="https://huggingface.co/datasets/instrset-v3",
                                 url_type="hf", license_name="Apache-2.0", status="in_use")
    db.set_dataset_stats(ds1, pid, rows=18000, source="manual",
                         fields=[{"name": "instruction", "missing_rate": 0.0},
                                 {"name": "answer", "missing_rate": 0.01},
                                 {"name": "image_path", "missing_rate": 0.02}],
                         classes={"closed": 11000, "open": 7000})
    db.set_dataset_stats(ds2, pid, rows=18620, source="manual",
                         fields=[{"name": "instruction", "missing_rate": 0.0},
                                 {"name": "answer", "missing_rate": 0.04},
                                 {"name": "pediatric", "missing_rate": 0.33}],
                         classes={"closed": 9000, "open": 7620, "pediatric": 2000})
    snap_old = db.dataset_snapshot(pid, [ds1])
    diff = db.dataset_version_diff(ds1, ds2, project_id=pid)
    print("[F18] 版本 diff：行数 %s→%s，新增字段 %s，删除字段 %s，分布差异 TVD=%.2f"
          % (diff["rows"]["a"], diff["rows"]["b"], diff["fields"]["added"],
             diff["fields"]["removed"], diff["classes"]["tvd"]))

    # ---------- 实验 ----------
    def new_exp(title, innovation):
        eid = db.create_experiment(title, innovation, uid=uid,
                                   template_id=("p%d" % tpl_id if tpl_id else ""),
                                   project_id=pid)
        db.ex("UPDATE experiments SET plan_json=?, code_json=?, criteria_json=?, "
              "criteria_locked=1, updated_at=? WHERE id=?",
              (json.dumps(PLAN, ensure_ascii=False), json.dumps(CODE, ensure_ascii=False),
               json.dumps(CRITERIA, ensure_ascii=False), NOW, eid))
        try:
            workspace.write_files(eid, CODE)
        except Exception:
            pass
        return eid

    e_base = new_exp("基线：KL 约束 + 6 次重复（功效演示）", "固定 β=0.1，重复 6 次看均值与方差")
    e_abl = new_exp("消融：去掉 KL 约束", "β=0，其余条件与基线一致")
    e_fail = new_exp("失败排查：OOM 与依赖缺失", "同一实验里连续踩坑，看失败知识库怎么归因")
    e_cost = new_exp("成本演示：长跑实验", "故意跑 4 小时，用来看成本核算与超支提醒")

    # F17：6 次重复，acc 有真实方差（sd≈0.008）
    accs = [0.700, 0.706, 0.712, 0.722, 0.709, 0.721]
    base_runs = [mk_run(e_base, hid, uid, start_h=48 - i * 6, dur_h=1.0, acc=a,
                        loss=0.42 + (0.72 - a), seed=100 + i,
                        dataset=snap_old if i == 0 else None)
                 for i, a in enumerate(accs)]
    abl_runs = [mk_run(e_abl, hid, uid, start_h=30 - i * 5, dur_h=1.0, acc=a,
                       loss=0.43, seed=200 + i)
                for i, a in enumerate([0.690, 0.674, 0.702])]

    # F19：失败 → 修好；失败 → 修好；失败 → 没修好（复发）
    for idx, (sig, cause, fixes, sev, fixed_after) in enumerate(FAILURES):
        mk_run(e_fail, hid, uid, start_h=40 - idx * 8, dur_h=0.2, status="failed",
               acc=0.50, seed=300 + idx,
               diag={"signature": sig, "cause": cause, "fixes": fixes,
                     "severity": sev, "category": "runtime"},
               log_tail="[error] %s\n[exit] code=1" % sig)
        if fixed_after:
            mk_run(e_fail, hid, uid, start_h=38 - idx * 8, dur_h=0.5, acc=0.705,
                   seed=301 + idx)
    db.ex("UPDATE experiments SET status='failed' WHERE id=?", (e_fail,))

    # F14：长跑 4 小时 × 1 卡 × 6 元 = 24 元
    long_run = mk_run(e_cost, hid, uid, start_h=6, dur_h=4.0, acc=0.713, seed=400)

    # ---------- F14 成本 ----------
    cost = db.project_gpu_cost(pid, days=None)
    print("[F14] 成本合计 %.2f 元 / 预算 %.0f 元 → %s；本月 %.2f 元"
          % (cost["total"], BUDGET, "超支" if cost["total"] > BUDGET else "未超支",
             cost["this_month"]))

    # ---------- F13 GPU 卡位与预约 ----------
    res1 = db.add_project_gpu_resource(pid, hid_slot, 0, name="4090 #0", memory_mb=24576,
                                       note="演示卡位", uid=uid)
    res2 = db.add_project_gpu_resource(pid, hid_slot, 1, name="4090 #1", memory_mb=24576,
                                       note="演示卡位", uid=uid)
    if res1 <= 0 or res2 <= 0:
        print("卡位登记失败（res1=%s res2=%s）：这台主机上的卡可能已被别的项目占用"
              % (res1, res2))
    w1 = db.add_project_gpu_reservation(pid, res1, NOW - 7 * H, NOW - 4 * H,
                                        experiment_id=e_cost, uid=uid,
                                        note="窗口内有长跑 → 已使用")
    db.ex("UPDATE project_gpu_reservations SET run_id=? WHERE id=?", (long_run, w1))
    w2 = db.add_project_gpu_reservation(pid, res2, NOW - 30 * H, NOW - 28 * H,
                                        experiment_id=e_base, uid=uid,
                                        note="爽约示例：窗口内没有 run")
    w3 = db.add_project_gpu_reservation(pid, res1, NOW - 50 * H, NOW - 48 * H,
                                        experiment_id=e_abl, uid=uid,
                                        note="超时占用示例：run 跑出了窗口")
    w4 = db.add_project_gpu_reservation(pid, res2, NOW + 10 * 60, NOW + 2 * H,
                                        experiment_id=e_base, uid=uid,
                                        note="10 分钟后开始：等巡检标『已提醒』（未填命令，不会自动起跑）")
    print("[F13] 卡位 %s/%s，预约 %s/%s/%s/%s（近 14 天对账窗口 2 个爽约）"
          % (res1, res2, w1, w2, w3, w4))

    # ---------- F16 结论 ----------
    db.add_conclusion(pid, "KL 约束把 6 次重复的 acc 标准差从 0.019 压到 0.008",
                      body="同条件重复 6 次：KL 组 0.700–0.722、均值 0.712；无 KL 组标准差 0.019。",
                      conditions="InstrSet-v3 / LoRA / β=0.1 / batch≥8",
                      counterexamples="lr≥3e-4 时方差优势消失",
                      tags="基线,KL,稳定性",
                      evidence=[{"run_id": base_runs[-1], "metric": "val/acc", "value": 0.721},
                                {"run_id": base_runs[0], "metric": "val/acc", "value": 0.700}],
                      source_experiment_id=e_base, source_run_id=base_runs[-1], uid=uid)
    db.add_conclusion(pid, "去掉 KL 后均值只掉 0.003，但方差翻倍",
                      body="消融组 3 次 0.674–0.702，均值与基线接近，稳定性差得多。",
                      conditions="同数据版本、同学习率", tags="消融,KL",
                      evidence=[{"run_id": abl_runs[-1], "metric": "val/acc", "value": 0.702}],
                      source_experiment_id=e_abl, source_run_id=abl_runs[-1], uid=uid)
    db.add_conclusion(pid, "batch=32 在 24G 卡上必 OOM",
                      body="两次都挂在 batch=32，降到 16 或梯度累积 4 步都能过。",
                      conditions="24G 显存 / seq_len=1024", tags="OOM,显存",
                      evidence=[{"run_id": base_runs[1], "metric": "val/acc", "value": 0.706}],
                      source_experiment_id=e_fail, source_run_id=base_runs[1], uid=uid)
    e2 = db.create_experiment("低资源语言：KL 同样有效吗",
                              "把 KL 约束搬到低资源语言指令数据上验证",
                              uid=uid, project_id=pid2)
    db.ex("UPDATE experiments SET status='planned', updated_at=? WHERE id=?", (NOW, e2))
    db.add_conclusion(pid2, "KL 约束在低资源语言上同样压住方差（初步）",
                      body="3 次重复标准差 0.011，样本还少，先记一条。",
                      conditions="LowRes-Instr / β=0.1", tags="基线,低资源,KL",
                      evidence=[], source_experiment_id=e2, source_run_id=0, uid=uid)
    print("[F16] 结论 3 条（本项目）+ 1 条（跨项目）；关键词「KL」命中 %d 条，"
          "「低资源」命中 %d 条（后者只在另一个项目里）"
          % (len(db.search_conclusions(uid, query="KL")),
             len(db.search_conclusions(uid, query="低资源"))))

    # ---------- F19 自检 ----------
    for g in db.failure_knowledge(project_id=pid, uid=uid):
        total = int(g.get("count") or 0)
        fixed = int(g.get("fixed") or 0)
        print("[F19] %-26s 出现 %d 次，修好 %d，复发 %d，修复率 %.0f%%"
              % (str(g.get("signature"))[:26], total, fixed, total - fixed,
                 (fixed / total * 100) if total else 0))

    # ---------- F23 日历 ----------
    today = date.today()
    plans = [
        (-9, "校准 InstrSet-v3 划分", "done", 4, "7:3 固定"),
        (-6, "基线 6 次重复跑完", "done", 6, "acc 0.700–0.722"),
        (-4, "整理 6 次曲线截图", "done", 1.5, ""),
        (-2, "消融 β=0 复跑", "doing", 3, "还差第 3 次"),
        (0, "写结论卡 + 统计功效", "doing", 2, ""),
        (1, "换 InstrSet-v4 复跑", "planned", 4, ""),
        (3, "组会：方差对比图", "planned", 2, ""),
        (5, "本月成本复盘（已超预算）", "planned", 1, ""),
    ]
    made = 0
    for off, title, status, hours, note in plans:
        if db.create_exp_plan((today + timedelta(days=off)).isoformat(),
                              "演示 · " + title, project_id=pid, experiment_id=e_base,
                              est_hours=hours, note=note, status=status, uid=uid):
            made += 1
    print("[F23] 日历写入 %d 条本月计划" % made)

    # ---------- F24 智能体历史 ----------
    t1 = db.ex("INSERT INTO agent_tasks(user_id,host_id,goal,status,cwd,summary,"
               "steps_total,created_at,updated_at,finished_at) "
               "VALUES(?,?,?,?,?,?,?,?,?,?)",
               (uid, hid, "看看 /root/rekit-demo 下哪些文件占空间最大", "done",
                "/root/rekit-demo", "找到 3 个大于 500MB 的目录", 3,
                NOW - 26 * H, NOW - 26 * H + 300, NOW - 26 * H + 300))
    for idx, (cmd, intent, risk, status, out, dec) in enumerate([
            ("du -sh * | sort -h | tail -5", "找出最大的目录", "low", "done",
             "1.2G exp_31\n900M exp_34\n600M ckpt_backup", "approved"),
            ("ls -la ckpt_backup", "确认是历史 checkpoint", "low", "done",
             "total 3\ndrwxr-xr-x 2 root", "approved"),
            ("rm -rf ckpt_backup", "回收磁盘空间", "medium", "rejected",
             "用户拒绝：担心还要用", "rejected")]):
        db.ex("INSERT INTO agent_steps(task_id,idx,kind,command,intent,risk,status,"
              "output,exit_code,decision,started_at,ended_at) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
              (t1, idx, "shell", cmd, intent, risk, status, out,
               0 if status == "done" else None, dec,
               NOW - 26 * H + idx * 60, NOW - 26 * H + idx * 60 + 30))
    print("[F24] 智能体历史任务 1 条（2 步执行 + 1 步被拒绝）")

    # ---------- 收尾 ----------
    print("\n=== 造好了，登录后按这个顺序看 ===")
    print("1) 首页 → 项目列表 → 「%s」" % P_NAME)
    print("2) 项目页 → 资源：GPU 卡位 2 张 + 4 条预约（含爽约 / 超时占用 / 待开始）")
    print("3) 项目页 → 成本：合计 %.2f 元 > 预算 %.0f 元（超支标红）"
          % (cost["total"], BUDGET))
    print("4) 项目页 → 数据集 → 版本对比：InstrSet-v3 v1 vs v2（行数/字段/分布变化）")
    print("5) 项目页 → 模板：「KL 约束基线（{{seed}} / {{lr}}）」，首页用它新建会弹参数表单")
    print("6) 实验「基线：KL 约束 + 6 次重复」→ 统计对比（看功效提示）→ 报告（打印/PDF → LaTeX）")
    print("7) 实验「失败排查：OOM 与依赖缺失」→ 处置后可到 知识库 → 失败知识库 看归因")
    print("8) 知识库 → 结论检索搜「KL」：本项目 3 条 + 跨项目 1 条")
    print("9) 日历：本月 8 条计划；主机终端 →「任务」：1 条历史智能体会话")
    print("10) F15 / F22 不预置：在任一完成 run 上「下载复现包」再「校验复现包」；")
    print("    勾「排队运行」连点两次「运行实验」即可看到队列面板。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
