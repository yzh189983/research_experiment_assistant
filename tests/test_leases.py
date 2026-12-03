"""A1 执行器租约：抢占 / 续约 / 过期接管 / fencing / 总结 CAS。"""
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core import db  # noqa: E402

UID = 9611
EID = 9621


def _mk_pending_run():
    rid = db.create_run(EID, 1, "/tmp/lease-r", "/tmp/lease-l", uid=UID)
    db.ex("UPDATE runs SET status='pending' WHERE id=?", (rid,))
    return rid


class LeaseTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
              (UID, "lease_u", "x", "user"))
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,title,innovation) VALUES(?,?,?,?)",
              (EID, UID, "租约测试", "A1"))

    def setUp(self):
        db.ex("DELETE FROM run_leases")

    def test_second_owner_is_rejected_while_alive(self):
        rid = _mk_pending_run()
        self.assertEqual(db.acquire_lease(rid, "w1"), 1)
        self.assertIsNone(db.acquire_lease(rid, "w2"))
        self.assertTrue(db.lease_valid(rid, "w2".replace("w2", "w1"), 1))

    def test_same_owner_reacquire_keeps_fencing(self):
        rid = _mk_pending_run()
        f1 = db.acquire_lease(rid, "w1")
        f2 = db.acquire_lease(rid, "w1")
        self.assertEqual(f1, f2)

    def test_expired_lease_is_taken_over_with_new_fencing(self):
        rid = _mk_pending_run()
        self.assertEqual(db.acquire_lease(rid, "w1"), 1)
        db.ex("UPDATE run_leases SET expires_at=? WHERE run_id=?", (db.now() - 1, rid))
        self.assertEqual(db.acquire_lease(rid, "w2"), 2)
        self.assertFalse(db.renew_lease(rid, "w1", 1))
        self.assertTrue(db.renew_lease(rid, "w2", 2))

    def test_release_only_by_holder(self):
        rid = _mk_pending_run()
        fencing = db.acquire_lease(rid, "w1")
        self.assertFalse(db.release_lease(rid, "w2", fencing))
        self.assertTrue(db.release_lease(rid, "w1", fencing))
        self.assertIsNone(db.get_lease(rid))

    def test_concurrent_acquire_has_single_winner(self):
        rid = _mk_pending_run()
        winners = []

        def grab(name):
            try:
                got = db.acquire_lease(rid, name)
            finally:
                db.close_thread_conn()      # 线程专用连接用完即关，别留给 GC
            if got:
                winners.append(name)

        threads = [threading.Thread(target=grab, args=("w%d" % i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(winners), 1, winners)

    def test_claimable_skips_live_lease_and_takes_expired(self):
        free = _mk_pending_run()
        held = _mk_pending_run()
        db.acquire_lease(held, "w1")
        ids = {r["id"] for r in db.claimable_runs(limit=50)}
        self.assertIn(free, ids)
        self.assertNotIn(held, ids)
        db.ex("UPDATE run_leases SET expires_at=? WHERE run_id=?", (db.now() - 1, held))
        ids = {r["id"] for r in db.claimable_runs(limit=50)}
        self.assertIn(held, ids)

    def test_summary_state_is_cas(self):
        rid = _mk_pending_run()
        self.assertTrue(db.begin_summary(rid))
        self.assertFalse(db.begin_summary(rid))     # 另一个进程拿不到
        db.finish_summary(rid, "done")
        self.assertFalse(db.begin_summary(rid))


class ActiveRunTakeoverTest(unittest.TestCase):
    """A1：活跃 run 的接管靠租约过期判定，收尾写入带 fencing。"""

    def setUp(self):
        db.ex("DELETE FROM run_leases")

    def tearDown(self):
        db.ex("DELETE FROM run_leases")

    def test_active_run_only_claimable_after_lease_expires(self):
        rid = _mk_pending_run()
        db.ex("UPDATE runs SET status='running' WHERE id=?", (rid,))
        db.acquire_lease(rid, "dead-worker")
        ids = {r["id"] for r in db.claimable_runs(limit=100)}
        self.assertNotIn(rid, ids)                  # 租约还活着：别人不许动
        db.ex("UPDATE run_leases SET expires_at=? WHERE run_id=?", (db.now() - 1, rid))
        ids = {r["id"] for r in db.claimable_runs(limit=100)}
        self.assertIn(rid, ids)                    # 过期了才允许接管

    def test_stale_writer_cannot_overwrite_finish_state(self):
        rid = _mk_pending_run()
        f1 = db.acquire_lease(rid, "w1")
        self.assertTrue(db.finish_run_guarded(rid, "w1", f1, status="finished"))
        # 租约过期后被 w2 接管（fencing +1）
        db.ex("UPDATE run_leases SET expires_at=? WHERE run_id=?", (db.now() - 1, rid))
        f2 = db.acquire_lease(rid, "w2")
        self.assertEqual(f2, f1 + 1)
        # 老持有者迟到的失败写回必须被丢弃
        self.assertFalse(db.finish_run_guarded(rid, "w1", f1, status="failed"))
        self.assertEqual(db.get_run(rid, uid=UID)["status"], "finished")

    def _running_run(self):
        rid = _mk_pending_run()
        db.ex("UPDATE runs SET status='running', remote_dir='/tmp/rekit_x' WHERE id=?", (rid,))
        db.acquire_lease(rid, "dead-worker")
        db.ex("UPDATE run_leases SET expires_at=? WHERE run_id=?", (db.now() - 1, rid))
        return rid

    def test_recover_resumes_monitoring_when_process_alive(self):
        from core.execution import worker
        rid = self._running_run()
        host = {"id": 1, "name": "h", "kind": "local"}
        with mock.patch.object(worker.db, "get_host", return_value=host), \
             mock.patch("core.execution.monitor.probe",
                        return_value={"exited": False, "exit_code": "", "alive": True}), \
             mock.patch("core.execution.monitor.watch") as watch:
            self.assertEqual(worker.recover_run(db.get_run(rid, uid=UID)), "watching")
            self.assertTrue(watch.called)
        lease = db.get_lease(rid)
        self.assertEqual(lease["owner"], worker.owner_id())     # 租约换到本进程

    def test_recover_finishes_when_remote_already_exited(self):
        from core.execution import worker
        rid = self._running_run()
        host = {"id": 1, "name": "h", "kind": "local"}
        with mock.patch.object(worker.db, "get_host", return_value=host), \
             mock.patch("core.execution.monitor.probe",
                        return_value={"exited": True, "exit_code": "0", "alive": False}):
            self.assertEqual(worker.recover_run(db.get_run(rid, uid=UID)), "finished")
        row = db.get_run(rid, uid=UID)
        self.assertEqual(row["status"], "finished")
        self.assertEqual(row["exit_code"], "0")

    def test_recover_is_quiet_when_probe_fails(self):
        from core.execution import worker
        rid = self._running_run()
        host = {"id": 1, "name": "h", "kind": "local"}
        with mock.patch.object(worker.db, "get_host", return_value=host), \
             mock.patch("core.execution.monitor.probe", side_effect=OSError("ssh timeout")):
            self.assertIsNone(worker.recover_run(db.get_run(rid, uid=UID)))
        # 连不上 ≠ 进程没了：状态保持，租约释放给下一轮
        self.assertEqual(db.get_run(rid, uid=UID)["status"], "running")
        self.assertFalse((db.get_lease(rid) or {}).get("alive"))


if __name__ == "__main__":
    unittest.main()
