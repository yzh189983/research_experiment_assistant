"""第二十二版 J5：算力账（GPU 功耗采样、能量积分、归档、碳排与报告）。

覆盖：
- nvidia-smi 含 power.draw / power.limit 时落库；旧格式解析回退为 None；
- 10 个间隔 10 秒的功率采样积分与手算梯形面积一致；多卡 / 跨 run 不串数据；
- 缺功率字段显示「—」，估算必须显式标 estimated；外部导入 run 标「无采样」；
- gpu_samples_daily 压缩后仍保留 energy_wh；未配置排放因子只显示 kWh，配置后换算正确；
- 报告 / 打印页 / 项目阶段报告出现「算力与能耗」；原有成本与 GPU 序列字段不变。
"""
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
import config  # noqa: E402
from core import db, report  # noqa: E402
from core.analysis import energy, project_report  # noqa: E402
from core.execution import gpu_probe, monitor, ssh_runner  # noqa: E402

UID, PID, EID = 883001, 883002, 883003


class EnergyTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
              "VALUES(?,?,?,?,?)", (UID, "en_u", "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "J5 能耗项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "J5 能耗实验", "x" * 20, "done", "local",
               cls.host_id, db.now()))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))
        db.ex("DELETE FROM gpu_samples WHERE run_id NOT IN (SELECT id FROM runs)")
        db.ex("DELETE FROM gpu_samples_daily WHERE run_id NOT IN (SELECT id FROM runs)")
        # 清掉本用户的 energy 覆盖，测试从「未配置因子」开始
        try:
            config.save_user_config(UID, {"energy": {"emission_factor": None}})
        except Exception:
            pass

    def tearDown(self):
        try:
            config.save_user_config(UID, {"energy": {"emission_factor": None}})
        except Exception:
            pass
        self._ctx.__exit__(None, None, None)

    def _run(self, **fields):
        rid = db.create_run(EID, self.host_id, remote_dir="", local_dir="")
        vals = {"status": "finished", "started_at": db.now() - 600,
                "finished_at": db.now()}
        vals.update(fields)
        cols = ", ".join("%s=?" % k for k in vals)
        db.ex("UPDATE runs SET %s WHERE id=?" % cols, list(vals.values()) + [rid])
        return rid

    def _samples(self, rid, points, gpu_index=0, **extra):
        rows = []
        for ts, power in points:
            row = {"run_id": rid, "experiment_id": EID, "host_id": self.host_id,
                   "gpu_index": gpu_index, "name": "NVIDIA A100", "util": 80,
                   "mem_used_mb": 1000, "mem_total_mb": 40000,
                   "power_w": power, "power_limit_w": 250, "ts": ts}
            row.update(extra)
            rows.append(row)
        db.add_gpu_samples(rows)

    def test_parse_power_columns_and_fallback(self):
        out = ("0, NVIDIA A100, 50, 1024, 4096, 123.5, 250.0\n"
               "1, NVIDIA A100, 20, 512, 4096, [N/A], [Not Supported]\n")
        gpus = ssh_runner.parse_gpu(out)
        self.assertEqual(len(gpus), 2)
        self.assertAlmostEqual(gpus[0]["power_w"], 123.5)
        self.assertAlmostEqual(gpus[0]["power_limit_w"], 250.0)
        self.assertIsNone(gpus[1]["power_w"])
        self.assertIsNone(gpus[1]["power_limit_w"])
        # 旧格式 5 列（回退查询）：不报错，功率为 None
        old = ssh_runner.parse_gpu("0, NVIDIA A100, 50, 1024, 4096\n")
        self.assertAlmostEqual(old[0]["util"], 50)
        self.assertIsNone(old[0]["power_w"])
        # gpu_probe：8 列带功耗 / 6 列回退
        p8 = gpu_probe.parse("0, A100, 40960, 1024, 50, 535.1, 111.5, 250.0\n")
        self.assertAlmostEqual(p8["gpus"][0]["power_w"], 111.5)
        self.assertAlmostEqual(p8["gpus"][0]["power_limit_w"], 250.0)
        p6 = gpu_probe.parse("0, A100, 40960, 1024, 50, 535.1\n")
        self.assertIsNone(p6["gpus"][0]["power_w"])
        self.assertIn("power.draw", gpu_probe.QUERY)
        self.assertIn("power.limit", gpu_probe.QUERY)
        # 监控采样 SQL 也请求了功耗字段，且保留原查询回退
        src = open(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "core", "execution", "monitor.py"),
            encoding="utf-8").read()
        self.assertIn("memory.total,power.draw,power.limit", src)
        self.assertIn('"memory.total --format=csv', src)

    def test_gpu_samples_store_power_and_series(self):
        rid = self._run()
        ts = db.now() - 100
        self._samples(rid, [(ts, 100.0), (ts + 10, 120.0)])
        rows = db.gpu_samples_for_run(rid)
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(rows[0]["power_w"], 100.0)
        self.assertAlmostEqual(rows[1]["power_limit_w"], 250.0)
        series = db.gpu_series(rid)
        self.assertEqual(len(series), 2)
        self.assertIn("power_w", series[0])
        self.assertIn("util", series[0])

    def test_trapezoid_matches_hand_calc_and_multi_card(self):
        rid = self._run()
        t0 = 1700000000.0
        pts = [(t0 + 10 * i, 100.0) for i in range(10)]
        self._samples(rid, pts, gpu_index=0)
        # 9 段 × 10 秒 × 100W = 9000 J = 2.5 Wh
        e = energy.run_energy(rid)
        self.assertTrue(e["available"])
        self.assertTrue(e["measured"])
        self.assertFalse(e["estimated"])
        self.assertAlmostEqual(e["kwh"], 0.0025, places=6)
        self.assertEqual(e["cards"], 1)
        # 多卡各算各的：第二张卡 200W 同样 90 秒 → +5Wh
        self._samples(rid, pts, gpu_index=1, power_w=200.0)
        e2 = energy.run_energy(rid)
        self.assertEqual(e2["cards"], 2)
        self.assertAlmostEqual(e2["kwh"], 0.0075, places=6)
        # 变功率梯形面积手算：100W 10s + 200W 10s → (150W*10 + 200W*10)/3600 Wh
        rid2 = self._run()
        self._samples(rid2, [(t0, 100.0), (t0 + 10, 200.0), (t0 + 20, 200.0)])
        e3 = energy.run_energy(rid2)
        expected_wh = (100 + 200) / 2 * 10 / 3600 + (200 + 200) / 2 * 10 / 3600
        self.assertAlmostEqual(e3["kwh"], expected_wh / 1000.0, places=8)
        # 跨 run 不串数据：实验汇总 = 两个 run 之和
        data = energy.experiment_energy(EID, uid=UID)
        self.assertAlmostEqual(data["kwh"], e2["kwh"] + e3["kwh"], places=6)

    def test_missing_power_estimate_and_imported(self):
        rid = self._run()
        t0 = 1700000100.0
        # 没有 power_w，但有 util + power_limit → 显式估算（50% × 200W = 100W）
        self._samples(rid, [(t0, None), (t0 + 10, None)], power_limit_w=200.0)
        # 上面 _samples 默认 util=80，改为 50 重新写
        db.ex("DELETE FROM gpu_samples WHERE run_id=?", (rid,))
        self._samples(rid, [(t0, None), (t0 + 10, None)], util=50, power_limit_w=200.0)
        e = energy.run_energy(rid)
        self.assertTrue(e["available"])
        self.assertTrue(e["estimated"])
        self.assertFalse(e["measured"])
        self.assertAlmostEqual(e["kwh"], 100 * 10 / 3600 / 1000, places=8)
        # 既无功率也没有 limit → 显示「—」，不补造
        rid2 = self._run()
        self._samples(rid2, [(t0, None), (t0 + 10, None)], util=80, power_limit_w=None)
        e2 = energy.run_energy(rid2)
        self.assertFalse(e2["available"])
        self.assertIn("无功耗", e2["reason"])
        data = energy.experiment_energy(EID, uid=UID)
        row2 = [x for x in data["runs"] if x["run_id"] == rid2][0]
        self.assertEqual(row2["display"], "—")
        # 外部导入 run：无采样，不伪造能耗 / 不显示估算
        rid3 = self._run(source="imported", external_id="ext-1", external_json="{}")
        e3 = energy.run_energy(rid3)
        self.assertFalse(e3["available"])
        self.assertIn("无采样", e3["reason"])
        data = energy.experiment_energy(EID, uid=UID)
        row3 = [x for x in data["runs"] if x["run_id"] == rid3][0]
        self.assertEqual(row3["display"], "无采样")
        self.assertIsNone(row3["kwh"])
        self.assertAlmostEqual(data["kwh"], e["kwh"], places=8)

    def test_compaction_keeps_energy(self):
        rid = self._run()
        # 10 天前当地 12:00 起，3 个点间隔 10 秒，100W 恒功率
        t = time.time() - 10 * 86400
        lt = time.localtime(t)
        base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))
        self._samples(rid, [(base, 100.0), (base + 10, 100.0), (base + 20, 100.0)])
        expected_wh = 100.0 * 20 / 3600.0
        n_rows, n_del = db.compact_gpu_samples(keep_days=7)
        self.assertGreaterEqual(n_rows, 1)
        self.assertEqual(n_del, 3)
        daily = db.gpu_daily(rid)
        self.assertTrue(daily)
        self.assertAlmostEqual(sum(float(d["energy_wh"] or 0) for d in daily),
                               expected_wh, places=5)
        e = energy.run_energy(rid)
        self.assertTrue(e["available"])
        self.assertTrue(e["measured"])
        self.assertAlmostEqual(e["kwh"], expected_wh / 1000.0, places=8)
        self.assertIn("按天", e["basis"])

    def test_carbon_factor_settings_and_reports(self):
        rid = self._run()
        t0 = 1700000200.0
        self._samples(rid, [(t0 + 10 * i, 100.0) for i in range(10)])
        # 未配置排放因子：只显示 kWh，不显示碳排
        data = energy.experiment_energy(EID, uid=UID)
        self.assertIsNone(data["factor"])
        self.assertIsNone(data["carbon_kg"])
        md = report.markdown(report.build(EID))
        self.assertIn("算力与能耗", md)
        self.assertIn("kWh", md)
        self.assertIn("仅 GPU 功耗采样", md)
        self.assertIn("未配置电力排放因子", md)
        # 设置页保存排放因子（按账号覆盖全局）
        r = self.client.post("/api/settings", json={
            "energy": {"emission_factor": 0.5}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertIn("0.5", json.dumps(self.client.get("/api/settings").get_json()))
        data = energy.experiment_energy(EID, uid=UID)
        self.assertAlmostEqual(data["factor"], 0.5)
        self.assertAlmostEqual(data["carbon_kg"], data["kwh"] * 0.5, places=6)
        md = report.markdown(report.build(EID))
        self.assertIn("kgCO₂e", md)
        self.assertIn("因子来源与取值由用户负责", md)
        # 非法因子 400；留空恢复只显示 kWh
        r = self.client.post("/api/settings", json={"energy": {"emission_factor": -1}})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/settings", json={"energy": {"emission_factor": ""}})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(energy.experiment_energy(EID, uid=UID)["carbon_kg"])
        # 实验页 API
        r = self.client.get("/api/experiments/%s/energy" % EID)
        self.assertEqual(r.status_code, 200)
        api_data = r.get_json()
        self.assertIn("runs", api_data)
        self.assertIn("boundary", api_data)
        # 打印页 / 项目阶段报告
        html = self.client.get("/report/%s" % EID).get_data(as_text=True)
        self.assertIn("算力与能耗", html)
        self.assertNotIn("kgCO₂e（按", html)
        phtml = self.client.get("/api/projects/%s/report.html" % PID).get_data(as_text=True)
        self.assertIn("算力与能耗", phtml)
        pr = project_report.build(PID)
        self.assertIn("算力与能耗", project_report.markdown(pr))
        # 设置页可看到入口
        self.assertIn("算力与能耗", self.client.get("/settings").get_data(as_text=True))

    def test_report_imported_run_no_sampling(self):
        self._run(source="imported", external_id="ext-2", external_json="{}")
        md = report.markdown(report.build(EID))
        self.assertIn("算力与能耗", md)
        self.assertIn("无采样", md)
        # 原有成本 / GPU 图表字段保持可用
        self.assertIn("GPU：", md)
        rows = db.gpu_cost_rows(experiment_id=EID)
        self.assertEqual(len(rows), 1)
        self.assertIn("cost", rows[0])
        self.assertIn("gpu_hours", rows[0])


if __name__ == "__main__":
    unittest.main()
