"""定时邮件提醒：时间判断 / 摘要内容 / 去重发送 / 设置页与接口。"""
import datetime
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

from core import db  # noqa: E402
from core.integration import reminders  # noqa: E402

UID = 9402


def _at(y, m, d, hh, mm):
    return datetime.datetime(y, m, d, hh, mm)


def _item(**kw):
    base = {"id": "r-test", "enabled": True, "frequency": "daily", "time": "09:00",
            "weekday": 1, "date": "", "project_id": 0, "email": "",
            "include": ["running", "finished", "failed"], "last_sent_at": 0}
    base.update(kw)
    return base


class TestSchedule(unittest.TestCase):
    def test_daily_due_and_late(self):
        now = _at(2026, 12, 7, 9, 5)
        self.assertIsNotNone(reminders.scheduled_at(_item(), now))
        self.assertIsNone(reminders.scheduled_at(_item(), _at(2026, 12, 7, 8, 59)))

    def test_daily_not_repeated(self):
        now = _at(2026, 12, 7, 10, 0)
        sent = now.replace(hour=9, minute=1).timestamp()
        self.assertIsNone(reminders.scheduled_at(_item(last_sent_at=sent), now))

    def test_daily_grace_expired(self):
        self.assertIsNone(reminders.scheduled_at(_item(), _at(2026, 12, 7, 13, 0)))

    def test_weekly_only_on_weekday(self):
        monday = _at(2026, 12, 7, 9, 5)
        self.assertEqual(monday.isoweekday(), 1)
        self.assertIsNotNone(reminders.scheduled_at(_item(frequency="weekly", weekday=1), monday))
        self.assertIsNone(reminders.scheduled_at(_item(frequency="weekly", weekday=2), monday))

    def test_once_and_disabled(self):
        now = _at(2026, 12, 7, 9, 5)
        self.assertIsNotNone(reminders.scheduled_at(
            _item(frequency="once", date="2026-12-07"), now))
        self.assertIsNone(reminders.scheduled_at(
            _item(frequency="once", date="2026-12-08"), now))
        self.assertIsNone(reminders.scheduled_at(_item(enabled=False), now))


class TestNormalize(unittest.TestCase):
    def test_defaults_and_id(self):
        row = reminders.normalize({"frequency": "daily", "time": "7:5"})
        self.assertEqual(row["time"], "07:05")
        self.assertTrue(row["id"].startswith("r-"))
        self.assertEqual(row["include"], ["running", "finished", "failed"])

    def test_bad_input(self):
        for bad in ({"frequency": "hourly"}, {"time": "25:00"},
                    {"frequency": "weekly", "weekday": 9},
                    {"frequency": "once", "date": "2026-13-01"},
                    {"email": "not-an-email"}):
            with self.assertRaises(ValueError):
                reminders.normalize(bad)

    def test_save_preserves_last_sent(self):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (UID, "rem_u", "x", "member", db.now()))
        db.save_reminders(UID, [_item(id="r-keep", last_sent_at=123.0)])
        saved = reminders.save_items(UID, [{"id": "r-keep", "frequency": "daily",
                                            "time": "09:30", "enabled": True}])
        self.assertEqual(saved[0]["last_sent_at"], 123.0)
        self.assertEqual(db.get_reminders(UID)[0]["time"], "09:30")
        self.assertEqual(reminders.save_items(UID, []), [])
        db.ex("DELETE FROM users WHERE id=?", (UID,))


class TestDigestAndRun(unittest.TestCase):
    def setUp(self):
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (UID, "rem_u", "x", "member", db.now()))

    def tearDown(self):
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def test_digest_lists_active_and_recent(self):
        now = _at(2026, 12, 7, 9, 0)
        exps = [{"id": 1, "title": "正在跑的实验", "status": "running", "project_id": 0},
                {"id": 2, "title": "刚完成的实验", "status": "done", "project_id": 0},
                {"id": 3, "title": "失败的实验", "status": "failed", "project_id": 0}]
        runs = {1: {"id": 11, "status": "running", "started_at": now.timestamp() - 120},
                2: {"id": 12, "status": "finished", "finished_at": now.timestamp() - 600},
                3: {"id": 13, "status": "failed", "finished_at": now.timestamp() - 300}}
        with mock.patch.object(reminders.db, "list_experiments", return_value=exps), \
                mock.patch.object(reminders.db, "latest_run",
                                  side_effect=lambda eid, uid=None: runs.get(eid)), \
                mock.patch.object(reminders.db, "list_projects", return_value=[]):
            subject, text, html_body = reminders.build_digest(UID, _item(), now)
        self.assertIn("实验进展", subject)
        for title in ("正在跑的实验", "刚完成的实验", "失败的实验"):
            self.assertIn(title, text)
            self.assertIn(title, html_body)
        self.assertIn("进行中", text)
        self.assertIn("最近 24 小时完成", text)

    def test_digest_respects_include_and_scope(self):
        now = _at(2026, 12, 7, 9, 0)
        with mock.patch.object(reminders.db, "list_experiments", return_value=[]) as q, \
                mock.patch.object(reminders.db, "list_projects",
                                  return_value=[{"id": 5, "name": "课题 A"}]):
            _, text, _ = reminders.build_digest(
                UID, _item(include=["running"], project_id=5), now)
        q.assert_called_once_with(uid=UID, project_id=5)
        self.assertIn("课题 A", text)
        self.assertIn("没有需要提醒", text)

    def test_run_due_sends_once_and_disables_once(self):
        now = _at(2026, 12, 7, 9, 0)
        item = _item(frequency="once", date="2026-12-07")
        with mock.patch.object(reminders, "_cfg", return_value={"enabled": True,
                                                               "grace_minutes": 180}), \
                mock.patch.object(reminders.mail, "is_enabled", return_value=True), \
                mock.patch.object(reminders.db, "list_users", return_value=[{"id": UID}]), \
                mock.patch.object(reminders, "get_items", return_value=[item]), \
                mock.patch.object(reminders, "_send", return_value=(True, "")) as send, \
                mock.patch.object(reminders.db, "mark_reminder_sent") as mark:
            stats = reminders.run_due(now)
        self.assertEqual(stats["sent"], 1)
        send.assert_called_once()
        mark.assert_called_once()
        self.assertTrue(mark.call_args.kwargs.get("disable"))

    def test_send_uses_reminder_email_not_account(self):
        now = _at(2026, 12, 7, 9, 0)
        with mock.patch.object(reminders, "build_digest",
                               return_value=("s", "t", "<p>h</p>")), \
                mock.patch.object(reminders.mail, "send_mail") as send:
            ok, err = reminders._send(UID, _item(email="mc36629@umac.mo"), now)
        self.assertTrue(ok, err)
        self.assertEqual(send.call_args.args[0], "mc36629@umac.mo")

    def test_run_due_skips_when_mail_disabled(self):
        with mock.patch.object(reminders.mail, "is_enabled", return_value=False), \
                mock.patch.object(reminders.db, "list_users") as users:
            stats = reminders.run_due(_at(2026, 12, 7, 9, 0))
        self.assertEqual(stats["sent"], 0)
        users.assert_not_called()


class TestReminderWeb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.client = app_module.app.test_client()
        db.ex("DELETE FROM users WHERE id=?", (UID,))
        db.ex("INSERT INTO users(id,username,password_hash,role,email,created_at) VALUES(?,?,?,?,?,?)",
              (UID, "rem_web_u", "x", "member", "rem@example.com", db.now()))
        with cls.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    @classmethod
    def tearDownClass(cls):
        db.ex("DELETE FROM users WHERE id=?", (UID,))

    def test_settings_page_shows_new_cards(self):
        r = self.client.get("/settings")
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn("云文档导出", body)
        self.assertIn("定时邮件提醒", body)
        self.assertIn("飞书云文档", body)

    def test_reminder_crud_api(self):
        r = self.client.post("/api/profile/reminders", json={"reminders": [{
            "name": "每日进展", "frequency": "daily", "time": "09:00",
            "include": ["running", "finished"], "project_id": 0}]})
        self.assertEqual(r.status_code, 200, r.data[:300])
        saved = r.get_json()["reminders"]
        self.assertEqual(len(saved), 1)
        rid = saved[0]["id"]
        got = self.client.get("/api/profile/reminders").get_json()["reminders"]
        self.assertEqual(got[0]["id"], rid)
        bad = self.client.post("/api/profile/reminders",
                               json={"reminders": [{"frequency": "hourly"}]})
        self.assertEqual(bad.status_code, 400)

    def test_reminder_test_route_uses_row_email(self):
        from web import misc as misc_mod
        with mock.patch.object(misc_mod.mail, "is_enabled", return_value=True), \
                mock.patch.object(misc_mod.reminders, "send_test",
                                  return_value="mc36629@umac.mo") as send:
            r = self.client.post("/api/profile/reminders/test",
                                 json={"email": "mc36629@umac.mo"})
        self.assertEqual(r.status_code, 200, r.data[:300])
        self.assertEqual(r.get_json()["to"], "mc36629@umac.mo")
        send.assert_called_once_with(UID, "mc36629@umac.mo")

    def test_cloud_docs_api_masks_secret(self):
        r = self.client.post("/api/cloud-docs", json={"feishu": {
            "enabled": True, "app_id": "cli_test", "app_secret": "top-secret",
            "folder_token": "fld-test"}})
        self.assertEqual(r.status_code, 200, r.data[:300])
        status = r.get_json()["providers"]
        feishu = [x for x in status if x["id"] == "feishu"][0]
        self.assertTrue(feishu["configured"])
        secret = [f for f in feishu["fields"] if f["key"] == "app_secret"][0]["value"]
        self.assertNotIn("top-secret", secret)
        # 恢复默认，避免影响其他用例
        self.client.post("/api/cloud-docs", json={"feishu": {
            "enabled": False, "app_id": "", "app_secret": "", "folder_token": ""}})


if __name__ == "__main__":
    unittest.main()
