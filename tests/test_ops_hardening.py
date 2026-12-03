"""本轮加固：工作区路径校验 / 物理删除清盘 / 指标解析健壮性。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import config  # noqa: E402
from core import db  # noqa: E402
from core.execution import ssh_runner  # noqa: E402
from core.infra import workspace  # noqa: E402
from core.integration import data_drift  # noqa: E402
from web.runs import _expand_matrix  # noqa: E402  P3 拆分后网格展开函数搬到 web/runs.py

UID = 9711
EID = 9721


def _reset_exp():
    db.ex("DELETE FROM experiments WHERE id=?", (EID,))
    db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
          (EID, UID, "加固测试", "路径与解析加固"))


class TestWorkspacePathGuard(unittest.TestCase):
    """LLM 给出的文件路径属于外部输入，必须拦在 working dir 内。"""

    def setUp(self):
        bootstrap_test_env()
        _reset_exp()
        self.base = workspace.exp_dir(EID)
        self.sibling = os.path.join(config.WORKSPACE_DIR, "exp_%d_evil" % EID)
        self.abs_target = os.path.join(config.DATA_DIR, "abs_pwn.py")

    def test_write_files_skips_escape(self):
        workspace.write_files(EID, {"files": [
            {"path": "main.py", "content": "print(1)"},
            {"path": "../exp_%d_evil/pwn.py" % EID, "content": "bad"},
            {"path": self.abs_target, "content": "bad"},
        ]})
        self.assertTrue(os.path.exists(os.path.join(self.base, "main.py")))
        self.assertFalse(os.path.exists(os.path.join(self.sibling, "pwn.py")))
        self.assertFalse(os.path.exists(self.abs_target))

    def test_all_illegal_raises(self):
        with self.assertRaises(ValueError):
            workspace.write_files(EID, {"files": [{"path": "../../x.py", "content": "x"}]})

    def test_prefix_sibling_rejected(self):
        # 老的 startswith 判断挡不住 exp_1 -> exp_1_backup
        with self.assertRaises(ValueError):
            workspace.read_file(EID, "../exp_%d_backup/a.py" % EID)

    def test_read_and_save_reject_absolute(self):
        with self.assertRaises(ValueError):
            workspace.read_file(EID, "../../etc/passwd")
        with self.assertRaises(ValueError):
            workspace.save_file(EID, "/etc/pwn.py", "x")

    def test_bad_eid_rejected(self):
        with self.assertRaises(ValueError):
            workspace.exp_dir("../evil")

    def test_normal_roundtrip(self):
        workspace.save_file(EID, "sub/a.py", "x=1")
        self.assertEqual(workspace.read_file(EID, "sub/a.py"), "x=1")


class TestPurgeCleansDisk(unittest.TestCase):
    """彻底删除实验时，磁盘工作区不能残留。"""

    def test_purge_removes_workspace(self):
        bootstrap_test_env()
        _reset_exp()
        d = workspace.exp_dir(EID)
        with open(os.path.join(d, "main.py"), "w", encoding="utf-8") as fh:
            fh.write("x")
        self.assertTrue(os.path.isdir(d))
        db.purge_experiment(EID)
        self.assertFalse(os.path.isdir(d))

    def test_soft_delete_keeps_workspace(self):
        bootstrap_test_env()
        _reset_exp()
        d = workspace.exp_dir(EID)
        db.delete_experiment(EID, uid=UID)
        self.assertTrue(os.path.isdir(d), "回收站期间要能恢复，不能提前删文件")


class TestMigrationRollback(unittest.TestCase):
    """迁移中途失败必须回到迁移前状态，不能留半迁移库。"""

    def test_failed_migration_rolls_back(self):
        bootstrap_test_env()
        from core.storage import migrations

        _reset_exp()
        before = db.q1("SELECT COUNT(*) AS n FROM experiments")["n"]
        old_ver = migrations.CURRENT_VERSION

        def boom(conn):
            conn.execute("CREATE TABLE IF NOT EXISTS _half_migrated (id INTEGER)")
            conn.commit()            # 模拟迁移函数内部已提交
            raise RuntimeError("boom")

        migrations.CURRENT_VERSION = old_ver + 1
        db._MIGRATIONS[old_ver + 1] = boom
        try:
            with self.assertRaises(RuntimeError):
                db.init_db()
        finally:
            migrations.CURRENT_VERSION = old_ver
            db._MIGRATIONS.pop(old_ver + 1, None)

        conn = db.get_conn()
        self.assertEqual(migrations.version_of(conn), old_ver)
        self.assertIsNone(db.q1("SELECT name FROM sqlite_master WHERE name='_half_migrated'"))
        self.assertEqual(db.q1("SELECT COUNT(*) AS n FROM experiments")["n"], before)


class TestMetricParseRobust(unittest.TestCase):
    """指标解析：nan/inf 拒收、超长行截断、告警可计数。"""

    def setUp(self):
        bootstrap_test_env()
        _reset_exp()
        self.rid = db.create_run(EID, 1, "/tmp/r", "/tmp/l", uid=UID)

    def _count(self, name):
        return db.q("SELECT COUNT(*) AS n FROM metrics WHERE run_id=? AND name=?",
                    (self.rid, name))[0]["n"]

    def test_non_finite_rejected(self):
        ssh_runner._maybe_metric(EID, self.rid, "@@METRIC name=acc value=nan step=1")
        ssh_runner._maybe_metric(EID, self.rid, "@@METRIC name=loss value=inf step=1")
        self.assertEqual(self._count("acc"), 0)
        self.assertEqual(self._count("loss"), 0)
        self.assertGreaterEqual(ssh_runner.parse_warn_count(self.rid), 2)

    def test_normal_metric_ok(self):
        ssh_runner._maybe_metric(EID, self.rid, "@@METRIC name=acc value=0.91 step=3")
        self.assertEqual(self._count("acc"), 1)
        self.assertEqual(ssh_runner.parse_warn_count(self.rid), 0)

    def test_bad_value_counted(self):
        ssh_runner._maybe_metric(EID, self.rid, "@@METRIC name=acc value=abc step=1")
        self.assertEqual(self._count("acc"), 0)
        self.assertEqual(ssh_runner.parse_warn_count(self.rid), 1)

    def test_long_line_truncated_but_parsed(self):
        line = "@@METRIC name=acc value=0.5 step=1 " + "x" * 10000
        ssh_runner.push_log_line(EID, self.rid, line)
        self.assertEqual(self._count("acc"), 1)


class TestGpuSamples(unittest.TestCase):
    """GPU 采样：缓冲批量落库、非法值过滤、超期压成按天聚合。"""

    def setUp(self):
        bootstrap_test_env()
        _reset_exp()
        self.rid = db.create_run(EID, 1, "/tmp/r", "/tmp/l", uid=UID)

    def test_batch_write_filters_nan(self):
        now = db.now()
        n = db.add_gpu_samples([
            {"run_id": self.rid, "experiment_id": EID, "host_id": 1, "gpu_index": 0,
             "name": "RTX 4090", "util": 55.0, "mem_used_mb": 1000,
             "mem_total_mb": 24000, "ts": now},
            {"run_id": self.rid, "experiment_id": EID, "host_id": 1, "gpu_index": 1,
             "name": "RTX 4090", "util": float("nan"), "mem_used_mb": 900,
             "mem_total_mb": 24000, "ts": now},
        ])
        self.assertEqual(n, 2)
        rows = db.gpu_series(self.rid)
        self.assertEqual(len(rows), 2)
        nan_row = [r for r in rows if r["gpu_index"] == 1][0]
        self.assertIsNone(nan_row["util"])

    def test_compact_archives_then_deletes(self):
        old = db.now() - 10 * 86400
        db.add_gpu_samples([
            {"run_id": self.rid, "experiment_id": EID, "host_id": 1, "gpu_index": 0,
             "name": "x", "util": 40.0, "mem_used_mb": 500, "mem_total_mb": 24000, "ts": old},
            {"run_id": self.rid, "experiment_id": EID, "host_id": 1, "gpu_index": 0,
             "name": "x", "util": 60.0, "mem_used_mb": 800, "mem_total_mb": 24000, "ts": old + 60},
        ])
        agg, removed = db.compact_gpu_samples(7)
        self.assertEqual(removed, 2)
        self.assertGreaterEqual(agg, 1)
        daily = db.gpu_daily(self.rid)
        self.assertEqual(daily[0]["samples"], 2)
        self.assertEqual(db.gpu_series(self.rid), [])

    def test_monitor_buffer_then_flush(self):
        from core.execution import monitor
        spec = {"run_id": self.rid, "exp_id": EID, "host_id": 1}
        monitor._buffer_gpu(spec, [{"index": "0", "name": "RTX", "util": 30.0,
                                    "mem_used": 100.0, "mem_total": 24000.0}])
        self.assertEqual(db.gpu_series(self.rid), [])      # 还在缓冲里
        monitor.flush_gpu_samples()
        self.assertEqual(len(db.gpu_series(self.rid)), 1)


class TestDataDrift(unittest.TestCase):
    """数据指纹漂移：run 级快照比对 + 项目内版本历史 + 开跑提醒。"""

    PID = 9731

    def setUp(self):
        bootstrap_test_env()
        db.ex("DELETE FROM project_datasets WHERE project_id=?", (self.PID,))
        db.ex("DELETE FROM project_members WHERE project_id=?", (self.PID,))
        db.ex("DELETE FROM projects WHERE id=?", (self.PID,))
        db.ex("INSERT INTO projects(id,owner_id,name) VALUES(?,?,?)", (self.PID, UID, "漂移项目"))
        db.ex("INSERT INTO project_members(project_id,user_id,role) VALUES(?,?,?)",
              (self.PID, UID, "owner"))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation,project_id) "
              "VALUES(?,?,?,?,?)", (EID, UID, "漂移实验", "指纹", self.PID))

    def _bind_run(self, hash_value):
        snap = [{"id": 1, "name": "cifar10", "version": "v1", "hash": hash_value}]
        with config.as_user(UID):
            rid = db.create_run(EID, 1, "/tmp/r", "/tmp/l", uid=UID)
            db.update_run(rid, dataset_json=json.dumps(snap))
        return rid

    def test_drift_between_two_runs(self):
        r1 = self._bind_run("aaaa1111")
        r2 = self._bind_run("bbbb2222")
        diffs = data_drift.describe_drift(EID, r2)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["name"], "cifar10")
        self.assertTrue(diffs[0]["before"].startswith("v1"))
        self.assertTrue(diffs[0]["after"].startswith("v1"))
        self.assertEqual(data_drift.describe_drift(EID, r1), [])

    def test_warn_writes_notification(self):
        self._bind_run("aaaa1111")
        r2 = self._bind_run("cccc3333")
        self.assertTrue(data_drift.warn_on_start(EID, r2))
        row = db.q1("SELECT COUNT(*) AS n FROM notifications WHERE user_id=? AND kind='data_drift'",
                    (UID,))
        self.assertEqual(row["n"], 1)

    def test_history_and_run_level_drift(self):
        self._bind_run("aaaa1111")
        self._bind_run("bbbb2222")
        db.ex("DELETE FROM project_datasets WHERE project_id=?", (self.PID,))
        db.ex("INSERT INTO project_datasets(user_id,project_id,name,version,content_hash,url,status) "
              "VALUES(?,?,?,?,?,?,?)", (UID, self.PID, "cifar10", "v2", "dddd4444", "", ""))
        hist = db.dataset_fingerprint_history(self.PID)
        self.assertEqual(len({h["hash"] for h in hist}), 2)
        runs = db.dataset_drift_by_run(EID)
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["changed"][0]["now"], "v2")


class TestTimelineNotes(unittest.TestCase):
    """时间线批注：进审计轨迹，可 @成员。"""

    def setUp(self):
        bootstrap_test_env()
        _reset_exp()

    def test_add_and_list(self):
        with config.as_user(UID):
            nid = db.add_note(EID, "这次换成 AdamW 试试", uid=UID)
        notes = db.experiment_notes(EID)
        self.assertEqual(notes[0]["id"], nid)
        self.assertEqual(notes[0]["body"], "这次换成 AdamW 试试")

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            db.add_note(EID, "   ", uid=UID)

    def test_mention_writes_notification(self):
        with config.as_user(UID):
            db.add_note(EID, "@9712 帮忙看下这个 run", mentions=[9712], uid=UID)
        row = db.q1("SELECT COUNT(*) AS n FROM notifications "
                    "WHERE user_id=? AND kind='mention'", (9712,))
        self.assertGreaterEqual(row["n"], 1)


class TestFtsSearch(unittest.TestCase):
    """全局搜索：FTS5 命中与 LIKE 回退都要保证结果正确。"""

    def setUp(self):
        bootstrap_test_env()
        _reset_exp()
        from core.infra import auth  # noqa: F401  (确认模块可用)
        db.ex("UPDATE experiments SET title=?, innovation=? WHERE id=?",
              ("迁移回滚验证实验", "事务与快照", EID))

    def test_fts_hit_on_long_keyword(self):
        data = db.search_all(uid=UID, keyword="迁移回滚", limit=5)
        self.assertIn(EID, [x["id"] for x in data["experiments"]])

    def test_short_keyword_still_works(self):
        data = db.search_all(uid=UID, keyword="迁", limit=5)
        self.assertIn(EID, [x["id"] for x in data["experiments"]])

    def test_index_follows_update_and_delete(self):
        db.ex("UPDATE experiments SET title=? WHERE id=?", ("完全不同的标题", EID))
        data = db.search_all(uid=UID, keyword="迁移回滚", limit=5)
        self.assertNotIn(EID, [x["id"] for x in data["experiments"]])


class TestContextCompression(unittest.TestCase):
    """62 上下文压缩：最近原文保留，较早消息抽成结论/参数/待办摘要。"""

    def setUp(self):
        bootstrap_test_env()
        _reset_exp()
        from core.ai import context_usage as cu
        self.cu = cu

    def _msgs(self, n):
        out = []
        for i in range(n):
            role = "user" if i % 2 == 0 else "assistant"
            out.append({"id": i + 1, "role": role,
                        "content": "第%d轮：lr=1e-3 batch_size=%d 结论：换成余弦退火更稳。"
                                   "待办：再跑一次消融。" % (i, 32 + i)})
        return out

    def test_compress_keeps_recent_and_drops_older(self):
        comp = self.cu.compress(self._msgs(30), keep_recent=8)
        self.assertEqual(len(comp["kept"]), 8)
        self.assertEqual(comp["dropped"], 22)
        self.assertTrue(comp["summary"])
        self.assertEqual(comp["kept"][0]["role"], "user")

    def test_summary_carries_params_and_todos(self):
        comp = self.cu.compress(self._msgs(20), keep_recent=4)
        self.assertTrue(comp["params"])
        self.assertTrue(any("batch_size" in p for p in comp["params"]))
        self.assertIn("待办", comp["summary"])

    def test_short_history_not_compressed(self):
        comp = self.cu.compress(self._msgs(5), keep_recent=8)
        self.assertEqual(comp["dropped"], 0)
        self.assertEqual(comp["summary"], "")

    def test_threshold(self):
        self.assertFalse(self.cu.should_compress(600, 1000))
        self.assertTrue(self.cu.should_compress(700, 1000))

    def test_usage_reflects_compression(self):
        config.save_user_config(UID, {"kaka": {"context_window": 1000}})
        with config.as_user(UID):
            cid = db.get_or_create_kaka_conversation("exp:%d" % EID, uid=UID)
            for m in self._msgs(40):
                db.add_kaka_message(cid, m["role"], "很长的历史消息，用于把窗口撑过阈值。" + m["content"],
                                    uid=UID)
        with config.as_user(UID):
            usage = self.cu.current_usage(UID, scope="exp:%d" % EID, conversation_id=cid)
        self.assertTrue(usage["compressed"])
        self.assertGreater(usage["dropped"], 0)

    def test_audit_written(self):
        from core.agent import kaka as kaka_mod
        kaka_mod._COMPRESS_MARK.pop(EID, None)
        kaka_mod._audit_compress(EID, {"dropped": 12, "saved": 800, "summary_tokens": 120,
                                       "params": ["lr=1e-3"], "todos": []}, uid=UID)
        row = db.q1("SELECT COUNT(*) AS n FROM audit_log WHERE experiment_id=? AND stage='context'",
                    (EID,))
        self.assertEqual(row["n"], 1)


class TestBatchRuns(unittest.TestCase):
    """参数网格：笛卡尔积展开、子 run 归属、参数快照与指标聚合。"""

    def setUp(self):
        bootstrap_test_env()
        _reset_exp()
        import app
        self.app = app

    def test_expand_matrix(self):
        combos = _expand_matrix({"lr": ["1e-3", "1e-4"], "batch_size": [32, 64]})
        self.assertEqual(len(combos), 4)
        self.assertIn({"lr": "1e-3", "batch_size": 64}, combos)

    def test_expand_matrix_rejects_bad_key_and_caps(self):
        self.assertEqual(_expand_matrix({"bad key": [1]}), [])
        self.assertEqual(_expand_matrix({}), [])
        self.assertEqual(len(_expand_matrix({"x": list(range(40))})), 12)   # 单键最多 12 个取值
        combos = _expand_matrix({"x": list(range(12)), "y": [0, 1]})
        self.assertEqual(len(combos), 24)          # 总量上限 24 组

    def test_batch_runs_aggregate(self):
        bid = db.create_run_batch(EID, 1, {"lr": ["1e-3"]}, 2, uid=UID)
        r1 = db.create_run(EID, 1, "/tmp/r1", "/tmp/l1", uid=UID,
                           batch_id=bid, params={"lr": "1e-3", "seed": 1})
        r2 = db.create_run(EID, 1, "/tmp/r2", "/tmp/l2", uid=UID,
                           batch_id=bid, params={"lr": "1e-4", "seed": 2})
        for rid, val in ((r1, 0.8), (r2, 0.5)):
            db.add_metric(rid, "acc", val)
            db.add_metric(rid, "acc", val + 0.1)    # 同名取最后一个点
        rows = db.batch_runs(bid)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["params"]["lr"], "1e-3")
        self.assertAlmostEqual(rows[1]["metrics"]["acc"], 0.6)
        batches = db.list_run_batches(EID)
        self.assertEqual(batches[0]["total"], 2)


class TestArtifacts(unittest.TestCase):
    """产物登记：按文件类型分类、同路径去重更新、断点路径还原成绝对路径。"""

    def setUp(self):
        bootstrap_test_env()
        _reset_exp()
        self.rid = db.create_run(EID, 1, "/srv/exp/runs/7", "/tmp/l", uid=UID)

    def test_kind_classification(self):
        self.assertEqual(db.artifact_kind("best.pt"), "model")
        self.assertEqual(db.artifact_kind("loss.png"), "figure")
        self.assertEqual(db.artifact_kind("metrics.csv"), "data")
        self.assertEqual(db.artifact_kind("run.log"), "log")
        self.assertEqual(db.artifact_kind("notes.bin"), "other")

    def test_register_and_dedupe(self):
        n = db.add_artifacts(EID, self.rid, [{"path": "ckpt/last.pt", "size": 10}], uid=UID)
        self.assertEqual(n, 1)
        db.add_artifacts(EID, self.rid, [{"path": "ckpt/last.pt", "size": 20}], uid=UID)
        items = db.list_artifacts(EID, run_id=self.rid)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["size"], 20)

    def test_ckpt_summary_abs_path(self):
        from core.integration import artifacts as artifacts_mod
        db.add_artifacts(EID, self.rid, [{"path": "ckpt/last.pt", "size": 10}], uid=UID)
        s = artifacts_mod.ckpt_summary(EID)
        self.assertTrue(s["has_checkpoint"])
        self.assertEqual(s["latest"]["abs_path"], "/srv/exp/runs/7/ckpt/last.pt")

    def test_scan_classifies_and_skips(self):
        from core.integration import artifacts as artifacts_mod

        class Ent:
            def __init__(self, name, size=1, is_dir=False):
                self.filename = name
                self.st_size = size
                self.st_mode = 0o040755 if is_dir else 0o100644

        class FakeSftp:
            tree = {
                "/runs/7": [Ent("run.sh"), Ent("last.pt", 100), Ent(".venv", is_dir=True),
                            Ent("ckpt", is_dir=True)],
                "/runs/7/ckpt": [Ent("best.pt", 200), Ent("loss.png", 50)],
            }

            def listdir_attr(self, path):
                return self.tree.get(path, [])

        items = artifacts_mod.scan_sftp(FakeSftp(), "/runs/7")
        names = sorted(i["name"] for i in items)
        self.assertEqual(names, ["best.pt", "last.pt", "loss.png"])
        self.assertTrue(any(i["kind"] == "figure" for i in items))

    def test_purge_clears_artifacts_and_batches(self):
        bid = db.create_run_batch(EID, 1, {}, 1, uid=UID)
        db.add_artifacts(EID, self.rid, [{"path": "a.pt"}], uid=UID)
        db.purge_experiment(EID)
        self.assertEqual(db.list_artifacts(EID), [])
        self.assertIsNone(db.get_run_batch(bid))


class TestLineageGraph(unittest.TestCase):
    """血缘 DAG：fork 链向上向下都能查到，边带派生说明。"""

    P1, P2, P3 = 9751, 9752, 9753

    def setUp(self):
        bootstrap_test_env()
        for eid in (self.P1, self.P2, self.P3):
            db.ex("DELETE FROM experiments WHERE id=?", (eid,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
              (self.P1, UID, "基线", "x"))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
              (self.P2, UID, "改学习率", "x"))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
              (self.P3, UID, "修 bug", "x"))
        db.ex("UPDATE experiments SET forked_from_experiment_id=? WHERE id=?", (self.P1, self.P2))
        db.ex("UPDATE experiments SET forked_from_experiment_id=? WHERE id=?", (self.P2, self.P3))

    def test_graph_contains_ancestors_and_descendants(self):
        g = db.experiment_lineage(self.P2, depth=3, uid=UID)
        ids = sorted(n["id"] for n in g["nodes"])
        self.assertEqual(ids, [self.P1, self.P2, self.P3])
        self.assertEqual(g["current"], self.P2)
        self.assertTrue(any(n["current"] for n in g["nodes"]))
        pairs = {(e["from"], e["to"]) for e in g["edges"]}
        self.assertEqual(pairs, {(self.P1, self.P2), (self.P2, self.P3)})

    def test_depth_limits_walk(self):
        g = db.experiment_lineage(self.P3, depth=1, uid=UID)
        self.assertEqual(sorted(n["id"] for n in g["nodes"]), [self.P2, self.P3])

    def test_isolated_experiment(self):
        db.ex("DELETE FROM experiments WHERE id=?", (9761,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
              (9761, UID, "孤立实验", "x"))
        g = db.experiment_lineage(9761, uid=UID)
        self.assertEqual([n["id"] for n in g["nodes"]], [9761])
        self.assertEqual(g["edges"], [])


if __name__ == "__main__":
    unittest.main()
