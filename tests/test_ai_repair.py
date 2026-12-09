"""跑崩后 AI 按报错修代码：提示词、合并、修复任务、重跑与 API。"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as A  # noqa: E402
import config  # noqa: E402
from core import db  # noqa: E402
from core.ai import repair  # noqa: E402
from core.analysis import guard  # noqa: E402
from core.execution import monitor  # noqa: E402
from web import experiments as exp_web  # noqa: E402
from web import jobs  # noqa: E402

UID = 9855
CSRF = "test-csrf"

CODE = {
    "files": [
        {"path": "main.py", "content": "import nonexistent_pkg\nprint('x')\n"},
        {"path": "requirements.txt", "content": "# none\n"},
    ],
    "entry": "main.py",
}


class _Base(unittest.TestCase):
    def setUp(self):
        bootstrap_test_env()
        with config.as_user(UID):
            db.ex("DELETE FROM experiments WHERE user_id=?", (UID,))
            db.ex("DELETE FROM runs WHERE experiment_id IN "
                  "(SELECT id FROM experiments WHERE user_id=?)", (UID,))
            db.ex("DELETE FROM users WHERE id=?", (UID,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,0)", (UID, "repair_tester", "x", "user"))
        self.client = A.app.test_client()
        with self.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = CSRF

    def post(self, url, payload=None):
        return self.client.post(url, json=payload or {}, headers={"X-CSRF-Token": CSRF})

    def make_exp(self):
        with config.as_user(UID):
            eid = db.create_experiment(
                "崩溃修复实验", "验证 AI 能按运行报错修改代码并重新跑通",
                uid=UID, exec_target="local")
            db.update_experiment(eid, plan_json=json.dumps({"title": "t"}),
                                 code_json=json.dumps(CODE), status="coded")
        return eid

    def make_failed_run(self, eid):
        with config.as_user(UID):
            rid = db.create_run(eid, 1, "/tmp/repair-r", "/tmp/repair-l", uid=UID)
            db.update_run(rid, status="failed", exit_code="1",
                          log_tail="Traceback...\nModuleNotFoundError: No module named 'nonexistent_pkg'\n",
                          diagnosis_json=json.dumps({
                              "signature": "ModuleNotFoundError",
                              "cause": "缺少 Python 依赖包", "severity": "high",
                              "fixes": ["补 requirements"], "evidence": {"line_no": 1,
                                                                         "line": "ModuleNotFoundError"}}))
        return rid


class TestRepairPromptAndMerge(_Base):
    def test_prompt_contains_log_code_and_diagnosis(self):
        prompt = repair.build_prompt(
            {"title": "t"}, CODE,
            {"log_tail": "ModuleNotFoundError: No module named 'x'", "exit_code": "1",
             "status": "failed", "diagnosis": {"signature": "ModuleNotFoundError"}})
        self.assertIn("main.py", prompt)
        self.assertIn("nonexistent_pkg", prompt)
        self.assertIn("ModuleNotFoundError", prompt)
        self.assertIn("requirements.txt", prompt)

    def test_prompt_truncates_long_log(self):
        prompt = repair.build_prompt({}, CODE, {"log_tail": "x" * 20000})
        self.assertLessEqual(len(prompt), 20000 + 12000)
        self.assertIn("已截断", prompt)

    def test_merge_replaces_changed_files_and_keeps_others(self):
        data = {"files": [{"path": "main.py", "content": "print(1)\n"}],
                "notes": "去掉坏依赖"}
        merged = repair.merge_code(CODE, data)
        by_path = {f["path"]: f["content"] for f in merged["files"]}
        self.assertIn("print(1)", by_path["main.py"])
        self.assertIn("requirements.txt", by_path)   # 没返回的文件保留
        self.assertEqual(merged["files"][0]["path"], "main.py")
        self.assertIn("去掉坏依赖", merged["notes"])

    def test_merge_rejects_missing_main(self):
        with self.assertRaises(Exception):
            repair.merge_code({"files": [{"path": "requirements.txt", "content": "numpy\n"}]},
                              {"files": [{"path": "requirements.txt", "content": "numpy\n"}]})

    def test_repair_code_uses_llm_and_progress(self):
        seen = []
        raw = json.dumps({"files": [{"path": "main.py", "content": "print('fixed')\n"}],
                          "notes": "删除坏依赖"})
        with mock.patch.object(repair.llm, "chat", return_value=raw) as chat:
            code = repair.repair_code({"title": "t"}, CODE,
                                      {"log_tail": "ModuleNotFoundError"},
                                      on_progress=seen.append)
        self.assertIn("fixed", {f["path"]: f["content"] for f in code["files"]}["main.py"])
        self.assertTrue(chat.called)
        self.assertTrue(any("正在" in m for m in seen))

    def test_repair_code_rejects_bad_json(self):
        with mock.patch.object(repair.llm, "chat", return_value="不是 JSON"):
            with self.assertRaises(Exception):
                repair.repair_code({}, CODE, {"log_tail": "boom"})


class TestRepairActions(_Base):
    def test_code_errors_map_to_repair(self):
        for sig in ("ModuleNotFoundError", "ImportError", "SyntaxError", "KeyError",
                    "AssertionError", "No such file", "CUDA unavailable"):
            plan = guard.plan_heal({"signature": sig})
            self.assertEqual(plan["action"], "repair", sig)
        self.assertEqual(guard.plan_heal({"signature": "CUDA OOM"})["action"], "reallocate")
        self.assertEqual(guard.plan_heal({"signature": "timeout"})["action"], "retry")

    def test_auto_heal_routes_code_errors_to_repair(self):
        eid = self.make_exp()
        rid = self.make_failed_run(eid)
        with config.as_user(UID):
            db.set_guard_config(eid, [], auto_heal=True)
            with mock.patch.object(monitor, "_start_auto_repair",
                                   return_value="repair") as start:
                self.assertEqual(monitor._maybe_auto_heal(rid, eid), "repair")
        start.assert_called_once()

    def test_manual_repair_endpoint_schedules_job(self):
        eid = self.make_exp()
        rid = self.make_failed_run(eid)
        with mock.patch.object(exp_web, "bg") as bg:
            r = self.post(f"/api/experiments/{eid}/repair", {"run_id": rid, "rerun": True})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.get_json()["run_id"], rid)
        bg.assert_called_once()
        args = bg.call_args.args
        self.assertEqual(args[0], eid)
        self.assertEqual(args[1], "repair")
        self.assertEqual(args[3], rid)

    def test_manual_repair_requires_failed_run(self):
        eid = self.make_exp()
        r = self.post(f"/api/experiments/{eid}/repair", {})
        self.assertEqual(r.status_code, 400)

    def test_job_repair_updates_code_and_reruns(self):
        eid = self.make_exp()
        rid = self.make_failed_run(eid)
        new_code = {
            "files": [{"path": "main.py", "content": "print('fixed')\n"},
                      {"path": "requirements.txt", "content": "# none\n"}],
            "entry": "main.py", "notes": "删掉坏依赖",
        }
        with mock.patch.object(jobs.repair_mod, "repair_code", return_value=new_code), \
                mock.patch.object(jobs.db, "active_run_count", return_value=0), \
                mock.patch("web.deps._max_active_runs", return_value=10), \
                mock.patch("web.runs._create_run_row", return_value=(999, 42, "sha", [])) as cr, \
                mock.patch("web.deps._job_run", return_value=True) as run_job:
            with config.as_user(UID):
                nrid = jobs._job_repair(eid, rid, rerun=True)
        self.assertEqual(nrid, 999)
        with config.as_user(UID):
            exp = db.get_experiment(eid)
        self.assertIn("fixed", exp["code_json"])
        self.assertTrue(cr.called)
        self.assertTrue(run_job.called)
        run_job.assert_called_once()
        self.assertEqual(run_job.call_args.args[0], eid)
        self.assertEqual(run_job.call_args.args[1], 999)

    def test_job_repair_without_rerun_keeps_code(self):
        eid = self.make_exp()
        rid = self.make_failed_run(eid)
        new_code = {"files": [{"path": "main.py", "content": "print('fixed')\n"}],
                    "entry": "main.py", "notes": "fix"}
        with mock.patch.object(jobs.repair_mod, "repair_code", return_value=new_code), \
                mock.patch("web.runs._create_run_row") as cr, \
                mock.patch("web.deps._job_run") as run_job:
            with config.as_user(UID):
                self.assertIsNone(jobs._job_repair(eid, rid, rerun=False))
        self.assertFalse(cr.called)
        self.assertFalse(run_job.called)

    def test_job_repair_rejects_non_failed_run(self):
        eid = self.make_exp()
        with config.as_user(UID):
            rid = db.create_run(eid, 1, "/tmp/r", "/tmp/l", uid=UID)
            db.update_run(rid, status="finished", exit_code="0")
        with config.as_user(UID):
            with self.assertRaises(ValueError):
                jobs._job_repair(eid, rid, rerun=True)


if __name__ == "__main__":
    unittest.main()
