"""第二十二版 J2：错误分析台（预测文件 → 样本级错误分析）。

覆盖：
- 上传 100 行 CSV（20 行错误）生成 review：total=100、wrong=20；抽样含对错样本；
  按错误筛选只出错误样本；
- 打标签 / 备注 / 状态刷新一致；viewer 只读；
- 跨 review 按 sample_id 对齐四类计数之和 = 并集大小；缺 sample_id / 重复 id 明确报错；
- 坏 CSV、不存在的产物、超大文件、非法列映射、越权列全部可读错误且不改动已建 review；
- 文件来源支持已登记产物（本机读取）与上传；导出 Markdown / CSV 带抽样规则与来源；
- 勾选后才进实验报告「错误分析」与论文素材包；未勾选时输出不变。
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests._env import bootstrap_test_env  # noqa: E402

bootstrap_test_env()

import app as app_module  # noqa: E402
import config  # noqa: E402
from core import db, report  # noqa: E402
from core.analysis import errors as errors_mod, paper_kit  # noqa: E402

UID, PID, EID = 885001, 885002, 885003
VIEWER = 885004


def make_csv(n=100, wrong=20, variant="A"):
    lines = ["id,text,label,prediction,score"]
    for i in range(n):
        if variant == "A":
            is_wrong = i < wrong
        elif variant == "B":
            # 0-9 两次都错；10-19 A 错 B 对（修好）；20-29 A 对 B 错（新坏）
            is_wrong = i < 10 or (20 <= i < 30)
        else:
            is_wrong = False
        label = "cat"
        pred = "dog" if is_wrong else "cat"
        lines.append("s%03d,text for sample %d,%s,%s,%.3f" % (i, i, label, pred,
                                                            0.1 + (i % 10) * 0.05))
    return "\n".join(lines) + "\n"


COLUMNS = {"sample_id": "id", "text": "text", "label": "label",
           "prediction": "prediction", "score": "score"}


class ErrorAnalysisTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        for uid, name in ((UID, "ea_owner"), (VIEWER, "ea_viewer")):
            db.ex("INSERT OR REPLACE INTO users(id,username,password_hash,role,created_at) "
                  "VALUES(?,?,?,?,?)", (uid, name, "x", "member", db.now()))
        db.ex("DELETE FROM projects WHERE id=?", (PID,))
        db.ex("INSERT INTO projects(id,owner_id,name,description,created_at) "
              "VALUES(?,?,?,?,?)", (PID, UID, "J2 测试项目", "", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, UID, "owner", db.now()))
        db.ex("INSERT OR REPLACE INTO project_members(project_id,user_id,role,created_at) "
              "VALUES(?,?,?,?)", (PID, VIEWER, "viewer", db.now()))
        cls.host_id = db.ensure_local_host(UID)
        db.ex("DELETE FROM experiments WHERE id=?", (EID,))
        db.ex("INSERT INTO experiments(id,user_id,project_id,title,innovation,status,"
              "exec_target,default_host_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
              (EID, UID, PID, "J2 测试实验", "x" * 20, "done", "local",
               cls.host_id, db.now()))
        with cls.client.session_transaction() as sess:
            sess["uid"] = UID
            sess["_csrf"] = "test-csrf"
        cls.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def setUp(self):
        self._ctx = config.as_user(UID)
        self._ctx.__enter__()
        self._login(UID)
        for t in ("error_cases", "error_reviews", "artifacts", "events", "audit_log"):
            if t in ("error_cases",):
                db.ex("DELETE FROM error_cases")
                continue
            if t == "error_reviews":
                db.ex("DELETE FROM error_reviews")
                continue
            db.ex("DELETE FROM %s WHERE experiment_id=?" % t, (EID,))
        db.ex("DELETE FROM runs WHERE experiment_id=?", (EID,))

    def tearDown(self):
        self._ctx.__exit__(None, None, None)

    def _login(self, uid):
        with self.client.session_transaction() as sess:
            sess["uid"] = uid
            sess["_csrf"] = "test-csrf"
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = "test-csrf"

    def _create(self, content=None, columns=None, filter_cfg=None,
                filename="pred.csv"):
        body = {"filename": filename, "content": content if content is not None
                else make_csv(), "columns": columns if columns is not None else COLUMNS}
        if filter_cfg is not None:
            body["filter"] = filter_cfg
        return self.client.post("/api/experiments/%s/error-reviews" % EID, json=body)

    def _cases(self, rid, **params):
        q = "&".join("%s=%s" % (k, v) for k, v in params.items())
        r = self.client.get("/api/error-reviews/%s/cases?%s" % (rid, q))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def test_upload_100_rows_and_sampling(self):
        r = self._create()
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        rv = data["review"]
        self.assertEqual(rv["total"], 100)
        self.assertEqual(rv["wrong"], 20)
        rid = rv["id"]
        # 抽样页面含错误与正确样本（sample=100 覆盖全部；默认 sample=50）
        page = self._cases(rid, filter="all", sample=100, seed="t")
        self.assertEqual(len(page["cases"]), 100)
        self.assertEqual(page["total"], 100)
        self.assertEqual(page["wrong"], 20)
        wrong_flags = {c["is_wrong"] for c in page["cases"]}
        self.assertEqual(wrong_flags, {True, False})
        self.assertIn("text for sample 0", page["cases"][0]["text"])
        # 按错误筛选只出错误样本
        only = self._cases(rid, filter="wrong", sample=100, seed="t")
        self.assertEqual(len(only["cases"]), 20)
        self.assertTrue(all(c["is_wrong"] for c in only["cases"]))
        self.assertTrue(all(c["label"] != c["prediction"] for c in only["cases"]))
        # 默认随机抽样 50 条（服务端抽样）
        default = self._cases(rid, filter="all")
        self.assertEqual(len(default["cases"]), 50)
        # 分页 / 换种子仍只拿当前页
        p1 = self._cases(rid, filter="all", sample=10, page=1, seed="x")
        p2 = self._cases(rid, filter="all", sample=10, page=2, seed="x")
        self.assertEqual(len(p1["cases"]), 10)
        self.assertEqual(len(p2["cases"]), 10)
        self.assertNotEqual([c["id"] for c in p1["cases"]],
                            [c["id"] for c in p2["cases"]])

    def test_tags_notes_status_and_viewer_readonly(self):
        r = self._create()
        rid = r.get_json()["review"]["id"]
        wrong = self._cases(rid, filter="wrong", sample=100, seed="t")["cases"]
        ids = [c["id"] for c in wrong[:3]]
        # 给 3 条打标签、1 条写备注
        r = self.client.patch("/api/error-reviews/%s/cases/%s" % (rid, ids[0]),
                              json={"tags": ["OCR 错误", "长文本"], "note": "字体太小"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["case"]["tags"], ["OCR 错误", "长文本"])
        r = self.client.patch("/api/error-reviews/%s/cases/%s" % (rid, ids[1]),
                              json={"tags": ["OCR 错误"], "status": "reviewed"})
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/api/error-reviews/%s/cases/%s" % (rid, ids[2]),
                             json={"tags": "OCR 错误"})
        self.assertEqual(r.status_code, 200)
        # 刷新后列表与统计一致
        page = self._cases(rid, filter="wrong", sample=100, seed="t")
        self.assertEqual(len(page["cases"]), 20)
        by_id = {c["id"]: c for c in page["cases"]}
        self.assertIn("长文本", by_id[ids[0]]["tags"])
        self.assertEqual(by_id[ids[0]]["note"], "字体太小")
        self.assertEqual(by_id[ids[1]]["status"], "reviewed")
        stats = page["stats"]
        self.assertEqual(stats["status"]["reviewed"], 1)
        self.assertEqual(stats["status"]["new"], 99)
        tag_counts = {x["tag"]: x["n"] for x in stats["tag_counts"]}
        self.assertEqual(tag_counts.get("OCR 错误"), 3)
        self.assertEqual(tag_counts.get("长文本"), 1)
        # 标签补全
        tags = self.client.get("/api/experiments/%s/error-reviews" % EID).get_json()["tags"]
        self.assertEqual({x["tag"] for x in tags}, {"OCR 错误", "长文本"})
        # 批量打标签 / 标记
        r = self.client.post("/api/error-reviews/%s/batch" % rid, json={
            "ids": ids, "add_tags": ["批量标签"], "status": "reviewed"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["changed"], 3)
        self.assertEqual(r.get_json()["stats"]["status"]["reviewed"], 3)
        self.assertEqual({x["tag"]: x["n"] for x in r.get_json()["stats"]["tag_counts"]}
                         .get("批量标签"), 3)
        # viewer 只读：能读不能改、不能删、不能创建
        self._login(VIEWER)
        self.assertEqual(self.client.get("/api/error-reviews/%s" % rid).status_code, 200)
        self.assertEqual(self._cases(rid, filter="wrong").get("cases") is not None, True)
        self.assertEqual(self.client.patch(
            "/api/error-reviews/%s/cases/%s" % (rid, ids[0]),
            json={"note": "viewer 改"}).status_code, 403)
        self.assertEqual(self.client.post(
            "/api/error-reviews/%s/batch" % rid,
            json={"ids": ids, "status": "fixed"}).status_code, 403)
        self.assertEqual(self.client.post(
            "/api/experiments/%s/error-reviews" % EID,
            json={"filename": "pred.csv", "content": make_csv(),
                  "columns": COLUMNS}).status_code, 403)
        self.assertEqual(self.client.delete("/api/error-reviews/%s" % rid).status_code, 403)
        self.assertEqual(self.client.post("/api/error-reviews/%s/attach" % rid,
                                          json={"attach_report": True}).status_code, 403)
        self._login(UID)
        self.assertEqual(db.get_error_case(ids[0])["note"], "字体太小")

    def test_compare_and_missing_sample_id(self):
        rid_a = self._create(make_csv(variant="A")).get_json()["review"]["id"]
        rid_b = self._create(make_csv(variant="B")).get_json()["review"]["id"]
        # 给 A 的修好样本、B 的新坏样本打标签
        a_wrong = self._cases(rid_a, filter="wrong", sample=100, seed="t")["cases"]
        fixed_ids = [c["id"] for c in a_wrong if 10 < c["row_no"] <= 20]
        self.assertEqual(len(fixed_ids), 10)
        self.client.post("/api/error-reviews/%s/batch" % rid_a,
                         json={"ids": fixed_ids, "add_tags": ["修好类"]})
        b_wrong = self._cases(rid_b, filter="wrong", sample=100, seed="t")["cases"]
        new_ids = [c["id"] for c in b_wrong if 20 < c["row_no"] <= 30]
        self.assertEqual(len(new_ids), 10)
        self.client.post("/api/error-reviews/%s/batch" % rid_b,
                         json={"ids": new_ids, "add_tags": ["新坏类"]})
        r = self.client.get("/api/experiments/%s/error-reviews/compare?left=%s&right=%s"
                            % (EID, rid_a, rid_b))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        data = r.get_json()
        counts = data["counts"]
        self.assertEqual(counts, {"both_wrong": 10, "fixed": 10,
                                  "new_wrong": 10, "both_right": 70})
        self.assertEqual(data["union"], 100)
        self.assertEqual(data["sum_counts"], data["union"])
        self.assertEqual(sum(counts.values()), data["union"])
        tags_fixed = {x["tag"]: x["n"] for x in data["tags"]["fixed"]}
        self.assertEqual(tags_fixed.get("修好类"), 10)
        tags_new = {x["tag"]: x["n"] for x in data["tags"]["new_wrong"]}
        self.assertEqual(tags_new.get("新坏类"), 10)
        self.assertTrue(data["samples"]["fixed"])
        self.assertTrue(data["samples"]["fixed"][0]["a"]["case_id"])
        # 缺少 sample_id 列 → 明确提示，不错配
        cols_no_id = dict(COLUMNS)
        cols_no_id["sample_id"] = ""
        rid_c = self._create(make_csv(), columns=cols_no_id).get_json()["review"]["id"]
        r = self.client.get("/api/experiments/%s/error-reviews/compare?left=%s&right=%s"
                            % (EID, rid_a, rid_c))
        self.assertEqual(r.status_code, 400)
        self.assertIn("sample_id", r.get_json()["error"])
        # sample_id 有重复 → 明确提示
        dup_csv = "id,label,prediction\ndup,cat,dog\ndup,dog,cat\n"
        dup_cols = {"sample_id": "id", "label": "label", "prediction": "prediction"}
        rid_d = self._create(dup_csv, columns=dup_cols).get_json()["review"]["id"]
        r = self.client.get("/api/experiments/%s/error-reviews/compare?left=%s&right=%s"
                            % (EID, rid_a, rid_d))
        self.assertEqual(r.status_code, 400)
        self.assertIn("重复", r.get_json()["error"])
        # 同一 review 不能对比自己；不存在的 review → 400
        self.assertEqual(self.client.get(
            "/api/experiments/%s/error-reviews/compare?left=%s&right=%s"
            % (EID, rid_a, rid_a)).status_code, 400)
        self.assertEqual(self.client.get(
            "/api/experiments/%s/error-reviews/compare?left=%s&right=999999"
            % (EID, rid_a)).status_code, 400)

    def test_invalid_inputs_do_not_change_existing_review(self):
        rid = self._create().get_json()["review"]["id"]
        before = len(db.error_review_cases(rid))
        n_before = len(db.list_error_reviews(EID))
        cases = [
            # 坏 JSONL
            ({"filename": "pred.jsonl", "content": "not json\n", "columns": COLUMNS}, 400),
            # 不支持的扩展名
            ({"filename": "pred.txt", "content": make_csv(), "columns": COLUMNS}, 400),
            ({"filename": "pred.csv", "content": "", "columns": COLUMNS}, 400),
            # 缺 label
            ({"filename": "pred.csv", "content": make_csv(),
              "columns": {"prediction": "prediction"}}, 400),
            # 缺 prediction 且缺 score
            ({"filename": "pred.csv", "content": make_csv(),
              "columns": {"label": "label"}}, 400),
            # 列不存在
            ({"filename": "pred.csv", "content": make_csv(),
              "columns": dict(COLUMNS, label="no_such_col")}, 400),
            # 不存在的产物
            ({"artifact_id": 999999, "columns": COLUMNS}, 400),
            # 没给列映射
            ({"filename": "pred.csv", "content": make_csv()}, 400),
            # 默认 wrong 筛选但没有 prediction 列 → 400
            ({"filename": "pred.csv", "content": make_csv(),
              "columns": {"label": "label", "score": "score"},
              "filter": {"mode": "wrong"}}, 400),
        ]
        for body, status in cases:
            r = self.client.post("/api/experiments/%s/error-reviews" % EID, json=body)
            self.assertEqual(r.status_code, status, (body, r.get_data(as_text=True)))
            err = r.get_json().get("error")
            self.assertTrue(err and isinstance(err, str))
        # 不存在 review 的读取 / 修改 / 删除
        self.assertEqual(self.client.get("/api/error-reviews/999999").status_code, 404)
        self.assertEqual(self.client.delete("/api/error-reviews/999999").status_code, 404)
        # 超大文件：限制大小并返回可读错误
        with mock.patch.object(errors_mod, "MAX_BYTES", 80):
            r = self.client.post("/api/experiments/%s/error-reviews" % EID, json={
                "filename": "pred.csv", "content": make_csv(), "columns": COLUMNS})
            self.assertEqual(r.status_code, 400)
            self.assertIn("上限", r.get_json()["error"])
        # 超过全局请求体上限：返回可读 JSON（不是 HTML 错误页）
        old_limit = app_module.app.config.get("MAX_CONTENT_LENGTH")
        app_module.app.config["MAX_CONTENT_LENGTH"] = 64
        try:
            r = self.client.post("/api/experiments/%s/error-reviews" % EID, json={
                "filename": "pred.csv", "content": make_csv(), "columns": COLUMNS})
            self.assertEqual(r.status_code, 413)
            self.assertIn("上限", r.get_json()["error"])
        finally:
            app_module.app.config["MAX_CONTENT_LENGTH"] = old_limit
        # 非法 filter
        r = self._create(filter_cfg={"mode": "threshold", "op": "<=", "value": "x"})
        self.assertEqual(r.status_code, 400)
        # 原 review / 原样本 / 原产物不受影响
        self.assertEqual(len(db.list_error_reviews(EID)), n_before)
        self.assertEqual(len(db.error_review_cases(rid)), before)
        self.assertEqual(db.get_error_review(rid)["total"], 100)
        # 预览只返回列名与样例，不落库
        r = self.client.post("/api/experiments/%s/error-reviews/preview" % EID, json={
            "filename": "pred.csv", "content": make_csv()})
        self.assertEqual(r.status_code, 200)
        pv = r.get_json()
        self.assertIn("prediction", pv["columns"])
        self.assertEqual(len(pv["sample"]), 5)
        self.assertEqual(len(db.list_error_reviews(EID)), n_before)
        # 删除 review：走 DELETE，不影响实验本身
        r = self.client.delete("/api/error-reviews/%s" % rid)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(db.get_error_review(rid))
        self.assertIsNotNone(db.get_experiment(EID))

    def test_artifact_source_and_exports_and_report_attach(self):
        # 已登记产物：本机运行目录下的 CSV
        run_id = db.create_run(EID, self.host_id, remote_dir="", local_dir="")
        db.update_run(run_id, status="finished", started_at=db.now() - 60,
                      finished_at=db.now())
        base = os.path.join(config.DATA_DIR, "local-runs", "u%d" % UID,
                            "exp%s_r%s" % (EID, run_id))
        os.makedirs(base, exist_ok=True)
        csv_path = os.path.join(base, "predictions.csv")
        with open(csv_path, "w", encoding="utf-8") as fh:
            fh.write(make_csv())
        db.update_run(run_id, remote_dir=base)
        aid = db.add_artifacts(EID, run_id, [{
            "path": "predictions.csv", "name": "predictions.csv",
            "size": os.path.getsize(csv_path), "kind": "data"}], uid=UID)
        art = db.list_artifacts(EID, run_id=run_id)[0]
        # 预览产物（无列映射）→ 返回列名
        r = self.client.post("/api/experiments/%s/error-reviews/preview" % EID,
                             json={"artifact_id": art["id"]})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertIn("prediction", r.get_json()["columns"])
        # 从产物创建 review
        r = self.client.post("/api/experiments/%s/error-reviews" % EID, json={
            "artifact_id": art["id"], "columns": COLUMNS, "filter": {"mode": "wrong"}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        rv = r.get_json()["review"]
        self.assertEqual(rv["source_kind"], "artifact")
        self.assertEqual(rv["source_name"], "predictions.csv")
        self.assertEqual(rv["source_path"], "predictions.csv")
        self.assertEqual(rv["run_id"], run_id)
        self.assertEqual(rv["artifact_id"], art["id"])
        self.assertEqual(rv["total"], 100)
        self.assertEqual(rv["wrong"], 20)
        rid = rv["id"]
        # 标签 + 导出 MD / CSV（带抽样规则与来源）
        cases = self._cases(rid, filter="wrong", sample=100, seed="t")["cases"]
        self.client.post("/api/error-reviews/%s/batch" % rid, json={
            "ids": [c["id"] for c in cases[:3]], "add_tags": ["边界样本"]})
        md = self.client.get("/api/error-reviews/%s/export.md" % rid).get_data(as_text=True)
        self.assertIn("# 错误分析", md)
        self.assertIn("predictions.csv", md)
        self.assertIn("来源 run：#%s" % run_id, md)
        self.assertIn("默认错误样本 = label != prediction", md)
        self.assertIn("边界样本", md)
        self.assertIn("抽样", md)
        csr = self.client.get("/api/error-reviews/%s/export.csv" % rid)
        self.assertEqual(csr.status_code, 200)
        text = csr.get_data(as_text=True)
        self.assertIn("sample_id", text)
        self.assertIn("边界样本", text)
        self.assertEqual(text.count("\n"), 100 + 1)   # 表头 + 100 行
        # 未勾选：报告与素材包不出现错误分析小节/文件
        self.assertNotIn("**错误分析**", report.markdown(report.build(EID)))
        _, files = paper_kit.build(EID)
        self.assertNotIn("sections/05_error_analysis.tex", files)
        self.assertNotIn("\\section{错误分析}", files["main.tex"].decode("utf-8"))
        # 勾选附到报告（不含素材包）
        r = self.client.post("/api/error-reviews/%s/attach" % rid,
                             json={"attach_report": True})
        self.assertEqual(r.status_code, 200)
        md_report = report.markdown(report.build(EID))
        self.assertIn("**错误分析**", md_report)
        self.assertIn("predictions.csv", md_report)
        self.assertIn("边界样本", md_report)
        _, files = paper_kit.build(EID)
        self.assertNotIn("sections/05_error_analysis.tex", files)
        # 勾选附到论文素材包
        r = self.client.post("/api/error-reviews/%s/attach" % rid,
                             json={"attach_paper_kit": True})
        self.assertEqual(r.status_code, 200)
        _, files = paper_kit.build(EID)
        self.assertIn("sections/05_error_analysis.tex", files)
        self.assertIn("\\section{错误分析}", files["main.tex"].decode("utf-8"))
        # 取消勾选后输出恢复
        self.client.post("/api/error-reviews/%s/attach" % rid,
                         json={"attach_report": False, "attach_paper_kit": False})
        self.assertNotIn("**错误分析**", report.markdown(report.build(EID)))
        _, files = paper_kit.build(EID)
        self.assertNotIn("sections/05_error_analysis.tex", files)
        # 删除 review 不影响原产物与实验
        self.client.delete("/api/error-reviews/%s" % rid)
        self.assertTrue(os.path.exists(csv_path))
        self.assertIsNotNone(db.get_artifact(art["id"], uid=UID))


if __name__ == "__main__":
    unittest.main()
