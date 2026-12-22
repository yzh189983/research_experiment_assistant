"""第二十二版 J2：错误分析台路由。

输入源：该实验已登记的 CSV / JSONL 产物（SFTP / 本机流式读取，单文件 ≤32MB），
或直接上传 CSV / JSONL（限制后缀与大小、绝不执行内容）。只做只读分析 + 人工
标签 / 备注 / 状态；不改原产物与已建 review；权限沿用实验 owner/editor/viewer。
"""
import json
import os
import posixpath
from flask import Blueprint, Response, abort, g, jsonify, request

import config
from core import crypto, db
from core.analysis import errors as errors_mod
from core.execution import backend
from web.deps import _csv_response, _fail, own_exp_or_404

bp = Blueprint("error_analysis", __name__)


def _json_field(raw, default):
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        raise ValueError("提交的 JSON 字段格式不正确")


def _review_or_404(rid, action="read"):
    review = db.get_error_review(rid)
    if not review:
        abort(404)
    exp = db.get_experiment(int(review.get("experiment_id") or 0))
    if not exp:
        abort(404)
    if not db.role_allows(db.experiment_role(exp), action):
        abort(403)
    return review, exp


def _read_artifact(exp, art):
    """从本机 / SSH 读产物内容（限大小、拒绝越权路径、SFTP 失败给可读提示）。"""
    if int(art.get("experiment_id") or 0) != int(exp["id"]):
        raise ValueError("产物不属于这个实验")
    name = str(art.get("name") or art.get("path") or "")
    low = name.lower()
    if not low.endswith((".csv", ".jsonl", ".ndjson")):
        raise ValueError("只能选择 CSV / JSONL 产物（当前：%s）" % name)
    if int(art.get("size") or 0) > errors_mod.MAX_BYTES:
        raise ValueError("产物超过 %dMB 上限，请下载后抽样再上传"
                         % (errors_mod.MAX_BYTES // (1024 * 1024)))
    rel = str(art.get("path") or "").replace("\\", "/")
    if not rel or rel.startswith("/") or any(seg == ".." for seg in rel.split("/")):
        raise ValueError("产物路径不合法，拒绝读取")
    run = db.q1("SELECT * FROM runs WHERE id=?", (int(art.get("run_id") or 0),))
    if not run or int(run.get("experiment_id") or 0) != int(exp["id"]):
        raise ValueError("找不到产物所属的运行记录")
    remote_dir = str(run.get("remote_dir") or "")
    if not remote_dir:
        raise ValueError("产物所属运行没有远端 / 本机目录，无法读取")
    host = db.get_host(run.get("host_id"), include_secrets=True,
                       uid=exp.get("user_id"))
    if not host:
        raise ValueError("运行所在主机已删除，无法读取产物")
    is_local = db.is_local_host(host)
    if is_local:
        base = config.resolve_path(remote_dir)
    else:
        base = remote_dir
    remote = posixpath.normpath(posixpath.join(base.rstrip("/"), rel))
    if not (remote == base or remote.startswith(base.rstrip("/") + "/")):
        raise ValueError("产物路径越出运行目录，拒绝读取")
    try:
        client = backend.connect(host, timeout=20)
        sftp = client.open_sftp()
        try:
            if is_local:
                full = os.path.realpath(remote)
                root = os.path.realpath(base)
                if not (full == root or full.startswith(root + os.sep)):
                    raise ValueError("产物路径越出运行目录，拒绝读取")
            try:
                st = sftp.stat(remote)
                size = int(getattr(st, "st_size", 0) or 0)
            except Exception:
                size = 0
            if size and size > errors_mod.MAX_BYTES:
                raise ValueError("产物超过 %dMB 上限，请下载后抽样再上传"
                                 % (errors_mod.MAX_BYTES // (1024 * 1024)))
            fh = sftp.open(remote, "rb")
            try:
                data = fh.read(errors_mod.MAX_BYTES + 1)
            finally:
                try:
                    fh.close()
                except Exception:
                    pass
        finally:
            try:
                sftp.close()
            except Exception:
                pass
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("读取产物失败：%s" % crypto.redact(str(exc))[:200])
    if len(data) > errors_mod.MAX_BYTES:
        raise ValueError("产物超过 %dMB 上限，请下载后抽样再上传"
                         % (errors_mod.MAX_BYTES // (1024 * 1024)))
    return data, name


def _payload(eid, exp, require_columns=True):
    """解析创建 / 预览请求：multipart 上传或 JSON（artifact_id / 内联文本）。"""
    src = {"artifact_id": 0, "source_name": "", "source_kind": "upload",
           "source_path": "", "run_id": 0, "data": None, "format": ""}
    if request.files:
        f = request.files.get("file")
        if f is None:
            raise ValueError("请选择要上传的 CSV / JSONL 文件")
        name = f.filename or "upload.csv"
        errors_mod._check_filename(name)
        raw = f.read(errors_mod.MAX_BYTES + 1)
        if len(raw) > errors_mod.MAX_BYTES:
            raise ValueError("文件超过 %dMB 上限，请抽稀后上传或下载后本地筛选"
                             % (errors_mod.MAX_BYTES // (1024 * 1024)))
        columns = _json_field(request.form.get("columns"), {})
        filter_cfg = _json_field(request.form.get("filter"), None)
        src.update({"data": raw, "source_name": name, "source_kind": "upload",
                    "source_path": "upload:" + name, "format": "upload"})
        return src, columns, filter_cfg

    d = request.get_json(silent=True) or {}
    columns = d.get("columns")
    filter_cfg = d.get("filter")
    if require_columns and not isinstance(columns, dict):
        raise ValueError("请显式选择列映射（columns：sample_id / text / label / prediction / score）")
    if not isinstance(columns, dict):
        columns = {}
    if d.get("artifact_id"):
        aid = int(d.get("artifact_id") or 0)
        art = db.get_artifact(aid, uid=g._auth_user["id"])
        if not art or int(art.get("experiment_id") or 0) != int(eid):
            raise ValueError("产物不存在，或不属于这个实验")
        data, name = _read_artifact(exp, art)
        src.update({"artifact_id": aid, "source_name": name,
                    "source_kind": "artifact",
                    "source_path": str(art.get("path") or ""),
                    "run_id": int(art.get("run_id") or 0),
                    "data": data, "format": "artifact"})
        return src, columns, filter_cfg
    filename = str(d.get("filename") or d.get("source_name") or "upload.csv")
    text = d.get("content") if d.get("content") is not None else d.get("text")
    if text is None:
        raise ValueError("请选择已登记的产物，或上传 / 提供 CSV / JSONL 文件内容")
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    src.update({"data": data, "source_name": filename, "source_kind": "upload",
                "source_path": "upload:" + filename, "run_id": int(d.get("run_id") or 0),
                "format": "upload"})
    return src, columns, filter_cfg


@bp.get("/api/experiments/<int:eid>/error-reviews")
def api_error_reviews(eid):
    own_exp_or_404(eid, "read")
    items = db.list_error_reviews(eid)
    for it in items:
        it["stats"] = db.error_review_stats(it["id"])
    return jsonify({"items": items, "tags": db.error_review_tags(eid),
                    "limits": {"max_bytes": errors_mod.MAX_BYTES,
                               "max_rows": errors_mod.MAX_ROWS,
                               "sample": errors_mod.DEFAULT_SAMPLE},
                    "status_labels": errors_mod.STATUS_LABELS})


@bp.post("/api/experiments/<int:eid>/error-reviews")
def api_error_review_create(eid):
    exp = own_exp_or_404(eid, "write")
    try:
        src, columns, filter_cfg = _payload(eid, exp)
        parsed = errors_mod.parse_bytes(src["data"], src["source_name"])
        mapping = errors_mod.normalize_mapping(columns, parsed["columns"])
        cases, filt = errors_mod.build_cases(parsed["rows"], mapping, filter_cfg)
        total, wrong = errors_mod._filter_counts(cases, filt)
        rid = db.create_error_review(
            eid, exp.get("project_id") or 0, src["run_id"], src["artifact_id"],
            src["source_name"], src["source_kind"], src["source_path"],
            mapping, total, wrong, cases, filter_cfg=filt,
            uid=g._auth_user["id"])
    except ValueError as exc:
        return _fail(str(exc), 400)
    if not rid:
        return _fail("创建错误分析失败", 500)
    db.add_audit(eid, "error", "创建错误分析",
                 {"review_id": int(rid), "source_name": src["source_name"],
                  "source_kind": src["source_kind"], "run_id": src["run_id"],
                  "artifact_id": src["artifact_id"], "columns": mapping,
                  "filter": filt, "total": total, "wrong": wrong},
                 decision="样本级错误分析", run_id=src["run_id"] or None)
    review = db.get_error_review(rid)
    return jsonify({"ok": True, "review": review,
                    "stats": db.error_review_stats(rid),
                    "tags": db.error_review_tags(eid)})


@bp.post("/api/experiments/<int:eid>/error-reviews/preview")
def api_error_review_preview(eid):
    """上传 / 选产物后先列列名与样例，让用户显式选列映射（不猜列、不落库）。"""
    exp = own_exp_or_404(eid, "write")
    try:
        src, _columns, _filter = _payload(eid, exp, require_columns=False)
        parsed = errors_mod.parse_bytes(src["data"], src["source_name"])
    except ValueError as exc:
        return _fail(str(exc), 400)
    sample = []
    for row in parsed["rows"][:5]:
        sample.append({c: (str(row.get(c)) if row.get(c) is not None else "")[:120]
                       for c in parsed["columns"]})
    return jsonify({"ok": True, "columns": parsed["columns"],
                    "sample": sample, "format": parsed["format"],
                    "total": len(parsed["rows"]),
                    "source_name": src["source_name"],
                    "source_kind": src["source_kind"]})


@bp.get("/api/error-cases/<int:cid>")
def api_error_case_get(cid):
    case = db.get_error_case(cid)
    if not case:
        return _fail("样本不存在", 404)
    review, exp = _review_or_404(int(case.get("review_id") or 0), "read")
    return jsonify({"ok": True, "case": case, "review": review,
                    "stats": db.error_review_stats(review["id"])})


@bp.get("/api/error-reviews/<int:rid>")
def api_error_review_get(rid):
    review, exp = _review_or_404(rid, "read")
    return jsonify({"ok": True, "review": review,
                    "stats": db.error_review_stats(rid),
                    "tags": db.error_review_tags(exp["id"]),
                    "status_labels": errors_mod.STATUS_LABELS})


@bp.get("/api/error-reviews/<int:rid>/cases")
def api_error_review_cases(rid):
    _review_or_404(rid, "read")
    page = errors_mod.list_case_page(
        rid,
        filter_key=request.args.get("filter") or "all",
        sample=request.args.get("sample", errors_mod.DEFAULT_SAMPLE),
        page=request.args.get("page", 1),
        seed=request.args.get("seed") or None,
        tag=request.args.get("tag") or "",
        status=request.args.get("status") or "",
        offset=request.args.get("offset"))
    if not page:
        return _fail("review 不存在", 404)
    return jsonify({"ok": True, **page})


@bp.patch("/api/error-reviews/<int:rid>/cases/<int:cid>")
@bp.post("/api/error-reviews/<int:rid>/cases/<int:cid>")
def api_error_case_update(rid, cid):
    _review_or_404(rid, "write")
    case = db.get_error_case(cid)
    if not case or int(case.get("review_id") or 0) != int(rid):
        return _fail("样本不存在", 404)
    d = request.get_json(silent=True) or {}
    try:
        tags = d.get("tags") if "tags" in d else None
        if isinstance(tags, str):
            tags = [x.strip() for x in tags.replace("，", ",").split(",") if x.strip()]
        if tags is not None and not isinstance(tags, list):
            return _fail("tags 必须是数组", 400)
        changed = db.update_error_case(
            cid, tags=tags, note=d.get("note") if "note" in d else None,
            status=d.get("status") if "status" in d else None)
    except ValueError as exc:
        return _fail(str(exc), 400)
    if not changed:
        return _fail("没有可更新的字段（tags / note / status）", 400)
    return jsonify({"ok": True, "case": db.get_error_case(cid),
                    "stats": db.error_review_stats(rid)})


@bp.post("/api/error-reviews/<int:rid>/batch")
def api_error_cases_batch(rid):
    _review_or_404(rid, "write")
    d = request.get_json(silent=True) or {}
    ids = d.get("ids") or d.get("case_ids") or []
    if not isinstance(ids, list) or not ids:
        return _fail("请至少选一条样本", 400)
    add = d.get("add_tags") or d.get("tags") or []
    if isinstance(add, str):
        add = [x.strip() for x in add.replace("，", ",").split(",") if x.strip()]
    rem = d.get("remove_tags") or []
    if isinstance(rem, str):
        rem = [x.strip() for x in rem.replace("，", ",").split(",") if x.strip()]
    try:
        changed = db.batch_update_error_cases(
            rid, ids, add_tags=add, remove_tags=rem,
            status=d.get("status") if d.get("status") else None,
            note=d.get("note") if "note" in d else None)
    except ValueError as exc:
        return _fail(str(exc), 400)
    return jsonify({"ok": True, "changed": int(changed),
                    "stats": db.error_review_stats(rid)})


@bp.post("/api/error-reviews/<int:rid>/attach")
def api_error_review_attach(rid):
    review, exp = _review_or_404(rid, "write")
    d = request.get_json(silent=True) or {}
    fields = {}
    for key in ("attach_report", "attach_paper_kit"):
        if key in d:
            fields[key] = 1 if d.get(key) else 0
    if not fields:
        return _fail("请指定 attach_report 或 attach_paper_kit", 400)
    db.update_error_review(rid, uid=g._auth_user["id"], **fields)
    db.add_audit(exp["id"], "error", "更新错误分析附件选项",
                 {"review_id": int(rid), **{k: bool(v) for k, v in fields.items()}},
                 decision="勾选附到报告 / 论文素材包")
    return jsonify({"ok": True, "review": db.get_error_review(rid)})


@bp.delete("/api/error-reviews/<int:rid>")
def api_error_review_delete(rid):
    review, exp = _review_or_404(rid, "write")
    db.delete_error_review(rid)
    db.add_audit(exp["id"], "error", "删除错误分析",
                 {"review_id": int(rid), "source_name": review.get("source_name")},
                 decision="删除 review（不影响实验与原产物）")
    return jsonify({"ok": True})


@bp.get("/api/experiments/<int:eid>/error-reviews/compare")
def api_error_reviews_compare(eid):
    own_exp_or_404(eid, "read")
    try:
        left = int(request.args.get("left") or 0)
        right = int(request.args.get("right") or 0)
    except (TypeError, ValueError):
        left = right = 0
    if not left or not right:
        return _fail("请选择两个 review 进行对比", 400)
    if left == right:
        return _fail("请选择两个不同的 review", 400)
    res = errors_mod.compare_reviews(left, right, experiment_id=eid)
    if not res.get("ok"):
        return _fail(res.get("error") or "无法对比", 400)
    return jsonify(res)


@bp.get("/api/error-reviews/<int:rid>/export.md")
def api_error_review_export_md(rid):
    review, exp = _review_or_404(rid, "read")
    body = errors_mod.markdown(review)
    db.add_audit(exp["id"], "error", "导出错误分析",
                 {"review_id": int(rid), "format": "md"}, decision="已导出")
    resp = Response(body, mimetype="text/markdown; charset=utf-8")
    resp.headers["Content-Disposition"] = (
        "attachment; filename*=UTF-8''error-review-%s.md" % rid)
    return resp


@bp.get("/api/error-reviews/<int:rid>/export.csv")
def api_error_review_export_csv(rid):
    review, exp = _review_or_404(rid, "read")
    header, rows = errors_mod.csv_rows(review)
    db.add_audit(exp["id"], "error", "导出错误分析",
                 {"review_id": int(rid), "format": "csv"}, decision="已导出")
    return _csv_response(header, rows, "error-review-%s.csv" % rid)
