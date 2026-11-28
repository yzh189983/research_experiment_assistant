"""F23 终端智能体：任务/步骤状态机、三态审批、拒绝重排、并发抢占。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env
bootstrap_test_env()

from core.agent import term_agent  # noqa: E402
from core.execution import ssh_runner  # noqa: E402
from core.storage import db  # noqa: E402

UID = 1
HID = 1


def _plan(*steps):
    """把 _ask_plan 的返回固定成给定命令序列。"""
    return [{"command": c, "intent": "测试步骤"} for c in steps]


class TestTermAgent(unittest.TestCase):
    def setUp(self):
        # enterContext 只回收自己这一个 patch；用 stopall() 会顺手关掉别的模块
        # 在导入期 start 的 patch，导致后续用例莫名失败。
        # 同步执行后台任务：状态机测试不依赖 sleep
        self.enterContext(mock.patch.object(
            term_agent, "_spawn", side_effect=lambda fn, *a: fn(*a)))
        self.enterContext(mock.patch.object(
            db, "get_host",
            side_effect=lambda i, uid=None, include_secrets=False:
            {"id": i, "user_id": uid}))
        self._run = self.enterContext(mock.patch.object(
            ssh_runner, "run", return_value=(0, "ok\n", "")))
        self.enterContext(mock.patch.object(
            ssh_runner, "get_cached_client", return_value=object()))
        # 测试环境没有 LLM：规划本身被 mock 掉，只把「可用性」点亮
        self.enterContext(mock.patch.object(term_agent, "ready", return_value=True))

    def tearDown(self):
        for t in db.q("SELECT id FROM agent_tasks WHERE user_id=?", (UID,)):
            db.ex("DELETE FROM agent_steps WHERE task_id=?", (t["id"],))
            db.ex("DELETE FROM agent_tasks WHERE id=?", (t["id"],))

    def _task(self, goal="测试目标：看看磁盘", cmds=("ls -la", "df -h")):
        with mock.patch.object(term_agent, "_ask_plan", return_value=_plan(*cmds)):
            task = term_agent.create_task(UID, HID, goal)
        return task["id"]

    def test_create_rejects_short_goal(self):
        with self.assertRaises(ValueError):
            term_agent.create_task(UID, HID, "hi")

    def test_create_requires_llm(self):
        with mock.patch.object(term_agent, "ready", return_value=False):
            with self.assertRaises(RuntimeError):
                term_agent.create_task(UID, HID, "看看磁盘还剩多少空间")

    def test_plan_waits_for_approval_then_executes(self):
        tid = self._task()
        d = term_agent.detail(UID, tid)
        self.assertEqual([s["status"] for s in d["steps"]], ["awaiting", "pending"])
        self.assertEqual(d["task"]["status"], "awaiting")
        # 规划完成≠自动执行：文件里不该有任何输出
        self.assertIsNone(d["steps"][0]["exit_code"])

        term_agent.approve(UID, d["steps"][0]["id"])
        d = term_agent.detail(UID, tid)
        self.assertEqual(d["steps"][0]["status"], "done")
        self.assertEqual(d["steps"][0]["exit_code"], 0)
        self.assertEqual(d["steps"][1]["status"], "awaiting")

        term_agent.approve(UID, d["steps"][1]["id"])
        d = term_agent.detail(UID, tid)
        self.assertEqual(d["task"]["status"], "done")
        self.assertIn("成功 2", d["task"]["summary"])

    def test_skip_moves_on_without_executing(self):
        tid = self._task()
        first = term_agent.detail(UID, tid)["steps"][0]
        term_agent.skip(UID, first["id"], "这条不用了")
        d = term_agent.detail(UID, tid)
        self.assertEqual(d["steps"][0]["status"], "skipped")
        self.assertEqual(d["steps"][1]["status"], "awaiting")
        # 跳过的步骤绝不能碰服务器
        for call in self._run.call_args_list:
            self.assertNotIn("ls -la", call.args[1])

    def test_reject_drops_pending_and_replans(self):
        tid = self._task(cmds=("rm -rf /data/old", "echo after-1", "echo after-2"))
        first = term_agent.detail(UID, tid)["steps"][0]
        more = _plan("du -sh /data", "ls /data")
        with mock.patch.object(term_agent, "_ask_plan", return_value=more) as ask:
            term_agent.reject(UID, first["id"], "先别删，列出来给我看")

        d = term_agent.detail(UID, tid)
        by_idx = {s["idx"]: s for s in d["steps"]}
        self.assertEqual(by_idx[0]["status"], "rejected")
        # 原计划被否决后，后面的步骤作废（不能拿没发生过的前置换算）
        self.assertEqual(by_idx[1]["status"], "skipped")
        self.assertEqual(by_idx[2]["status"], "skipped")
        self.assertEqual(by_idx[3]["status"], "awaiting")
        self.assertIn("先别删", ask.call_args[0][3][0]["note"])
        # 作废的步骤带专门标记，收尾时不计入「用户跳过」
        self.assertEqual(by_idx[1]["decision_note"], term_agent.DROPPED_NOTE)

    def test_double_approve_is_rejected(self):
        tid = self._task()
        sid = term_agent.detail(UID, tid)["steps"][0]["id"]
        term_agent.approve(UID, sid)
        with self.assertRaises(term_agent.StateError):
            term_agent.approve(UID, sid)

    def test_cancel_stops_further_steps(self):
        tid = self._task(cmds=("ls", "df -h", "du -sh /data"))
        term_agent.cancel(UID, tid)
        self.assertEqual(term_agent.detail(UID, tid)["task"]["status"], "cancelled")

    def test_task_list_reports_progress(self):
        tid = self._task()
        sid = term_agent.detail(UID, tid)["steps"][0]["id"]
        term_agent.approve(UID, sid)
        row = [t for t in db.list_agent_tasks(HID, UID) if t["id"] == tid][0]
        self.assertEqual(row["steps_total"], 2)
        self.assertEqual(row["steps_done"], 1)

    def test_plan_ignores_garbage_from_llm(self):
        with mock.patch.object(term_agent, "_ask_plan", return_value=[]):
            tid = term_agent.create_task(UID, HID, "和服务器无关的问题")["id"]
        d = term_agent.detail(UID, tid)
        self.assertEqual(d["steps"], [])
        self.assertEqual(d["task"]["status"], "failed")
        self.assertIn("拆不出", d["task"]["summary"])


if __name__ == "__main__":
    unittest.main()
