"""第 15 版导航与功能合并（IA1–IA7）的回归测试。

验收口径来自 `docs/需求文档/已完成/产品路线图/15-项目优化建议-第15版-导航与功能合并.md`：

- 顶部导航只剩 实验 / 项目 / 服务器 三项，账号相关入口收进头像菜单；
- 好友从顶部文字项改为图标按钮，`hide_friends` 仍然生效；
- `/home`、`/terminal` 302 到合并后的落点，旧 URL 不删；
- 日历 / 知识库成为实验的视图（`/?view=calendar`、`/?view=knowledge`），独立 URL 保持 200；
- 管理员「运营」只出现在账号菜单里，不再占顶部一项。
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
from core import auth, db  # noqa: E402

U_MEMBER = 9711
U_ADMIN = 9712
U_LOGIN = 9713


class NavigationIATest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name, role in ((U_MEMBER, "ia_member", "member"),
                                (U_ADMIN, "ia_admin", "admin")):
            db.ex("DELETE FROM users WHERE id=?", (uid,))
            db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
                  " VALUES(?,?,?,?,?)", (uid, name, "x", role, db.now()))

    def _get(self, path, uid=U_MEMBER):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        return self.client.get(path)

    def _nav_links(self, html):
        m = re.search(r'<nav class="nav-links"[^>]*>(.*?)</nav>', html, re.S)
        self.assertIsNotNone(m, "找不到顶部导航区")
        return re.findall(r'<a\s[^>]*href="([^"]+)"', m.group(1))

    def test_top_nav_entries(self):
        r = self._get("/")
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        # 4 项：实验 / 项目 / 服务器 / 介绍（介绍页按用户反馈保留）
        self.assertEqual(self._nav_links(html), ["/", "/projects", "/hosts", "/home"])

    def test_old_entries_no_longer_sit_in_top_nav(self):
        html = self._get("/").get_data(as_text=True)
        nav = re.search(r'<nav class="nav-links"[^>]*>(.*?)</nav>', html, re.S).group(1)
        for path in ("/terminal", "/calendar", "/knowledge",
                     "/profile", "/settings", "/friends"):
            self.assertNotIn('href="%s"' % path, nav, path)

    def test_account_menu_holds_personal_entries(self):
        html = self._get("/").get_data(as_text=True)
        self.assertIn('id="account-btn"', html)
        self.assertIn('aria-haspopup="menu"', html)
        menu = re.search(r'<div class="account-menu".*?</div>\s*</div>', html, re.S)
        self.assertIsNotNone(menu)
        for path in ("/profile", "/settings", "/security", "/trash"):
            self.assertIn('href="%s"' % path, menu.group(0), path)
        # 普通用户没有运营入口
        self.assertNotIn('href="/admin"', menu.group(0))

    def test_admin_entry_lives_in_account_menu(self):
        r = self._get("/", uid=U_ADMIN)
        html = r.get_data(as_text=True)
        self.assertEqual(self._nav_links(html), ["/", "/projects", "/hosts", "/home"])
        menu = re.search(r'<div class="account-menu".*?</div>\s*</div>', html, re.S).group(0)
        self.assertIn('href="/admin"', menu)

    def test_friends_is_icon_button_with_unread_badge(self):
        html = self._get("/").get_data(as_text=True)
        self.assertIn('id="nav-friends-btn"', html)
        self.assertIn('id="nav-dm-badge"', html)
        self.assertIn('href="/friends"', html)

    def test_account_pages_highlight_avatar_not_top_nav(self):
        for path in ("/profile", "/settings", "/security", "/trash"):
            html = self._get(path).get_data(as_text=True)
            nav = re.search(r'<nav class="nav-links"[^>]*>(.*?)</nav>', html, re.S).group(1)
            self.assertNotIn('class="on"', nav, path)
            self.assertIn("nav-profile-btn on", html, path)

    def test_hide_friends_hides_nav_icon_and_pod_button(self):
        db.save_profile(U_MEMBER, {"hide_friends": True})
        try:
            html = self._get("/").get_data(as_text=True)
            self.assertNotIn('id="nav-friends-btn"', html)
            pod = re.search(r'<button[^>]*id="pod-friends"[^>]*>', html)
            self.assertIsNotNone(pod)
            self.assertIn("display:none", pod.group(0))
        finally:
            db.save_profile(U_MEMBER, {})

    def test_login_lands_on_experiment_workbench(self):
        db.ex("DELETE FROM users WHERE id=?", (U_LOGIN,))
        db.ex("INSERT INTO users(id,username,password_hash,role,created_at)"
              " VALUES(?,?,?,?,?)",
              (U_LOGIN, "ia_login", auth.hash_password("secret123"), "member", db.now()))
        with self.client.session_transaction() as sess:
            sess.clear()
        r = self.client.post("/login", data={"mode": "login",
                                             "username": "ia_login",
                                             "password": "secret123"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/"))

    def test_login_next_param_still_wins(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        r = self.client.post("/login?next=/projects", data={"mode": "login",
                                                           "username": "ia_login",
                                                           "password": "secret123"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/projects"))

    def test_terminal_old_url_redirects(self):
        # 介绍页保留：/home 仍是 200 的介绍页
        intro = self._get("/home")
        self.assertEqual(intro.status_code, 200)
        self.assertIn("进入实验台", intro.get_data(as_text=True))
        r = self._get("/terminal")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/hosts"))

    def test_calendar_view_on_index_and_standalone(self):
        r = self._get("/?view=calendar")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b'id="cal-grid"', r.data)
        self.assertIn(b'id="cal-boot"', r.data)
        self.assertIn(b'class="view-tab on"', r.data)
        self.assertEqual(self._get("/calendar").status_code, 200)

    def test_knowledge_view_on_index_and_standalone(self):
        r = self._get("/?view=knowledge")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b'id="kn-results"', r.data)
        self.assertEqual(self._get("/knowledge").status_code, 200)

    def test_account_pages_still_render(self):
        for path in ("/profile", "/settings", "/security", "/trash"):
            self.assertEqual(self._get(path).status_code, 200, path)

    def test_hosts_page_has_terminal_and_observe_entries(self):
        db.ex("DELETE FROM hosts WHERE name IN ('ia-test-ssh', 'ia-test-ssh-2')")
        hid = db.ex("INSERT INTO hosts(user_id,name,host,port,username,auth_type,password,"
                    "workdir,python_bin,gpu,kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (U_MEMBER, "ia-test-ssh", "127.0.0.1", 2222, "u", "password", "p",
                     "/tmp", "python3", 0, "ssh", db.now()))
        hid2 = db.ex("INSERT INTO hosts(user_id,name,host,port,username,auth_type,password,"
                     "workdir,python_bin,gpu,kind,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                     (U_MEMBER, "ia-test-ssh-2", "127.0.0.2", 2223, "u2", "password", "p",
                      "/tmp", "python3", 0, "ssh", db.now()))
        try:
            html = self._get("/hosts").get_data(as_text=True)
            self.assertIn('href="/terminal/%s"' % hid, html)
            self.assertIn('href="/terminal/%s/observe"' % hid, html)

            # 终端页顶栏高亮「服务器」、不再有「换服务器」按钮，点左侧主机名展开下拉直接切换
            term = self._get("/terminal/%s" % hid)
            self.assertEqual(term.status_code, 200)
            thtml = term.get_data(as_text=True)
            self.assertIn('data-page="hosts"', thtml)
            self.assertNotIn('data-i18n="terminal.switchHost"', thtml)
            self.assertNotIn('<a class="btn" href="/hosts"', thtml)
            self.assertIn('id="host-switch-btn"', thtml)
            self.assertIn('aria-haspopup="menu"', thtml)
            self.assertIn('id="host-menu"', thtml)
            self.assertIn('href="/terminal/%s"' % hid2, thtml)
            # 左上角只显示服务器名称，不再附带 用户名@地址:端口；下拉里仍保留地址便于区分
            trigger = re.search(r'<button[^>]*id="host-switch-btn".*?</button>', thtml, re.S).group(0)
            self.assertIn('ia-test-ssh', trigger)
            self.assertNotIn('u@127.0.0.1', trigger)
            self.assertNotIn('class="addr"', trigger)
            self.assertIn('u2@127.0.0.2:2223', thtml)
            self.assertNotIn('<footer class="foot">', thtml)

            # 只读观察页切换服务器时保持只读模式
            obs = self._get("/terminal/%s/observe" % hid)
            self.assertEqual(obs.status_code, 200)
            ohtml = obs.get_data(as_text=True)
            self.assertIn('href="/terminal/%s/observe"' % hid2, ohtml)
        finally:
            db.ex("DELETE FROM hosts WHERE name IN ('ia-test-ssh', 'ia-test-ssh-2')")
        # 不存在的主机回服务器页
        r = self._get("/terminal/999999")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/hosts"))


if __name__ == "__main__":
    unittest.main()
