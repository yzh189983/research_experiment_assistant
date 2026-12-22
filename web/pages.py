"""页面路由：所有 `render_template` 的 GET/POST 页面（API 已按域拆到各模块）。

P3 拆分的最后一批。搬进蓝图后端点名会带前缀（`pages.home_page` 等），
所以 `app.py` 与模板里的 `url_for` 同步改成了 `url_for('pages.xxx')`；
模板文件路径本身不变。
"""
import json
import os
import re
import time
from datetime import date

from flask import (Blueprint, abort, g, redirect, render_template, request, send_from_directory,
                   session, url_for)

import config
from core import ai_eval, auth, db, kaka, llm, mail, report
from core import stats as stats_mod
from core import workspace
from core.integration import cloud_docs
from core.execution import remote_paths
from core.experiment_templates import BUILTIN_TEMPLATES
from core.social import (calendar_share, dm as social_dm, friends as social_friends,
                         resource_share as social_resources,
                         review as social_review, skills as social_skills)
from web.deps import (_PROFILE_FIELDS, _admin_overview_with_budget, _auth_clear_fail,
                      _auth_locked_for, _auth_record_fail, _boot_flags, _compare_ids,
                      _create_account, _host_activity_by_host, _month_range,
                      _normalize_email, _rate_key, _registration_enabled, _safe_next, _safe_url,
                      _share_pwd_state, _trash_keep_days, current_user_ok, log,
                      own_exp_or_404, own_project_or_404)

_SCHEME, _FORCE_HTTPS = _boot_flags()

EXPERIMENT_TEMPLATES = BUILTIN_TEMPLATES

bp = Blueprint("pages", __name__)


def _set_active(name):
    g.active_page = name


# 产品文档（docs/ 下的自包含单页 HTML）：工作台「使用指南」按钮打开。
# 只放行白名单文件，避免把整个 docs 目录（含配置样例）暴露出去。
_DOCS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs")
_DOCS_PAGES = {"使用指南.html", "项目介绍.html", "index.html"}


@bp.get("/docs/<path:name>")
def docs_page(name):
    """说明文档是静态单页，不依赖登录态，新人可以先读完再注册。"""
    if name not in _DOCS_PAGES:
        abort(404)
    return send_from_directory(_DOCS_DIR, name)


@bp.route("/login", methods=["GET", "POST"])
def login_page():
    if current_user_ok():
        return redirect(url_for("pages.index"))
    error, mode = "", (request.form.get("mode") or "login")
    if request.method == "POST":
        nxt = request.args.get("next") or request.form.get("next") or ""
        if mode == "register":
            if not _registration_enabled():
                error = "当前未开放注册，请联系管理员"
            else:
                username = request.form.get("username") or ""
                password = request.form.get("password") or ""
                if password != (request.form.get("confirm") or ""):
                    error = "两次输入的密码不一致"
                else:
                    uid, username, error = _create_account(
                        username, password, email=request.form.get("email") or "")
                    if not error:
                        auth.login_user(uid)
                        return redirect(_safe_next(nxt))
        else:
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            # T4：网页表单登录与 API 共用同一套失败计数
            fail_key = _rate_key("login", username.lower())
            locked = _auth_locked_for(fail_key)
            if locked:
                error = f"尝试次数过多，请 {locked} 秒后再试"
            else:
                user = db.get_user_by_name(username)
                if user and auth.verify_password(user, password):
                    _auth_clear_fail(fail_key)
                    if auth.totp_enabled(user):
                        # E9：密码对但开了两步验证 → 先挂起，跳到验证码页
                        session.clear()
                        session["pending_2fa"] = int(user["id"])
                        session["pending_2fa_next"] = _safe_next(nxt)
                        session["pending_2fa_remember"] = bool(request.form.get("remember"))
                        return redirect(url_for("pages.login_2fa"))
                    auth.login_user(user["id"], remember=bool(request.form.get("remember")))
                    return redirect(_safe_next(nxt))
                fails = _auth_record_fail(fail_key)
                if fails >= 3:
                    time.sleep(min(2 ** (fails - 3), 4))
                error = "用户名或密码错误"
    return render_template("auth/login.html", error=error, mode=mode,
                           next=request.args.get("next", ""),
                           can_register=_registration_enabled(),
                           password_reset_enabled=mail.is_enabled())


@bp.route("/login/2fa", methods=["GET", "POST"])
def login_2fa():
    """E9 两步验证第二步：密码已通过，这里只校验 6 位动态码。"""
    if current_user_ok():
        return redirect(url_for("pages.index"))
    pending = session.get("pending_2fa")
    if not pending:
        return redirect(url_for("pages.login_page"))
    user = db.get_user(pending)
    if not user or not auth.totp_enabled(user):
        session.pop("pending_2fa", None)
        return redirect(url_for("pages.login_page"))
    error = ""
    if request.method == "POST":
        code = (request.form.get("code") or "").strip()
        fail_key = _rate_key("2fa", str(user["id"]))
        locked = _auth_locked_for(fail_key)
        if locked:
            error = f"尝试次数过多，请 {locked} 秒后再试"
        elif auth.totp_verify(auth.totp_secret_of(user), code):
            _auth_clear_fail(fail_key)
            nxt = session.pop("pending_2fa_next", "") or "/"
            remember = bool(session.pop("pending_2fa_remember", False))
            session.pop("pending_2fa", None)
            auth.login_user(user["id"], remember=remember)
            return redirect(_safe_next(nxt))
        else:
            _auth_record_fail(fail_key)
            error = "验证码不正确，或已过期，请重新输入"
    return render_template("auth/twofa.html", error=error,
                           username=user.get("username") or "")


@bp.post("/logout")
def logout_page():
    auth.logout_user()
    return redirect(url_for("pages.login_page"))


@bp.route("/register", methods=["GET", "POST"])
def register_page():
    if current_user_ok():
        return redirect(url_for("pages.index"))
    if not _registration_enabled():
        return redirect(url_for("pages.login_page"))
    error = ""
    nxt = request.form.get("next") or request.args.get("next", "")
    if request.method == "POST":
        username = request.form.get("username") or ""
        password = request.form.get("password") or ""
        email = request.form.get("email") or ""
        if password != (request.form.get("confirm") or ""):
            error = "两次输入的密码不一致"
        else:
            uid, username, error = _create_account(username, password, email=email)
            if not error:
                auth.login_user(uid)
                return redirect(_safe_next(nxt))
    return render_template("auth/register.html", error=error, next=nxt,
                           password_reset_enabled=mail.is_enabled())


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password_page():
    if not mail.is_enabled():
        return redirect(url_for("pages.login_page"))
    error, sent = "", False
    if request.method == "POST":
        email = _normalize_email(request.form.get("email") or "") or ""
        user = db.get_user_by_email(email) if email else None
        if user:
            ttl = int(config.load_global_config()["auth"].get("password_reset_ttl_sec", 1800))
            token, _ = db.issue_password_reset_token(user["id"], ttl_sec=ttl)
            # 用配置的 scheme 构造绝对链接（本地 HTTPS 场景保证点开可用）
            base = request.host_url.rstrip("/")
            if _FORCE_HTTPS and base.startswith("http://"):
                base = "https://" + base[len("http://"):]
            reset_url = "%s%s" % (base, url_for("pages.reset_password_page", token=token))
            try:
                mail.send_password_reset(email, reset_url, ttl_minutes=max(1, ttl // 60))
            except mail.MailError as exc:
                error = "邮件发送失败：%s" % exc
            else:
                log.warning("password reset requested for uid=%s", user["id"])
        # 无论邮箱是否存在都显示同一句话，防止账号枚举
        sent = not error
    return render_template("auth/forgot_password.html", error=error, sent=sent)


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password_page(token):
    if not mail.is_enabled():
        return redirect(url_for("pages.login_page"))
    error = ""
    if request.method == "POST":
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm") or ""
        if password != confirm:
            error = "两次输入的密码不一致"
        elif not 6 <= len(password) <= 128:
            error = "密码长度需为 6-128 位"
        else:
            uid = db.consume_password_reset_token(token)
            if not uid:
                error = "链接无效或已过期，请重新申请"
            else:
                db.update_user(uid, password_hash=auth.hash_password(password),
                               api_token_hash="", token_salt="")
                log.warning("password reset succeeded for uid=%s", uid)
                return redirect(url_for("pages.login_page"))
    return render_template("auth/reset_password.html", error=error, token=token)


@bp.route("/home")
@auth.login_required
def home_page():
    """IA1：工作台并入 `/`，但介绍页按要求保留（用户 2026-12-08 反馈）。"""
    _set_active("home")
    return render_template("workspace/home.html")


# IA6 / IA7：日历与知识库是「实验」的两种视图，独立 URL 与 `/?view=` 共用同一批模板。
_EXP_VIEWS = ("list", "calendar", "knowledge")


def _calendar_context(month_arg):
    """日历视图的服务端首屏数据：当月计划 + 实验下拉候选。"""
    start, end, month = _month_range(month_arg)
    exps = [{"id": e["id"], "title": e["title"], "project_id": e["project_id"],
             "status": e["status"]}
            for e in db.list_experiments(limit=300)]
    boot = {"month": month, "start": start, "end": end,
            "today": date.today().isoformat(),
            "items": db.list_exp_plans(start, end),
            "stats": db.exp_plan_stats(start, end),
            "experiments": exps,
            "statuses": db.PLAN_STATUSES}
    return {"cal_boot": boot}


def _exp_list_filters(args):
    """R1：首页实验列表的筛选参数，页面首屏与「加载更多」共用同一口径。"""
    return {
        "search": (args.get("q") or "").strip(),
        "status": (args.get("status") or "").strip(),
        "project_id": args.get("project_id", type=int),
        # 复选框「归档」勾上 = 连归档一起看；默认只看未归档
        "archived": None if args.get("archived") == "1" else False,
        "include_archived_projects": False,
    }


@bp.route("/")
@auth.login_required
def index():
    _set_active("exp")
    view = (request.args.get("view") or "list").strip().lower()
    if view not in _EXP_VIEWS:
        view = "list"
    # R1：筛选与统计都走 SQL，首屏只取 20 条、只读列表需要的列
    filters = _exp_list_filters(request.args)
    filtered = any((filters["search"], filters["status"], filters["project_id"],
                    request.args.get("archived") == "1"))
    summary = db.experiment_home_summary(**filters)
    hero = summary if not filtered else db.experiment_home_summary()
    hosts = db.list_hosts()
    stats = {"exp": hero["total"], "busy": hero["busy"], "done": hero["done"],
             "hosts": len(hosts)}
    recent = db.recent_runs(8)
    failed_count = db.count_recent_failed_runs(days=7)
    page_size = 20
    exps = db.list_experiments(limit=page_size, offset=0, **filters)
    ctx = _calendar_context(request.args.get("month")) if view == "calendar" else {}
    return render_template("workspace/index.html", view=view,
                           experiments=exps,
                           exp_total=summary["total"],
                           exp_all_total=hero["total"],
                           exp_has_more=summary["total"] > len(exps),
                           exp_page_size=page_size,
                           exp_group_counts=summary["groups"],
                           hosts=hosts, stats=stats,
                           recent_runs=recent, failed_count=failed_count,
                           timeline=db.global_timeline(30),
                           templates=EXPERIMENT_TEMPLATES,
                           projects=db.list_projects(),
                           llm_ok=llm.is_configured(),
                           **ctx)


@bp.route("/calendar")
@auth.login_required
def calendar_page():
    """F24 / IA6：月视图实验日历，服务端只渲染当月首屏，切月/编辑由前端走 API。"""
    _set_active("exp")
    return render_template("workspace/calendar.html", view="calendar",
                           projects=db.list_projects(),
                           **_calendar_context(request.args.get("month")))


@bp.route("/knowledge")
@auth.login_required
def knowledge_page():
    """F16 + F19 / IA7：跨项目结论检索与失败知识库。"""
    _set_active("exp")
    return render_template("workspace/knowledge.html", view="knowledge",
                           projects=db.list_projects())


@bp.route("/projects")
@auth.login_required
def projects_page():
    _set_active("projects")
    show_archived = request.args.get("archived") == "1"
    # R2：member_count / exp_count 由 list_projects 一次聚合取回，不再逐项目拉明细
    projects = db.list_projects(include_archived=show_archived)
    return render_template("workspace/projects.html", projects=projects,
                           show_archived=show_archived, all_users=db.list_users())


@bp.get("/notifications")
@auth.login_required
def notifications_page():
    """R4：全部通知页。铃铛面板只留最近 12 条，这里可回查、按类型/未读筛选。"""
    _set_active("notifications")
    uid = g._auth_user["id"]
    unread_only = request.args.get("unread") == "1"
    kind = (request.args.get("kind") or "").strip()
    per = 20
    page = max(1, request.args.get("page", 1, type=int))
    total = db.count_notifications(uid, unread_only=unread_only, kind=kind)
    rows = db.list_notifications(uid, limit=per, offset=(page - 1) * per,
                                 unread_only=unread_only, kind=kind)
    return render_template("workspace/notifications.html", rows=rows, total=total,
                           page=page, pages=max(1, (total + per - 1) // per), per=per,
                           unread=db.unread_notification_count(uid),
                           unread_only=unread_only, kind=kind,
                           kinds=db.notification_kinds(uid))


@bp.get("/search")
@auth.login_required
def search_page():
    """R5：全局搜索的全部结果页，按类型筛选、每类最多 20 条一页。"""
    _set_active("search")
    uid = g._auth_user["id"]
    keyword = (request.args.get("q") or "").strip()
    typ = (request.args.get("type") or "").strip()
    if typ not in ("experiment", "project", "conclusion", "run",
                   "host", "dataset", "idea", "ref"):
        typ = ""
    per = 20
    offset = max(0, request.args.get("offset", 0, type=int))
    empty = {"experiments": [], "projects": [], "conclusions": [], "runs": [],
             "hosts": [], "datasets": [], "ideas": [], "refs": []}
    data = db.search_all(uid=uid, keyword=keyword, limit=per, offset=offset) if keyword else empty
    totals = db.search_counts(uid=uid, keyword=keyword) if keyword else {}
    recent = db.list_experiments(uid=uid, limit=8) if not keyword else []
    has_more = any(v > offset + per for v in totals.values()) if totals else False
    return render_template("workspace/search.html", q=keyword, typ=typ, offset=offset,
                           per=per, data=data, totals=totals, recent=recent,
                           has_more=has_more, empty=empty)


@bp.get("/runs")
@auth.login_required
def runs_page():
    """R9：「全部运行」页：最近运行的完整列表，补上首页卡片缺失的入口。"""
    _set_active("runs")
    per = 30
    page = max(1, request.args.get("page", 1, type=int))
    total = db.count_recent_runs()
    rows = db.recent_runs(per, offset=(page - 1) * per)
    return render_template("workspace/runs.html", rows=rows, total=total, page=page,
                           per=per, pages=max(1, (total + per - 1) // per))


@bp.route("/project/<int:pid>")
@auth.login_required
def project_detail_page(pid):
    _set_active("projects")
    own_project_or_404(pid)
    project = db.get_project(pid)
    return render_template(
        "workspace/project.html",
        project=project,
        role=db.get_project_role(pid),
        perms=db.project_permissions(pid),
        members=db.list_project_members(pid),
        experiments=db.list_experiments(project_id=pid, include_archived_projects=True),
        projects=db.list_projects(),
        all_users=db.list_users(),
        # F6 看板 / F8 血缘 / F7 结论 / F11 模板 / F12 对账
        board=db.project_board(pid),
        lineage=db.project_lineage(pid),
        conclusions=db.list_conclusions(pid, limit=50),
        templates=db.list_project_templates(pid),
        tasks=db.list_project_tasks(pid),
        open_tasks=db.count_open_project_tasks(pid),
        reconcile=db.gpu_reconcile(pid, days=14),
        # G2：生成数据文件清单时可选的执行机（项目成员名下的主机）
        dataset_hosts=db.list_project_hosts(pid),
        # 第二十版 H1：想法池入口（没有想法时不显示空卡片）
        ideas_count=db.count_ideas(pid))


@bp.route("/invite/<token>")
@auth.login_required
def invite_page(token):
    """63：邀请落地页。失效链接不展示项目名。"""
    _set_active("projects")
    view = db.invite_public_view(token)
    if not view:
        return render_template("workspace/invite.html", invite=None, project=None,
                               current="", already=False), 404
    role = db.get_project_role(view["project"]["id"])
    invitee = int((view.get("invite") or {}).get("invitee_id") or 0)
    wrong_user = ""
    if invitee and invitee != int(g._auth_user["id"]):
        wrong_user = (db.get_user(invitee) or {}).get("username") or "另一位用户"
    return render_template("workspace/invite.html", invite=view["invite"],
                           project=view["project"], current=role, already=bool(role),
                           wrong_user=wrong_user)


def _hypothesis_panel(eid, uid=None):
    """N1：假设台账 + 建议判定；异常时降级为空面板，不影响整页渲染。"""
    try:
        from core.analysis import ledger
        return ledger.attach(eid, uid=uid)
    except Exception as e:
        return {"items": [], "counts": {"total": 0, "pending": 0, "supported": 0,
                                        "rejected": 0, "inconclusive": 0, "suggested": 0},
                "status_text": {}, "suggest_text": {}, "error": str(e)}


def _metric_meta_panel(exp):
    """E4：实验涉及的指标口径；异常时降级为空字典，不影响整页渲染。"""
    try:
        from core.analysis import metric_defs
        rows = db.q("""SELECT DISTINCT m.name FROM metrics m
                       JOIN runs r ON r.id=m.run_id WHERE r.experiment_id=?""",
                    (int(exp["id"]),))
        names = [r["name"] for r in rows]
        try:
            plan = json.loads(exp.get("plan_json") or "{}")
            names += [m.get("name") for m in (plan.get("metrics") or [])
                      if isinstance(m, dict) and m.get("name")]
        except Exception:
            pass
        return metric_defs.meta(exp.get("project_id") or 0, names,
                                experiment_id=int(exp["id"]))
    except Exception:
        return {}


@bp.route("/exp/<int:eid>")
@auth.login_required
def exp_page(eid):
    _set_active("exp")
    exp = db.get_experiment(eid)
    if not exp:
        return redirect(url_for("pages.index"))
    perm = db.experiment_permissions(exp)
    project = db.get_project(exp.get("project_id") or 0)
    latest = db.latest_run(eid)
    # R8：最新 run 的 log_tail 也不内联进首屏，前端按需走 /api/runs/<id>/tail
    latest_boot = {k: v for k, v in (dict(latest) if latest else {}).items() if k != "log_tail"}
    boot = {
        "permissions": perm,
        "project": {"id": project["id"], "name": project["name"]} if project else None,
        "id": eid,
        "title": exp["title"],
        "innovation": exp["innovation"],
        "status": exp["status"],
        "plan": json.loads(exp["plan_json"]) if exp.get("plan_json") else None,
        "code": json.loads(exp["code_json"]) if exp.get("code_json") else None,
        "files": workspace.list_files(eid),
        "latest_run": latest_boot or None,
        "diagnosis": json.loads(latest.get("diagnosis_json") or "{}") if latest else {},
        "review": json.loads(latest.get("review_json") or "{}") if latest else {},
        "stats": stats_mod.experiment_stats(eid),
        # E4：指标字典（单位 / 方向 / 小数位），图表与下拉显示同一套口径
        "metric_meta": _metric_meta_panel(exp),
        "summary": json.loads(latest["summary_json"]) if (latest and latest.get("summary_json")) else None,
        # R8：首屏只带 run 的摘要列（metrics / git / 参数 / 数据版本），
        # log_tail / summary_json / diagnosis_json / review_json 等大字段按需再取。
        "runs": db.list_runs(eid, slim=True),
        # F1：可绑定的数据版本 + 本次 run 绑定的版本（前端据此提示「与上次不同」）
        "datasets": db.list_project_datasets(exp.get("project_id") or 0),
        "run_datasets": json.loads(latest.get("dataset_json") or "[]") if latest else [],
        # F4：指标护栏配置
        "guard": db.list_guard_config(eid),
        # N1：假设台账（含建议判定；只读计算，不写库）
        "hypotheses": _hypothesis_panel(eid, uid=g._auth_user["id"]),
        "mode": exp.get("mode") or "autonomous",
        "checkpoint": exp.get("checkpoint") or "",
        "tags": exp.get("tags") or "",
        "archived": bool(exp.get("archived")),
        "criteria": json.loads(exp.get("criteria_json") or "{}"),
        "criteria_locked": bool(exp.get("criteria_locked")),
        "criteria_history": json.loads(exp.get("criteria_history_json") or "[]"),
        # R8：审计与 AI 输出不再内联进首屏，打开面板时走接口懒加载
        "usage": db.usage_summary(eid),
        # 代码在服务器上的落点 + 下载来源：创建后展示，可修改
        "placement": remote_paths.placement(exp, latest),
        "server_now": db.now(),
    }
    observe_token = auth.make_observe_token(g._auth_user["id"], eid)
    return render_template("experiment/experiment.html", exp=exp, hosts=db.list_hosts(),
                           llm_ok=llm.is_configured(), boot=boot,
                           perm=perm, project=project,
                           observe_token=observe_token)


@bp.route("/eval/<int:tid>")
@auth.login_required
def eval_task_page(tid):
    """E3：盲评评分页。评者只看到分给自己的题；盲化时看不到 run / 臂。"""
    _set_active("exp")
    from core.social import humaneval
    task = db.get_eval_task(tid)
    if not task:
        return redirect(url_for("pages.index"))
    payload = humaneval.task_payload(tid)
    mine = db.list_my_eval_assignments(tid, g._auth_user["id"])
    if task.get("blind") and int(task.get("user_id") or 0) != int(g._auth_user["id"]):
        for a in mine:
            a.pop("run_id", None)
            a.pop("arm", None)
    boot = {
        "tid": tid,
        "task": {k: task.get(k) for k in ("id", "title", "blind", "status",
                                          "experiment_id", "user_id")},
        "rubric": (payload or {}).get("rubric") or task.get("rubric") or [],
        "items": (payload or {}).get("items") or [],
        "mine": mine,
        "is_creator": bool(task.get("is_creator")),
        "experiment_title": task.get("experiment_title") or "",
    }
    return render_template("experiment/eval_rate.html", task=task, boot=boot,
                           tid=tid)


@bp.get("/report/<int:eid>")
@auth.login_required
def report_page(eid):
    """论文式打印页：浏览器打印 / 另存为 PDF，含核验、审计与复现配置。"""
    _set_active("exp")
    own_exp_or_404(eid)
    data = report.build(eid)
    if data is None:
        abort(404)
    return render_template("experiment/report.html", r=data,
                           md=report.markdown(data),
                           process=report.process_summary(data.get("audits")))


def _redact_text(s):
    """脱敏模式：隐藏 IP、用户名路径、HuggingFace 缓存路径。"""
    if not s:
        return s
    s = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "[IP]", str(s))
    s = re.sub(r"/(?:Users|home)/[^/\s]+", "/[USER]", s)
    s = re.sub(r"/root/\.cache/[^\s]+", "[CACHE]", s)
    return s


@bp.get("/observe/<token>")
def observe_page(token):
    """只读观察链接：兼容旧签名 token 与增强分享链接（密码/次数/脱敏）。"""
    share = None
    pwd_ok = True
    pwd_locked = False
    if token.startswith("s_"):
        share = db.get_share_link(token)
        if not share or share["revoked"]:
            abort(404)
        if share["expires_at"] and share["expires_at"] < time.time():
            abort(404)
        if share["max_views"] and share["views"] >= share["max_views"]:
            abort(410)
        pwd_state = _share_pwd_state(share, request.args.get("p", ""))
        pwd_ok, pwd_locked = pwd_state == "ok", pwd_state == "locked"
        uid, eid = share["user_id"], share["experiment_id"]
        pid = share.get("project_id") or 0
    else:
        parsed = auth.verify_observe_token(token)
        if not parsed:
            abort(404)
        uid, eid = parsed
        pid = 0

    if pid:
        project = db.get_project(pid)
        if not project:
            abort(404)
        if pwd_ok:
            db.incr_share_views(share["id"])
        experiments = db.list_experiments(project_id=pid, include_archived_projects=True)
        return render_template("experiment/project_observe.html", project=project,
                               experiments=experiments, share=share, pwd_ok=pwd_ok,
                               pwd_locked=pwd_locked,
                               token=token, redact=bool(share and share["redact"]))

    exp = db.get_experiment(eid, uid=uid)
    if not exp:
        abort(404)
    owner = db.get_user(uid)
    latest = db.latest_run(eid)
    runs = db.list_runs(eid, uid=uid)
    redact = bool(share and share["redact"])
    if redact:
        exp = dict(exp)
        exp["innovation"] = _redact_text(exp.get("innovation"))
        runs = [dict(r, log_tail=_redact_text(r.get("log_tail"))) for r in runs]
        latest = dict(latest, log_tail=_redact_text(latest.get("log_tail"))) if latest else None

    if share and pwd_ok:
        db.incr_share_views(share["id"])
        db.add_audit(eid, "share", "访问分享链接",
                     {"token": token, "redact": redact},
                     decision="已查看", uid=uid)
    return render_template("experiment/observe.html", exp=exp,
                           owner=owner["username"] if owner else "未知",
                           runs=runs, latest=latest,
                           summary=json.loads(latest["summary_json"]) if
                           (latest and latest.get("summary_json")) else None,
                           share=share, pwd_ok=pwd_ok, pwd_locked=pwd_locked, token=token,
                           comments=db.list_share_comments(eid, uid=uid) if share else [],
                           redact=redact)


@bp.route("/hosts")
@auth.login_required
def hosts_page():
    _set_active("hosts")
    return render_template("servers/hosts.html", hosts=db.list_hosts(),
                           active_by_host=_host_activity_by_host())


@bp.route("/terminal")
@auth.login_required
def terminal_index():
    """IA2：终端并入服务器页（每台远程主机一行入口），旧 URL 只做跳转。"""
    return redirect(url_for("pages.hosts_page"), code=302)


def _terminal_switch_hosts():
    """终端顶栏下拉可切换的服务器：只列远程主机，且只带展示字段。"""
    out = []
    for h in db.list_hosts():
        if db.is_local_host(h):
            continue
        out.append({k: h.get(k) for k in ("id", "name", "host", "port", "username")})
    return out


@bp.route("/terminal/<int:hid>")
@auth.login_required
def terminal_page(hid):
    _set_active("hosts")
    host = db.get_host(hid)
    if not host:
        return redirect(url_for("pages.hosts_page"))
    if db.is_local_host(host):
        # 本机执行暂不提供交互式终端（本地 pty 还没做），别让用户对着报错猜
        return redirect(url_for("pages.hosts_page", notice="本机暂不支持网页终端，交互式终端请连接一台服务器主机"))
    # 只给前端展示用字段，别把密码/私钥路径带到页面上
    safe = {k: host.get(k) for k in ("id", "name", "host", "port", "username",
                                     "workdir", "python_bin", "gpu")}
    return render_template("servers/terminal.html", host=safe,
                           switch_hosts=_terminal_switch_hosts(), read_only=False)


@bp.route("/terminal/<int:hid>/observe")
@auth.login_required
def terminal_observe_page(hid):
    _set_active("hosts")
    host = db.get_host(hid)
    if not host:
        return redirect(url_for("pages.hosts_page"))
    if db.is_local_host(host):
        return redirect(url_for("pages.hosts_page", notice="本机暂不支持网页终端，交互式终端请连接一台服务器主机"))
    safe = {k: host.get(k) for k in ("id", "name", "host", "port", "username",
                                     "workdir", "python_bin", "gpu")}
    return render_template("servers/terminal.html", host=safe,
                           switch_hosts=_terminal_switch_hosts(), read_only=True)


@bp.route("/settings")
@auth.login_required
def settings_page():
    _set_active("settings")
    cfg = config.load_config()
    gh_configs = [{"id": r["id"], "repo_full_name": r["repo_full_name"],
                   "token_hint": r["token_hint"] or "",
                   "default_branch": r["default_branch"] or "main"}
                  for r in db.list_git_remotes()]
    uid = g._auth_user["id"]
    storage_cfg = cfg.get("storage") or {}
    mail_cfg = cfg.get("mail") or {}
    return render_template("account/settings.html", cfg=cfg,
                           data_root_info=config.data_root_info(),
                           api_key_masked=config.mask_secret(cfg["llm"]["api_key"]),
                           has_key=bool(cfg["llm"]["api_key"]),
                           storage_cfg=storage_cfg,
                           storage_password_masked=config.mask_secret(storage_cfg.get("password", "")),
                           mail_cfg=mail_cfg,
                           mail_password_masked=config.mask_secret(mail_cfg.get("password", "")),
                           is_admin=g._auth_user["role"] == "admin",
                           gh_configs=gh_configs,
                           notify_cfg=cfg.get("notify") or {},
                           notify_sub=db.get_notify_subscription(uid=uid),
                           cloud_docs=cloud_docs.status(uid=uid),
                           reminders=db.get_reminders(uid),
                           reminder_projects=db.list_projects(uid=uid),
                           mail_ready=mail.is_enabled(),
                           ai_eval_runs=ai_eval.latest(uid=uid, limit=5),
                           ai_tool_audit_count=len(db.list_ai_tool_audit(uid=uid, limit=50)),
                           kaka_ready=kaka._llm_ready(),
                           users=db.list_users() if g._auth_user["role"] == "admin" else [])


@bp.route("/admin")
@auth.login_required
def admin_page():
    """运营看板：全平台使用情况 + 代办账号密码（仅管理员）。"""
    u = auth.current_user()
    if not u or u["role"] != "admin":
        abort(403)
    _set_active("admin")
    return render_template("admin/dashboard.html", overview=_admin_overview_with_budget(14))


@bp.route("/admin/audit")
@auth.login_required
def admin_audit_page():
    """E2：审计日志检索页 —— 按人 / 动作 / 时间 / 实验 / 关键词查（仅管理员）。"""
    u = auth.current_user()
    if not u or u["role"] != "admin":
        abort(403)
    _set_active("admin")
    facets = db.audit_facets()
    return render_template("admin/audit.html", actions=facets["actions"],
                           stages=facets["stages"], users=db.list_users())


@bp.route("/profile")
@auth.login_required
def profile_page():
    _set_active("profile")
    u = auth.current_user()
    profile = db.get_profile(u["id"])
    tags = [t.strip() for t in re.split(r"[,，、;；]", profile.get("research_fields", ""))
            if t.strip()]
    links = {k: _safe_url(profile.get(k)) for k in ("scholar", "github", "website")}
    filled = sum(1 for k in _PROFILE_FIELDS if str(profile.get(k) or "").strip())
    # R4：skills 统一成数组再交给模板，避免历史字符串数据被 join 拆成单字
    profile["skills"] = social_skills.of(u["id"])
    return render_template("account/profile.html", profile=profile, tags=tags, links=links,
                           filled=filled, total=len(_PROFILE_FIELDS),
                           resource_scope=social_resources.scope_of(u["id"]))


@bp.route("/friends")
@auth.login_required
def friends_page():
    """H1/H2/H3：好友、私信、实验卡片 —— 一个页面装下（QQ 式两栏）。"""
    _set_active("friends")
    uid = int(g._auth_user["id"])
    profile = db.get_profile(uid) or {}
    boot = {
        "me": {"id": uid, "username": g._auth_user["username"]},
        "conversations": social_dm.conversations(uid),
        "friends": social_friends.list_friends(uid),
        "pending": social_friends.pending_in(uid),
        "suggested": social_friends.suggested(uid),
        "unread": social_dm.unread_total(uid),
        "with": int(request.args.get("with") or 0),
        "experiments": [{"id": e["id"], "title": e["title"], "status": e["status"]}
                        for e in db.list_experiments(limit=60)],
        "projects": db.list_project_groups(uid),
        "hide_nav": bool(profile.get("hide_friends")),
    }
    return render_template("workspace/friends.html", boot=boot, active="friends",
                           embed=bool(request.args.get("embed")))


@bp.route("/review/<int:rid>")
@auth.login_required
def review_page(rid):
    """R1 复核视图：独立页面，不嵌进实验页，避免误操作到实验本身。"""
    _set_active("friends")
    uid = int(g._auth_user["id"])
    data, err = social_review.brief(uid, rid)
    if err:
        return render_template("workspace/review.html", boot=None, error=err,
                               active="friends"), 403
    return render_template("workspace/review.html", boot=data, error=None,
                           active="friends")


@bp.route("/review/new")
@auth.login_required
def review_new_page():
    """发起复核：从实验页「更多 → 请好友复核」进来，选人 + 选 scope + 一句话。"""
    uid = int(g._auth_user["id"])
    eid = int(request.args.get("exp") or 0)
    exp = db.get_experiment(eid, uid=uid) if eid else None
    if not exp:
        abort(404)
    runs = db.list_runs(eid)[:8]
    return render_template("workspace/review_new.html",
                           exp=dict(exp), runs=[{"id": int(r["id"]),
                                                 "status": r.get("status") or ""}
                                                for r in runs],
                           friends=social_friends.list_friends(uid),
                           active="friends")


@bp.route("/cal/<token>")
def calendar_share_page(token):
    """H5：日历只读快照页，不需要登录（token 本身就是凭证）。

    失效分两种：过期给 410（Gone，语义是「曾经有、现在没了」），撤销 / 不存在给 404。
    """
    state, _row = calendar_share.resolve_state(token)
    if state == "expired":
        return render_template("public/calendar_share.html", view=None,
                               reason="expired"), 410
    view = calendar_share.public_view(token) if state == "ok" else None
    if not view:
        return render_template("public/calendar_share.html", view=None,
                               reason="gone"), 404
    return render_template("public/calendar_share.html", view=view)


@bp.route("/trash")
@auth.login_required
def trash_page():
    """回收站：近 keep_days 天软删的自己的实验，可恢复或彻底删除。"""
    _set_active("trash")
    days = _trash_keep_days()
    rows = db.list_trash(uid=g._auth_user["id"], days=days)
    return render_template("workspace/trash.html", rows=rows, keep_days=days)


@bp.route("/security")
@auth.login_required
def security_page():
    """账号安全：两步验证、登录设备、API token 策略。"""
    _set_active("settings")
    uid = g._auth_user["id"]
    return render_template("account/security.html",
                           info=db.user_security(uid=uid),
                           sessions=db.list_user_sessions(uid=uid),
                           current_sid=session.get("sid", ""),
                           totp_on=auth.totp_enabled(g._auth_user))


@bp.get("/compare")
@auth.login_required
def compare_page():
    """E8：跨实验对比视图（?ids=1,2,3）。没有合法 ids 时退化成选择页。"""
    _set_active("exp")
    ids = _compare_ids(request.args.get("ids"))
    cmp = db.compare_experiments(ids, uid=g._auth_user["id"]) if len(ids) >= 2 else None
    if cmp is None and len(ids) >= 2:
        # 给了 ids 但取不到：权限不足或已删除，不区分两种情况
        return render_template("workspace/compare.html", cmp=None, ids=ids,
                               candidates=db.list_experiments(uid=g._auth_user["id"]),
                               reason="这些实验不存在、已删除，或你没有访问权限"), 404
    ablations = {}
    if cmp:
        try:
            from core.analysis import ablation as ablation_mod
            for item in (cmp.get("experiments") or []):
                tables = ablation_mod.report_section(int(item["id"]), limit=3)
                if tables:
                    ablations[str(item["id"])] = tables
        except Exception:
            ablations = {}
    return render_template("workspace/compare.html", cmp=cmp, ids=ids,
                           ablations=ablations,
                           candidates=db.list_experiments(uid=g._auth_user["id"]))
