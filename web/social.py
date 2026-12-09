"""社交路由：好友、私信、项目评审、日历、人脉、通知、站内分享。

从 app.py 拆出的第七批。这一域几乎全部围绕「人」：好友关系、可见性、
通知去重都在 core/social 下实现，这里只做鉴权与序列化。
"""
import json
import time

import requests

from flask import Blueprint, Response, g, jsonify, request, send_file

import config
from core import crypto, db
from core.social import (
    calendar_share,
    dm as social_dm,
    digest as social_digest,
    friends as social_friends,
    resource_share as social_resources,
    review as social_review,
)
from web.deps import (
    _fail,
    _month_range,
    _rate_hit,
    _rate_key,
    _share_pwd_state,
    _too_many,
    own_exp_or_404,
    own_project_or_404,
)

bp = Blueprint("social", __name__)


@bp.delete("/api/shares/<int:sid>")
def api_revoke_share(sid):
    row = db.q1("SELECT * FROM share_links WHERE id=?", (sid,))
    if not row:
        return jsonify({"error": "分享链接不存在"}), 404
    if row.get("project_id"):
        own_project_or_404(row["project_id"], "share")
        db.revoke_share_link(sid)
        return jsonify({"ok": True})
    own_exp_or_404(row["experiment_id"], "share")
    db.revoke_share_link(sid)
    db.add_audit(row["experiment_id"], "share", "撤销分享链接", {"id": sid})
    return jsonify({"ok": True})


@bp.post("/api/share/<token>/comment")
def api_share_comment(token):
    """访客批注：凭分享 token 写入，无需登录。"""
    share = db.get_share_link(token)
    if not share or share["revoked"]:
        return jsonify({"error": "链接无效"}), 404
    if share.get("project_id"):
        return jsonify({"error": "项目视图暂不支持访客批注，请使用单实验分享链接"}), 400
    if share["expires_at"] and share["expires_at"] < time.time():
        return jsonify({"error": "链接已过期"}), 410
    if share["max_views"] and share["views"] >= share["max_views"]:
        return jsonify({"error": "访问次数已用完"}), 410
    pwd_state = _share_pwd_state(share, request.args.get("p", ""))
    if pwd_state == "locked":
        return jsonify({"error": "密码错误次数过多，锁定 10 分钟"}), 429
    if pwd_state != "ok":
        return jsonify({"error": "访问密码错误"}), 403
    # T5：同一 IP + 同一分享链接，1 分钟最多 10 条批注
    wait = _rate_hit(_rate_key("share_comment", share["id"]), 10, 60)
    if wait:
        return _too_many(wait, "批注太频繁")
    d = request.get_json(force=True) or {}
    content = str(d.get("content") or "").strip()
    if not content or len(content) > 2000:
        return jsonify({"error": "批注内容需为 1～2000 字"}), 400
    visitor = str(d.get("visitor") or "").strip()[:60] or "访客"
    with config.as_user(share["user_id"]):
        cid = db.add_share_comment(share["id"], share["experiment_id"],
                                   content, visitor=visitor)
        db.add_audit(share["experiment_id"], "share", "访客批注",
                     {"comment_id": cid, "visitor": visitor, "content": content},
                     decision="外部来源")
    return jsonify({"ok": True, "id": cid})


@bp.post("/api/notify/test")
def api_test_notify():
    d = request.get_json(force=True) or {}
    url = str(d.get("webhook_url") or "").strip()
    if not url:
        cfg = config.load_config().get("notify") or {}
        url = cfg.get("webhook_url", "")
    if not url:
        return jsonify({"ok": False, "error": "请先填写 Webhook 地址"}), 400
    try:
        from core import notify
        payload = notify._payload("finished", "测试通知", "这是一条来自科研实验助手的测试消息。", "")
        r = requests.post(url, json=payload, timeout=8)
        if r.status_code >= 400:
            return _fail(f"Webhook 返回 HTTP {r.status_code}", 502)
        return jsonify({"ok": True})
    except Exception as e:
        return _fail(crypto.redact(str(e)), 502)


@bp.get("/api/people/directory")
def api_people_directory():
    items = db.people_directory(uid=g._auth_user["id"])
    if g._auth_user.get("role") != "admin":
        for it in items:
            it["email"] = ""
    return jsonify({"items": items})


@bp.get("/api/people/matrix")
def api_people_matrix():
    return jsonify(db.user_project_matrix(uid=g._auth_user["id"]))


@bp.post("/api/invites/<token>/apply")
def api_invite_apply(token):
    d = request.get_json(silent=True) or {}
    res = db.apply_project_join(token, d.get("message") or "", uid=g._auth_user["id"])
    if not res:
        return jsonify({"error": "链接已失效或项目已归档"}), 404
    if res.get("status") == "wrong_invitee":
        return jsonify({"error": "这份邀请不是发给你的，请让受邀人本人打开"}), 403
    db.add_audit(0, "project", "提交加入申请",
                 {"project_id": res["project_id"], "via": "invite"},
                 uid=g._auth_user["id"], project_id=res["project_id"])
    return jsonify({"ok": True, **res})


@bp.get("/api/friends")
def api_friends_list():
    uid = int(g._auth_user["id"])
    return jsonify({"friends": social_friends.list_friends(uid),
                    "pending": social_friends.pending_in(uid),
                    "sent": social_friends.pending_out(uid),
                    "suggested": social_friends.suggested(uid),
                    "projects": db.list_project_groups(uid)})


@bp.get("/api/friends/projects")
def api_friend_project_groups():
    """好友页「项目群」：当前用户所在项目 + 每个项目最近一条讨论。"""
    return jsonify({"items": db.list_project_groups(int(g._auth_user["id"]))})


@bp.get("/api/friends/search")
def api_friends_search():
    return jsonify({"items": social_friends.search(
        int(g._auth_user["id"]), (request.args.get("q") or "").strip(),
        skill=(request.args.get("skill") or "").strip())})


@bp.get("/api/friends/resources/<int:uid>")
def api_friend_resources(uid):
    """R5：好友的资源空档。默认关闭，只有对方主动开了「共享给好友」才给看。"""
    me = int(g._auth_user["id"])
    if me == int(uid):
        return jsonify(social_resources.slots(me))
    if not social_friends.are_friends(me, int(uid)):
        return jsonify({"error": "只有好友之间才能查看资源空档"}), 403
    if social_resources.scope_of(int(uid)) != "friends":
        return jsonify({"error": "对方没有开放资源空档"}), 403
    data = social_resources.slots(int(uid))
    return jsonify(data)


@bp.post("/api/friends/request")
def api_friends_request():
    uid = int(g._auth_user["id"])
    wait = _rate_hit("friend:req:%s" % uid, 10, 3600)
    if wait:
        return _too_many(wait, "好友申请太频繁")
    d = request.get_json(silent=True) or {}
    username = d.get("username") or ""
    ok, payload = social_friends.request(uid, username)
    if not ok:
        return jsonify(payload), 400
    peer = db.get_user_by_name(str(username).strip())
    db.add_audit(0, "social", "好友申请",
                 {"peer": int(peer["id"]) if peer else 0,
                  "peer_name": (peer["username"] if peer else str(username).strip()),
                  "result": payload.get("status") or ""}, uid=uid)
    return jsonify(dict(payload, ok=True))


@bp.post("/api/friends/<int:fid>/accept")
@bp.post("/api/friends/<int:fid>/decline")
@bp.post("/api/friends/<int:fid>/block")
def api_friend_answer(fid):
    action = request.path.rstrip("/").rsplit("/", 1)[-1]
    uid = int(g._auth_user["id"])
    row = db.q1("SELECT * FROM friendships WHERE id=?", (int(fid),))
    peer = int(row["requester_id"]) if row else 0
    ok, payload = social_friends.answer(uid, fid, action)
    if not ok:
        return jsonify(payload), 400
    label = {"accept": "接受好友申请", "decline": "拒绝好友申请",
             "block": "拉黑好友"}.get(action, "处理好友申请")
    db.add_audit(0, "social", label, {"peer": peer, "fid": int(fid)}, uid=uid)
    return jsonify(dict(payload, ok=True))


@bp.delete("/api/friends/<int:fid>")
def api_friend_remove(fid):
    uid = int(g._auth_user["id"])
    row = db.q1("SELECT * FROM friendships WHERE id=?", (int(fid),))
    peer = 0
    if row:
        peer = int(row["addressee_id"]) if int(row["requester_id"]) == uid else int(row["requester_id"])
    ok, payload = social_friends.unfriend(uid, fid)
    if not ok:
        return jsonify(payload), 404
    db.add_audit(0, "social", "删除好友", {"peer": peer, "fid": int(fid)}, uid=uid)
    return jsonify(dict(payload, ok=True))


@bp.put("/api/social/settings")
def api_social_settings():
    """社交隐私开关：隐藏导航入口 / 允许被搜索。"""
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    profile = dict(db.get_profile(uid) or {})
    if "hide_friends" in d:
        profile["hide_friends"] = bool(d.get("hide_friends"))
    if "discoverable" in d:
        profile["discoverable"] = "1" if d.get("discoverable") else "0"
    db.save_profile(uid, profile)
    return jsonify({"ok": True,
                    "hide_friends": bool(profile.get("hide_friends")),
                    "discoverable": str(profile.get("discoverable", "1")) != "0"})


@bp.put("/api/friends/alias")
def api_friend_alias():
    """单向备注名：只改我自己的视图，不影响对方。"""
    d = request.get_json(silent=True) or {}
    other = int(d.get("uid") or 0)
    uid = int(g._auth_user["id"])
    if not other or not social_friends.are_friends(uid, other):
        return jsonify({"error": "对方不是你的好友"}), 400
    social_friends.set_alias(uid, other, d.get("alias") or "")
    return jsonify({"ok": True})


@bp.get("/api/dm/conversations")
def api_dm_conversations():
    uid = int(g._auth_user["id"])
    return jsonify({"items": social_dm.conversations(uid),
                    "unread": social_dm.unread_total(uid)})


@bp.get("/api/dm/unread")
def api_dm_unread():
    return jsonify({"unread": social_dm.unread_total(int(g._auth_user["id"]))})


@bp.get("/api/pod/summary")
def api_pod_summary():
    """底部卡片的提示汇总：未读私信 + 待处理的好友申请。"""
    uid = int(g._auth_user["id"])
    return jsonify({
        "unread": social_dm.unread_total(uid),
        "requests": len(social_friends.pending_in(uid)),
    })


@bp.get("/api/dm/messages")
def api_dm_messages():
    uid = int(g._auth_user["id"])
    peer = int(request.args.get("with") or 0)
    if not peer:
        return jsonify({"error": "缺少会话对象"}), 400
    data = social_dm.list_messages(uid, peer,
                                   before=int(request.args.get("before") or 0),
                                   limit=int(request.args.get("limit") or 30))
    if data is None:
        return jsonify({"error": "只有好友之间才能查看会话"}), 403
    return jsonify(data)


@bp.post("/api/dm/messages")
def api_dm_send():
    uid = int(g._auth_user["id"])
    wait = _rate_hit("dm:%s" % uid, 60, 60)
    if wait:
        return _too_many(wait, "发得太快了")
    # multipart = 发图片 / 文件；JSON = 文本或卡片
    upload = request.files.get("file") if request.files else None
    if upload is not None:
        msg, err = social_dm.send_attachment(uid,
                                             int(request.form.get("with") or 0),
                                             upload)
    else:
        d = request.get_json(silent=True) or {}
        msg, err = social_dm.send(uid, int(d.get("with") or 0),
                                  d.get("kind") or "text",
                                  d.get("content") or "",
                                  d.get("payload") or {})
    if err:
        return jsonify({"error": err}), (403 if "好友" in err else 400)
    return jsonify({"ok": True, "message": msg})


@bp.get("/api/dm/attachment/<int:mid>")
def api_dm_attachment(mid):
    """会话双方才能取附件；图片可 inline 预览，其它强制下载。"""
    uid = int(g._auth_user["id"])
    found = social_dm.attachment_of(mid, uid)
    if not found:
        return jsonify({"error": "文件不存在或无权访问"}), 404
    path, meta = found
    inline = request.args.get("inline") == "1" and str(meta.get("ext") or "").lower() in (
        "png", "jpg", "jpeg", "gif", "webp", "bmp")
    resp = send_file(str(path),
                     mimetype=(meta.get("mime") or None),
                     as_attachment=not inline,
                     download_name=meta.get("name") or path.name,
                     conditional=True)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if inline:
        resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


@bp.post("/api/dm/read")
def api_dm_read():
    uid = int(g._auth_user["id"])
    d = request.get_json(silent=True) or {}
    count = social_dm.mark_read(uid, int(d.get("with") or 0))
    return jsonify({"ok": True, "read": count, "unread": social_dm.unread_total(uid)})


@bp.post("/api/dm/messages/<int:mid>/recall")
def api_dm_recall(mid):
    if not social_dm.recall(int(g._auth_user["id"]), mid):
        return jsonify({"error": "只能撤回 2 分钟内自己发的消息"}), 400
    return jsonify({"ok": True})


@bp.post("/api/dm/broadcast")
def api_dm_broadcast():
    uid = int(g._auth_user["id"])
    wait = _rate_hit("dm:%s" % uid, 60, 60)
    if wait:
        return _too_many(wait, "发得太快了")
    d = request.get_json(silent=True) or {}
    ids = d.get("friend_ids") or d.get("with") or []
    payload, err = social_dm.broadcast(uid, ids, d.get("kind") or "text",
                                       d.get("content") or "", d.get("payload") or {})
    if err:
        return jsonify({"error": err}), (403 if "不是好友" in err else 400)
    return jsonify(dict(payload, ok=True))


@bp.get("/api/dm/broadcast/<bid>")
def api_dm_broadcast_receipts(bid):
    data = social_dm.broadcast_receipts(int(g._auth_user["id"]), bid)
    if not data:
        return jsonify({"error": "没有这条群发记录"}), 404
    return jsonify(data)


@bp.post("/api/review/requests")
def api_review_request():
    uid = int(g._auth_user["id"])
    wait = _rate_hit("review:%s" % uid, 20, 3600)
    if wait:
        return _too_many(wait, "复核请求发得太频繁")
    d = request.get_json(silent=True) or {}
    data, err = social_review.request(
        uid, int(d.get("experiment_id") or 0), int(d.get("reviewer_id") or 0),
        d.get("scope") or "criteria", int(d.get("run_id") or 0),
        d.get("message") or "")
    if err:
        return jsonify({"error": err}), (403 if "只有好友" in err else 400)
    return jsonify({"ok": True, "request": data})


@bp.get("/api/review/requests")
def api_review_list():
    box = request.args.get("box") or "in"
    return jsonify({"items": social_review.list_for(int(g._auth_user["id"]), box)})


@bp.get("/api/review/requests/<int:rid>")
def api_review_get(rid):
    data, err = social_review.brief(int(g._auth_user["id"]), rid)
    if err:
        return jsonify({"error": err}), (404 if "不存在" in err or "已删除" in err else 403)
    return jsonify(data)


@bp.post("/api/review/requests/<int:rid>/accept")
@bp.post("/api/review/requests/<int:rid>/decline")
@bp.post("/api/review/requests/<int:rid>/cancel")
def api_review_answer(rid):
    action = request.path.rstrip("/").rsplit("/", 1)[-1]
    data, err = social_review.answer(int(g._auth_user["id"]), rid, action)
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"ok": True, "request": data})


@bp.post("/api/review/requests/<int:rid>/submit")
def api_review_submit(rid):
    d = request.get_json(silent=True) or {}
    data, err = social_review.submit(int(g._auth_user["id"]), rid,
                                     d.get("verdict") or "", d.get("note") or "",
                                     d.get("answers") or [])
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"ok": True, "request": data})


@bp.post("/api/review/requests/<int:rid>/repro")
def api_review_repro(rid):
    d = request.get_json(silent=True) or {}
    data, err = social_review.submit_repro(
        int(g._auth_user["id"]), rid, d.get("status") or "",
        d.get("metric_delta") or [], d.get("env_note") or "", d.get("log_tail") or "")
    if err:
        return jsonify({"error": err}), 400
    return jsonify(data)


@bp.get("/api/review/requests/<int:rid>/bundle")
def api_review_bundle(rid):
    """scope='repro' 的复核人下载复现包；授权每次实时判定。"""
    uid = int(g._auth_user["id"])
    row = db.q1("SELECT * FROM review_requests WHERE id=?", (int(rid),))
    if not row or int(row["reviewer_id"]) != uid:
        return _fail("没有这条复核", 404)
    if social_review.can_view_for_review(uid, int(row["experiment_id"]),
                                        int(row["run_id"] or 0)) != "repro":
        return _fail("复核授权已失效或不含复现权限", 403)
    exp = db.get_experiment(int(row["experiment_id"]))
    run = db.q1("SELECT * FROM runs WHERE experiment_id=? ORDER BY id DESC LIMIT 1",
                (int(row["experiment_id"]),)) if exp else None
    if not exp or not run:
        return _fail("还没有可复现的运行记录", 404)
    from core.integration import repro
    env = json.loads(run["env_json"] or "{}") if isinstance(run["env_json"], str) else {}
    env_text = "\n".join(f"{k}: {v}" for k, v in env.items()) if isinstance(env, dict) else ""
    blob = repro.build_zip(dict(run), exp, env_text=env_text)
    db.add_audit(int(row["experiment_id"]), "review", "复核人下载复现包",
                 {"review_id": int(rid)}, uid=uid)
    return Response(blob, mimetype="application/zip", headers={
        "Content-Disposition": 'attachment; filename="%s"' % repro.bundle_name(dict(run), exp)})


@bp.get("/api/review/experiment/<int:eid>")
def api_review_experiment(eid):
    """实验页徽标：已签署的复核 + 复现汇总（只有实验发起人能看）。"""
    own_exp_or_404(eid, "read")
    return jsonify({"review": social_review.summary_for(eid),
                    "repro": social_review.repro_summary(eid)})


@bp.get("/api/dm/digest")
def api_dm_digest():
    """生成摘要文本；只预览，不落库。确认发送走 /api/dm/messages(kind=digest_card)。"""
    return jsonify(social_digest.build(int(g._auth_user["id"]),
                                       request.args.get("days") or 7))


@bp.get("/api/calendar/share")
def api_calendar_share_get():
    uid = int(g._auth_user["id"])
    row = db.q1("SELECT COUNT(*) AS c FROM exp_plans WHERE user_id=? AND shared=0", (uid,))
    return jsonify({"scope": calendar_share.scope_of(uid),
                    "links": calendar_share.list_links(uid),
                    "private_count": int(row["c"]) if row else 0})


@bp.put("/api/calendar/share")
def api_calendar_share_set():
    d = request.get_json(silent=True) or {}
    if not calendar_share.set_scope(int(g._auth_user["id"]), d.get("scope") or ""):
        return jsonify({"error": "共享范围只能是 off 或 friends"}), 400
    return jsonify({"ok": True, "scope": calendar_share.scope_of(int(g._auth_user["id"]))})


@bp.post("/api/calendar/share/link")
def api_calendar_share_link():
    d = request.get_json(silent=True) or {}
    link = calendar_share.create_link(int(g._auth_user["id"]), d.get("days") or 14)
    db.add_audit(0, "calendar", "生成日历只读链接",
                 {"days": link.get("days")}, uid=int(g._auth_user["id"]))
    return jsonify({"ok": True, "link": link})


@bp.delete("/api/calendar/share/link/<int:sid>")
def api_calendar_share_link_revoke(sid):
    ok = calendar_share.revoke(int(g._auth_user["id"]), sid)
    if not ok:
        return jsonify({"error": "链接不存在或已撤销"}), 404
    db.add_audit(0, "calendar", "撤销日历只读链接", {"share_id": int(sid)},
                 uid=int(g._auth_user["id"]))
    return jsonify({"ok": True})


@bp.get("/api/calendar/friend/<int:uid>")
def api_calendar_friend(uid):
    """好友日历（只读，仅日期/标题/状态）。"""
    start, end, _month = _month_range(request.args.get("month"))
    data = calendar_share.friend_calendar(int(g._auth_user["id"]), uid, start, end)
    if not data:
        return jsonify({"error": "对方没有共享日历，或你们还不是好友"}), 403
    return jsonify(data)


@bp.get("/api/notifications")
def api_notifications():
    """铃铛下拉 / 全部通知页共用：未读数 + 分页列表。

    R4：新增 `offset` / `kind` / `experiment_id`，返回 `total`（当前筛选下的总数），
    默认行为与旧版一致（最近 20 条、数组结构不变）。
    """
    uid = g._auth_user["id"]
    try:
        limit = max(1, min(50, int(request.args.get("limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    try:
        offset = max(0, int(request.args.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    unread_only = request.args.get("unread") == "1"
    kind = (request.args.get("kind") or "").strip()
    try:
        experiment_id = int(request.args.get("experiment_id") or 0) or None
    except (TypeError, ValueError):
        experiment_id = None
    rows = db.list_notifications(uid=uid, limit=limit, offset=offset,
                                 unread_only=unread_only, kind=kind,
                                 experiment_id=experiment_id)
    return jsonify({"unread": db.unread_notification_count(uid=uid), "items": rows,
                    "total": db.count_notifications(uid=uid, unread_only=unread_only,
                                                    kind=kind, experiment_id=experiment_id),
                    "offset": offset})


@bp.get("/api/notifications/count")
def api_notifications_count():
    return jsonify({"unread": db.unread_notification_count(uid=g._auth_user["id"])})


@bp.post("/api/notifications/read")
def api_notifications_read():
    """单条或全部标记已读：{ids:[1,2]} 或空 body 表示全部。"""
    uid = g._auth_user["id"]
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids")
    if ids:
        try:
            ids = [int(x) for x in ids][:200]
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "ids 不合法"}), 400
    db.mark_notifications_read(uid=uid, ids=ids or None)
    return jsonify({"ok": True, "unread": db.unread_notification_count(uid=uid)})
