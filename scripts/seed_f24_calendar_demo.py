#!/usr/bin/env python3
"""F24 实验日历：生成演示数据。

用法：
    python3 scripts/seed_f24_calendar_demo.py                  # 默认给 admin
    python3 scripts/seed_f24_calendar_demo.py --user yang2026
    python3 scripts/seed_f24_calendar_demo.py --dry-run

幂等：只清理并重建标题以「演示 · 」开头的本人计划，不动其它计划。
日期按「今天」相对偏移，所以任何时候跑都能落在当前月份。
"""
import argparse
import calendar
import os
import sys
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from core import db  # noqa: E402

PREFIX = "演示 · "

# (相对今天的天数, 标题, 关联实验下标(0/1/2，-1 表示不关联), 状态, 预计工时, 备注)
ROWS = [
    (-21, "校准数据集 v1 打标", -1, "done", 5, "1200 条双人标注，kappa=0.82"),
    (-18, "跑通 baseline 三件套", 0, "done", 4, "acc / loss / 延迟都拿到基线值"),
    (-9, "整理上周微调日志", 0, "done", 1.5, "指标曲线截了 3 张归档"),
    (-8, "复跑 seed=1/2/3 确认稳定性", 0, "done", 3, "0.812 / 0.809 / 0.815，方差可接受"),
    (-7, "消融：去掉 KL 约束", 2, "done", 2, "去掉 KL 两个 batch 就崩，确认 β=0.1 不能动"),
    (-6, "指令数据筛选规则 v2", 1, "done", 2, "7 条压到 4 条，保留率 63%"),
    (-5, "读 paper：医学 VQA 幻觉评估", -1, "done", 1, "评估协议可以借来对答案"),
    (-4, "GPU 预约被占，实验顺延", 0, "skipped", 0.5, "4090 被组里占用，改到下周一"),
    (-3, "补跑 seed=4/5", 0, "planned", 2, ""),
    (-2, "消融：LoRA rank 8 vs 16", 0, "doing", 4, "rank16 跑到 60%，明早看曲线"),
    (-1, "显存溢出排查 OOM", 2, "done", 2, "batch 12 → 梯度累积 4，显存降到 18G"),
    (0, "写实验方案 v2（对齐 reviewer 意见）", -1, "doing", 3, "还差一张机制图"),
    (1, "小样本微调对比实验", 1, "planned", 4, ""),
    (2, "结果统计 + Holm 校正", 0, "planned", 2, ""),
    (3, "组会准备：三张图 + 一页结论", -1, "planned", 2, ""),
    (5, "月底复盘：本月结论归档", -1, "planned", 1.5, ""),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="admin", help="用户名，默认 admin")
    ap.add_argument("--project", type=int, default=0,
                    help="关联项目 id；默认取该用户名下最早的、名称不含「演示」的项目")
    ap.add_argument("--dry-run", action="store_true", help="只打印不写库")
    args = ap.parse_args()

    db.init_db()
    u = db.q1("SELECT id,username FROM users WHERE username=?", (args.user,))
    if not u:
        print("用户不存在：%s" % args.user)
        return 1
    uid = int(u["id"])

    if args.project:
        pid = int(args.project)
        exps = db.q("SELECT id,project_id FROM experiments WHERE user_id=? AND project_id=? ORDER BY id",
                    (uid, pid))
    else:
        pid = 0
        exps = db.q("SELECT id,project_id FROM experiments WHERE user_id=? ORDER BY id", (uid,))
    exp_ids = [int(e["id"]) for e in exps]
    exp_project = {int(e["id"]): int(e["project_id"] or 0) for e in exps}

    today = date.today()
    print("目标用户：%s(uid=%s)  关联项目：%s  实验：%s"
          % (u["username"], uid, pid or "无", exp_ids or "无"))

    if not args.dry_run:
        n = db.ex("DELETE FROM exp_plans WHERE user_id=? AND title LIKE ?", (uid, PREFIX + "%"))
        print("清理旧演示计划：%d 条" % n)

    made = 0
    for off, title, ei, status, hours, note in ROWS:
        day = (today + timedelta(days=off)).isoformat()
        eid = exp_ids[ei % len(exp_ids)] if ei >= 0 and exp_ids else 0
        row_pid = exp_project.get(eid) or pid
        if args.dry_run:
            print("  %s  %-30s %-8s %sh  项目%s/实验%s  %s"
                  % (day, title, status, hours, row_pid, eid, note))
            made += 1
            continue
        r = db.create_exp_plan(day, PREFIX + title, project_id=row_pid, experiment_id=eid,
                               est_hours=hours, note=note, status=status, uid=uid)
        if r:
            made += 1
        else:
            print("  跳过（参数非法）：%s %s" % (day, title))

    if args.dry_run:
        print("待写入 %d 条（dry-run，未落库）" % made)
        return 0

    start = today.replace(day=1).isoformat()
    end = today.replace(day=calendar.monthrange(today.year, today.month)[1]).isoformat()
    st = db.exp_plan_stats(start, end, uid=uid)
    overdue = sum(1 for r in db.list_exp_plans(start, end, uid=uid)
                  if r["status"] in ("planned", "doing") and r["plan_date"] < today.isoformat())
    print("已写入 %d 条；本月（%s ~ %s）计划 %d / 完成 %d / 完成率 %s%% / 预计 %.1fh / 逾期 %d 条"
          % (made, start, end, st["total"], st["done"], st["rate"], st["est_hours"], overdue))
    return 0


if __name__ == "__main__":
    sys.exit(main())
