"""云文档导出：把实验报告发布到飞书 / 腾讯文档 / 企业微信 / 钉钉的在线文档。

设计要点
--------
- 只依赖已安装的 ``requests``，不引入各平台 SDK；
- 四家平台各一个适配函数，统一入口 ``publish(eid, provider)``；
- 凭据存在用户级配置 ``cloud_docs.<provider>``，敏感字段由 config.py 加密落盘；
- 任何失败都抛 ``CloudDocError``（用户可读、已脱敏），路由层负责转成 4xx，
  绝不把 Token 写进日志 / 响应；
- 正文统一取 ``report.markdown(report.build(eid))``，与「导出 Markdown」完全一致。

平台接口（2026-12 官方文档）
---------------------------
- 飞书：tenant_access_token → 上传 Markdown 到云空间 → 创建导入任务 → 轮询任务，
  得到 docx 链接。需要应用具备 ``drive:drive`` 权限，并配置目标文件夹 token。
- 腾讯文档：需要用户 OAuth 的 Access-Token / Open-Id / Client-Id 三元组；
  先 ``POST /openapi/drive/v2/files`` 新建在线文档，再
  ``POST /openapi/doc/v3/{fileId}:batchUpdate`` 插入正文。
- 企业微信：corpid + corpsecret 换 access_token；``wedoc/create_doc`` 新建文档，
  ``wedoc/document/batch_update`` 插入正文。
- 钉钉：appKey + appSecret 换 accessToken；``/v1.0/doc/workspaces/{id}/docs``
  新建知识库文档，``/v1.0/doc/suites/documents/{docKey}/overwriteContent`` 覆写正文。

腾讯文档与钉钉的凭据/空间 ID 需要先在各自开放平台创建应用并授权，属于部署侧配置；
本模块只负责调用，不做 OAuth 授权流程。
"""
from __future__ import annotations

import json
import logging
import re
import time

import requests

import config
from core import crypto, db, report

log = logging.getLogger("rekit.clouddocs")

_TIMEOUT = 20
_POLL_ATTEMPTS = 30          # 飞书导入任务轮询：最多约 45 秒
_POLL_INTERVAL = 1.5
_MAX_BODY = 60000            # 单次写入正文上限，超出截断并注明（各平台限制不同）
_PLATFORM_TITLE_MAX = 36     # 腾讯文档标题上限 36 字
_FEISHU_FOLDER_REQUIRED = (
    "飞书导出需要「目标文件夹 token」：新建一个飞书群，把应用加为群机器人"
    "（应用需先在开放平台添加「机器人」能力并发布），再把目标文件夹分享给该群并设为"
    "可编辑；或在文件夹 ... → ...更多 → 添加文档应用。然后从文件夹链接 /drive/folder/ "
    "后复制 fld 开头的 token 填到设置页（也可直接粘贴整个链接）。"
)

PROVIDERS = {
    "feishu": {
        "label": "飞书云文档",
        "short": "飞书",
        "help": "在飞书开放平台创建「企业自建应用」：①「权限管理 → 应用身份权限」开通 "
                "drive:drive（或 docs:document.media:upload）；②「添加应用能力」加「机器人」；"
                "③「版本管理与发布」创建版本并发布、管理员审核通过。然后新建一个飞书群，"
                "把应用加为群机器人（不是自定义机器人），把目标文件夹分享给该群并设为可编辑"
                "（也可在文件夹 ... → ...更多 → 添加文档应用）。最后从文件夹链接 /drive/folder/ "
                "后复制 fld 开头的 token 填到下面。",
        "fields": [
            {"key": "app_id", "label": "App ID", "placeholder": "cli_xxx"},
            {"key": "app_secret", "label": "App Secret", "secret": True},
            {"key": "folder_token", "label": "目标文件夹 token（必填）",
             "placeholder": "fldcn...（从文件夹链接复制）"},
        ],
    },
    "tencent": {
        "label": "腾讯文档",
        "short": "腾讯文档",
        "help": "在腾讯文档开放平台创建应用后，用 OAuth 授权换 Access-Token / Open-Id；"
                "Token 有效期 30 天，过期后重新填写即可。",
        "fields": [
            {"key": "client_id", "label": "Client ID", "placeholder": "应用唯一标识"},
            {"key": "access_token", "label": "Access Token", "secret": True},
            {"key": "open_id", "label": "Open ID", "placeholder": "用户唯一标识"},
            {"key": "folder_id", "label": "目标文件夹 ID（可选，留空=根目录）",
             "placeholder": "/"},
        ],
    },
    "wecom": {
        "label": "企业微信文档",
        "short": "企业微信",
        "help": "在企业微信管理后台创建自建应用，拿到 corpid 与应用 Secret；"
                "应用需有文档权限。",
        "fields": [
            {"key": "corp_id", "label": "企业 ID（corpid）", "placeholder": "wwxxx"},
            {"key": "corp_secret", "label": "应用 Secret", "secret": True},
            {"key": "doc_type", "label": "文档类型（3=文档，4=表格）",
             "placeholder": "3", "type": "number"},
        ],
    },
    "dingtalk": {
        "label": "钉钉文档",
        "short": "钉钉",
        "help": "在钉钉开放平台创建企业内部应用，开通知识库/文档权限；"
                "知识库 ID 与操作人 userId 在钉钉文档空间里获取。",
        "fields": [
            {"key": "app_key", "label": "AppKey", "placeholder": "dingxxx"},
            {"key": "app_secret", "label": "AppSecret", "secret": True},
            {"key": "workspace_id", "label": "知识库 ID", "placeholder": "知识库空间 ID"},
            {"key": "operator_id", "label": "操作人 userId", "placeholder": "钉钉 userId"},
        ],
    },
}

# 需要加密落盘的字段（与 config.py 共用同一份定义，避免两处漂移）
SECRET_FIELDS = config.CLOUD_DOC_SECRET_FIELDS

_DEFAULTS = {
    "feishu": {"enabled": False, "app_id": "", "app_secret": "", "folder_token": "",
               "api_base": "https://open.feishu.cn/open-apis"},
    "tencent": {"enabled": False, "client_id": "", "client_secret": "",
                "access_token": "", "refresh_token": "", "open_id": "",
                "folder_id": "", "api_base": "https://docs.qq.com"},
    "wecom": {"enabled": False, "corp_id": "", "corp_secret": "", "doc_type": 3,
              "api_base": "https://qyapi.weixin.qq.com"},
    "dingtalk": {"enabled": False, "app_key": "", "app_secret": "", "workspace_id": "",
                 "operator_id": "", "doc_type": "doc", "data_type": "markdown",
                 "api_base": "https://api.dingtalk.com"},
}


class CloudDocError(RuntimeError):
    """云文档导出失败（消息可直接展示给用户）。"""


def provider_ids():
    return list(PROVIDERS)


def _cfg(uid=None):
    raw = (config.load_config(uid).get("cloud_docs") or {})
    out = {}
    for pid, defaults in _DEFAULTS.items():
        item = dict(defaults)
        item.update({k: v for k, v in (raw.get(pid) or {}).items() if v is not None})
        out[pid] = item
    return out


def _mask(value):
    return config.mask_secret(str(value or ""))


def status(uid=None):
    """给设置页/接口用的脱敏状态。"""
    cfg = _cfg(uid)
    rows = []
    for pid, meta in PROVIDERS.items():
        cur = cfg[pid]
        fields = []
        for f in meta["fields"]:
            value = cur.get(f["key"], "")
            fields.append({"key": f["key"], "label": f["label"],
                           "placeholder": f.get("placeholder", ""),
                           "type": f.get("type", "text"),
                           "secret": bool(f.get("secret")),
                           "value": _mask(value) if f.get("secret") else str(value or ""),
                           "filled": bool(str(value or "").strip())})
        rows.append({"id": pid, "label": meta["label"], "short": meta["short"],
                     "help": meta["help"], "enabled": bool(cur.get("enabled")),
                     "configured": bool(cur.get("enabled")) and _ready(pid, cur),
                     "fields": fields})
    return rows


def _ready(pid, item):
    """只判断「填写完整」，不发起网络请求。"""
    need = {"feishu": ("app_id", "app_secret", "folder_token"),
            "tencent": ("client_id", "access_token", "open_id"),
            "wecom": ("corp_id", "corp_secret"),
            "dingtalk": ("app_key", "app_secret", "workspace_id", "operator_id")}[pid]
    return all(str(item.get(k) or "").strip() for k in need)


def save_config(uid, patch):
    """保存设置页提交的凭据；掩码值表示「保持原值」。"""
    patch = patch or {}
    current = _cfg(uid)
    out = {}
    for pid in PROVIDERS:
        if pid not in patch:
            continue
        if not isinstance(patch[pid], dict):
            raise CloudDocError("配置格式不正确")
        item = dict(current[pid])
        incoming = patch[pid]
        if "enabled" in incoming:
            item["enabled"] = bool(incoming["enabled"])
        for meta in PROVIDERS[pid]["fields"]:
            key = meta["key"]
            if key not in incoming:
                continue
            value = incoming[key]
            if meta.get("secret"):
                value = str(value or "").strip()
                if not value or "*" in value:
                    continue        # 空 / 掩码：保持旧值
                crypto.remember_secret(value)
            elif meta.get("type") == "number":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise CloudDocError("%s的%s需要是数字" % (PROVIDERS[pid]["label"], meta["label"]))
                if value < 0 or value > 1000:
                    raise CloudDocError("%s的%s超出范围" % (PROVIDERS[pid]["label"], meta["label"]))
            else:
                value = str(value or "").strip()[:500]
                if pid == "feishu" and key == "folder_token" and "/folder/" in value:
                    # 允许直接粘贴文件夹网页链接，自动截出 token
                    value = value.split("/folder/", 1)[1].split("?", 1)[0].split("#", 1)[0].strip("/")
            item[key] = value
        if item.get("enabled") and not _ready(pid, item):
            if pid == "feishu" and not str(item.get("folder_token") or "").strip():
                raise CloudDocError(_FEISHU_FOLDER_REQUIRED)
            raise CloudDocError("%s尚未填写完整，无法启用" % PROVIDERS[pid]["label"])
        out[pid] = item
    if out:
        config.save_user_config(uid, {"cloud_docs": out})
    return status(uid)


def test(provider, uid=None):
    """校验凭据可用性；腾讯文档仅检查字段（Token 由腾讯签发，离线无法验证）。"""
    if provider not in PROVIDERS:
        raise CloudDocError("未知的云文档平台：%s" % provider)
    item = _cfg(uid)[provider]
    if provider == "feishu" and not str(item.get("folder_token") or "").strip():
        raise CloudDocError(_FEISHU_FOLDER_REQUIRED)
    if not _ready(provider, item):
        raise CloudDocError("%s尚未填写完整" % PROVIDERS[provider]["label"])
    if provider == "feishu":
        token = _feishu_token(item)
        _feishu_folder_meta(item, token, item["folder_token"])
        _feishu_check_write(item, token, item["folder_token"])
        return "飞书应用凭据、文件夹读取与写入权限均可用"
    if provider == "wecom":
        _wecom_token(item)
        return "企业微信应用凭据可用"
    if provider == "dingtalk":
        _dingtalk_token(item)
        return "钉钉应用凭据可用"
    return "字段完整；腾讯文档 Token 由 OAuth 授权签发，导出时再做真实校验"


def publish(eid, provider, uid=None):
    """把实验报告发布到指定云文档，返回 {url, title, provider, label}。"""
    if provider not in PROVIDERS:
        raise CloudDocError("未知的云文档平台：%s" % provider)
    exp = db.get_experiment(int(eid), uid=uid)
    if not exp:
        raise CloudDocError("实验不存在或无权访问")
    item = _cfg(uid)[provider]
    if not item.get("enabled"):
        raise CloudDocError("%s未启用：请先在设置页填写凭据并勾选启用"
                            % PROVIDERS[provider]["label"])
    if provider == "feishu" and not str(item.get("folder_token") or "").strip():
        raise CloudDocError(_FEISHU_FOLDER_REQUIRED)
    if not _ready(provider, item):
        raise CloudDocError("%s配置不完整，请到设置页补全" % PROVIDERS[provider]["label"])
    data = report.build(int(eid))
    if not data:
        raise CloudDocError("实验报告还没有内容可导出")
    markdown = report.markdown(data)
    title = _title(exp)
    if provider == "feishu":
        url = _feishu_publish(item, title, markdown)
    elif provider == "tencent":
        url = _tencent_publish(item, title, markdown)
    elif provider == "wecom":
        url = _wecom_publish(item, title, markdown)
    else:
        url = _dingtalk_publish(item, title, markdown)
    db.add_audit(int(eid), "report", "导出到%s" % PROVIDERS[provider]["label"],
                 {"provider": provider, "url": url, "chars": len(markdown)},
                 decision="已导出", uid=uid)
    log.info("[clouddocs] 实验 #%s 已导出到 %s", eid, provider)
    return {"provider": provider, "label": PROVIDERS[provider]["label"],
            "title": title, "url": url}


# ---------------- 通用小工具 ----------------

def _base(item, default):
    return str(item.get("api_base") or default).rstrip("/")


def _title(exp):
    raw = str(exp.get("title") or ("实验 #%s" % exp.get("id"))).replace("\n", " ").strip()
    return (raw or "实验报告")[:60]


def _safe_name(title):
    return "".join(c for c in title if c not in '\\/:*?"<>|').strip() or "experiment-report"


def _body(markdown):
    body = str(markdown or "")
    if len(body) > _MAX_BODY:
        body = body[:_MAX_BODY] + "\n\n> 正文过长，已截断；完整报告请从实验页导出 Markdown。"
    return body


def _plain_markdown(markdown):
    """把 Markdown 转成可读的纯文本（腾讯/企业微信的正文接口只收纯文本）。

    不做完整解析：去掉标题 / 强调 / 行内代码标记，链接保留为「文字（地址）」，
    代码块按原文保留，表格转空格；目标是「打开文档能直接读」，不是精确排版。
    """
    text = _body(markdown)
    text = re.sub(r"^```[^\n]*$", "", text, flags=re.M)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1（\2）", text)
    text = re.sub(r"(\*\*|__)(.*?)\1", r"\2", text, flags=re.S)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = re.sub(r"^\s*[-*+]\s+", "• ", text, flags=re.M)
    text = re.sub(r"^\s*>\s?", "", text, flags=re.M)
    text = text.replace("|", "  ")
    text = re.sub(r"^-{3,}\s*$", "─" * 30, text, flags=re.M)
    return text.strip()


def _request(method, url, provider, **kw):
    try:
        return requests.request(method, url, timeout=_TIMEOUT, **kw)
    except requests.RequestException as exc:
        raise CloudDocError("连接%s失败：%s" % (PROVIDERS[provider]["short"],
                                               crypto.redact(str(exc))))


_FEISHU_SCOPE_HINT = (
    "飞书应用缺少云空间权限（code 99991672）：请到飞书开放平台 → 应用 → 权限管理 → "
    "「应用身份权限」开通 drive:drive（或 docs:document.media:upload），再到"
    "「版本管理与发布」创建版本并发布；企业自建应用还需管理员审核通过，"
    "且应用可用范围要包含当前用户。仅勾选权限但不发布版本不会生效。"
)


def _feishu_hint(data):
    """把飞书常见错误码翻译成「下一步做什么」，避免用户对着英文报错猜。"""
    if not isinstance(data, dict):
        return ""
    code = data.get("code")
    if code == 99991672:
        return _FEISHU_SCOPE_HINT
    if code in (99991663, 99991661, 10003, 10014):
        return ("飞书应用凭据无效（code %s）：请检查 App ID / App Secret，"
                "并确认应用已发布、未被停用。" % code)
    if code == 91204:
        return ("飞书拒绝访问该文件夹（91204）：应用没有这个文件夹的权限。请给应用添加「机器人」"
                "能力并发布，新建群把应用加为群机器人，再把目标文件夹分享给该群（可编辑）；"
                "或在文件夹 ... → ...更多 → 添加文档应用。若文件夹在 my.feishu.cn 个人空间，"
                "请确认它与应用属于同一团队/企业。")
    if code in (1061004, 1061005, 1061045):
        return ("飞书没有目标文件夹权限（code %s）：请确认①应用已添加「机器人」能力并发布；"
                "②目标文件夹已分享给包含该应用机器人的群组（可编辑），或用文件夹 ... → ...更多 "
                "→ 添加文档应用；③设置页的目标文件夹 token 与这个文件夹一致。"
                "token 在文件夹链接 /drive/folder/ 后面。" % code)
    return ""


def _feishu_guard(data, what):
    hint = _feishu_hint(data)
    if hint:
        raise CloudDocError(hint)
    code = data.get("code") if isinstance(data, dict) else None
    if code not in (None, 0):
        _raise("feishu", what, data.get("msg") or data.get("message"))


def _json_response(resp, provider, what):
    if resp.status_code >= 400:
        text = crypto.redact((resp.text or "")[:500])
        if provider == "feishu":
            try:
                data = resp.json()
            except ValueError:
                data = None
            hint = _feishu_hint(data)
            if hint:
                raise CloudDocError(hint)
        raise CloudDocError("%s%s失败（HTTP %s）：%s" % (
            PROVIDERS[provider]["short"], what, resp.status_code, text))
    try:
        return resp.json()
    except ValueError:
        raise CloudDocError("%s%s返回的不是 JSON：%s" % (
            PROVIDERS[provider]["short"], what, crypto.redact((resp.text or "")[:200])))


def _raise(provider, what, message):
    raise CloudDocError("%s%s失败：%s" % (PROVIDERS[provider]["short"], what,
                                          crypto.redact(str(message or "未知错误"))))


# ---------------- 飞书 ----------------

def _feishu_token(item):
    base = _base(item, "https://open.feishu.cn/open-apis")
    data = _json_response(_request(
        "POST", base + "/auth/v3/tenant_access_token/internal", "feishu",
        json={"app_id": item["app_id"], "app_secret": item["app_secret"]}), "feishu", "鉴权")
    _feishu_guard(data, "鉴权")
    token = data.get("tenant_access_token")
    if not token:
        _raise("feishu", "鉴权", data.get("msg") or data.get("message"))
    crypto.remember_secret(token)
    return token


_FEISHU_JOB_ERRORS = {
    104: "租户云空间容量不足，请清理云空间后重试",
    105: "目标文件夹节点太多，请换一个文件夹",
    108: "飞书处理超时，请稍后重试",
    110: "应用没有目标文档/文件夹权限，请把应用加为文件夹协作者（可编辑）",
    115: "导入文件过大，请缩短报告或换一个文件夹",
    116: "应用没有导入到该文件夹的权限：请为应用添加机器人能力，并把文件夹分享给含该机器人的群组，授予编辑权限",
    117: "目标文件夹已被删除，请重新选择文件夹",
    118: "文件后缀与导入类型不一致，请升级程序后重试",
    119: "目标文件夹不存在，请检查文件夹 token",
    120: "文件类型与目标文档类型不匹配",
    121: "上传文件已过期（有效期 5 分钟），请重试",
    129: "文件格式损坏，请从实验页重新导出",
    7000: "文档块数量超过飞书上限，请缩短报告",
    7001: "文档块层级超过飞书上限",
    7002: "文档块大小超过飞书上限",
}


def _feishu_job_error(status, detail=""):
    hint = _FEISHU_JOB_ERRORS.get(status)
    if hint:
        return "%s（任务状态 %s）" % (hint, status)
    return "导入失败（任务状态 %s）：%s" % (status, detail or "未知原因")


def _feishu_folder_meta(item, token, folder_token):
    base = _base(item, "https://open.feishu.cn/open-apis")
    data = _json_response(_request(
        "GET", base + "/drive/explorer/v2/folder/%s/meta" % folder_token, "feishu",
        headers={"Authorization": "Bearer " + token}), "feishu", "检查目标文件夹")
    _feishu_guard(data, "检查目标文件夹")
    return data.get("data") or {}


def _feishu_check_write(item, token, folder_token):
    """在目标文件夹里建一个临时空文件夹再删掉，确认应用有「可编辑」权限。

    只查 folder meta 只能证明能读；飞书导入文档要求可编辑。用户经常只把文件夹
    以「可阅读」分享给应用，结果测试通过、导出却报 116。
    """
    base = _base(item, "https://open.feishu.cn/open-apis")
    headers = {"Authorization": "Bearer " + token}
    try:
        created = _json_response(_request(
            "POST", base + "/drive/v1/files/create_folder", "feishu", headers=headers,
            json={"name": ".rekit-permission-check", "folder_token": folder_token}),
            "feishu", "检查文件夹写入权限")
    except CloudDocError as exc:
        text = str(exc)
        if any(code in text for code in ("1061004", "1061045", "1063001")):
            raise CloudDocError(
                "飞书文件夹只有阅读权限：应用能打开但无法写入。请把文件夹分享给包含应用机器人的"
                "群组，并把权限设为「可编辑」或「可管理」；如果用的是链接分享，请选"
                "「组织内获得链接的人可编辑」，只读链接不够。")
        raise
    code = created.get("code") if isinstance(created, dict) else None
    if code in (1061004, 1061045, 1063001):
        raise CloudDocError(
            "飞书文件夹只有阅读权限：应用能打开但无法写入。请把文件夹分享给包含应用机器人的"
            "群组，并把权限设为「可编辑」或「可管理」；如果用的是链接分享，请选"
            "「组织内获得链接的人可编辑」，只读链接不够。")
    _feishu_guard(created, "检查文件夹写入权限")
    tmp = (created.get("data") or {}).get("token") if isinstance(created.get("data"), dict) else None
    if tmp:
        try:
            _request("DELETE", base + "/drive/v1/files/%s?type=folder" % tmp,
                     "feishu", headers=headers)
        except CloudDocError:
            pass                      # 清理失败不影响结论
    return True


def _feishu_publish(item, title, markdown):
    base = _base(item, "https://open.feishu.cn/open-apis")
    token = _feishu_token(item)
    folder = str(item.get("folder_token") or "").strip()
    _feishu_folder_meta(item, token, folder)       # 先确认 token 有效且有权限
    headers = {"Authorization": "Bearer " + token}
    blob = markdown.encode("utf-8")
    filename = _safe_name(title) + ".md"
    upload = _json_response(_request(
        "POST", base + "/drive/v1/medias/upload_all", "feishu", headers=headers,
        data={"file_name": filename, "parent_type": "ccm_import_open",
              "size": str(len(blob)),
              # 导入场景必填：告诉飞书要导入成 docx、源文件后缀是 md
              "extra": json.dumps({"obj_type": "docx", "file_extension": "md"})},
        files={"file": (filename, blob, "text/markdown")}), "feishu", "上传文件")
    _feishu_guard(upload, "上传文件")
    file_token = upload.get("data", {}).get("file_token") if isinstance(upload.get("data"), dict) else upload.get("file_token")
    if not file_token:
        _raise("feishu", "上传文件", upload.get("msg") or upload.get("message"))
    payload = {"file_extension": "md", "file_token": file_token, "type": "docx",
               "file_name": title,
               "point": {"mount_type": 1, "mount_key": folder}}
    created = _json_response(_request(
        "POST", base + "/drive/v1/import_tasks", "feishu",
        headers=headers, json=payload), "feishu", "创建导入任务")
    _feishu_guard(created, "创建导入任务")
    ticket = (created.get("data") or {}).get("ticket") if isinstance(created.get("data"), dict) else created.get("ticket")
    if not ticket:
        _raise("feishu", "创建导入任务", created.get("msg") or created.get("message"))
    for _ in range(_POLL_ATTEMPTS):
        time.sleep(_POLL_INTERVAL)
        result = _json_response(_request(
            "GET", base + "/drive/v1/import_tasks/" + ticket, "feishu",
            headers=headers), "feishu", "查询导入任务")
        _feishu_guard(result, "查询导入任务")
        body = result.get("data") if isinstance(result.get("data"), dict) else {}
        # 飞书返回 {"data": {"result": {"job_status": 0, "url": ...}}}，
        # 兼容旧版/文档示例中直接放 data 下的写法。
        job = body.get("result") if isinstance(body.get("result"), dict) else body
        try:
            job_status = int(job.get("job_status"))
        except (TypeError, ValueError):
            job_status = None
        if job_status == 0:
            doc_token = job.get("token") or ""
            url = job.get("url") or ("https://feishu.cn/docx/%s" % doc_token if doc_token else "")
            if url:
                return url
            _raise("feishu", "导入文档", "任务成功但没有返回文档链接")
        if job_status in (1, 2):        # 初始化 / 处理中，继续等
            continue
        if job_status is not None:
            _raise("feishu", "导入文档", _feishu_job_error(job_status, job.get("job_error_msg")))
    _raise("feishu", "导入文档", "等待超时，请稍后在飞书云空间确认")


# ---------------- 腾讯文档 ----------------

def _tencent_headers(item):
    return {"Access-Token": item["access_token"], "Client-Id": item["client_id"],
            "Open-Id": item["open_id"]}


def _tencent_ret(data, provider, what):
    if not isinstance(data, dict) or data.get("ret") != 0:
        _raise(provider, what, (data or {}).get("msg") if isinstance(data, dict) else data)
    return data.get("data") or {}


def _tencent_publish(item, title, markdown):
    base = _base(item, "https://docs.qq.com")
    headers = _tencent_headers(item)
    form = {"type": "doc", "title": title[:_PLATFORM_TITLE_MAX]}
    folder = str(item.get("folder_id") or "").strip()
    if folder:
        form["folderID"] = folder
    created = _tencent_ret(_json_response(_request(
        "POST", base + "/openapi/drive/v2/files", "tencent",
        headers=headers, data=form), "tencent", "新建文档"), "tencent", "新建文档")
    file_id = created.get("ID") or created.get("id")
    url = created.get("url") or ""
    if not file_id:
        _raise("tencent", "新建文档", "没有返回文档 ID")
    updated = _json_response(_request(
        "POST", base + "/openapi/doc/v3/%s:batchUpdate" % file_id, "tencent",
        headers={**headers, "Content-Type": "application/json"},
        json={"requests": [{"insertText": {"text": _plain_markdown(markdown),
                                           "location": {"index": 1}}}]}),
        "tencent", "写入正文")
    if isinstance(updated, dict) and updated.get("ret") not in (None, 0):
        _raise("tencent", "写入正文", updated.get("msg"))
    return url or ("https://docs.qq.com/doc/%s" % file_id)


# ---------------- 企业微信 ----------------

def _wecom_token(item):
    base = _base(item, "https://qyapi.weixin.qq.com")
    data = _json_response(_request(
        "GET", base + "/cgi-bin/gettoken", "wecom",
        params={"corpid": item["corp_id"], "corpsecret": item["corp_secret"]}),
        "wecom", "获取 access_token")
    token = data.get("access_token")
    if not token:
        _raise("wecom", "获取 access_token", data.get("errmsg") or data.get("errcode"))
    crypto.remember_secret(token)
    return token


def _wecom_publish(item, title, markdown):
    base = _base(item, "https://qyapi.weixin.qq.com")
    token = _wecom_token(item)
    created = _json_response(_request(
        "POST", base + "/cgi-bin/wedoc/create_doc", "wecom",
        params={"access_token": token},
        json={"doc_type": int(item.get("doc_type") or 3), "doc_name": title}),
        "wecom", "新建文档")
    if created.get("errcode"):
        _raise("wecom", "新建文档", created.get("errmsg"))
    docid = created.get("docid")
    url = created.get("url") or ""
    if not docid:
        _raise("wecom", "新建文档", "没有返回 docid")
    updated = _json_response(_request(
        "POST", base + "/cgi-bin/wedoc/document/batch_update", "wecom",
        params={"access_token": token},
        json={"docid": docid,
              "requests": [{"insert_text": {"text": _plain_markdown(markdown),
                                            "location": {"index": 1}}}]}),
        "wecom", "写入正文")
    if updated.get("errcode"):
        _raise("wecom", "写入正文", updated.get("errmsg"))
    return url or ("https://doc.weixin.qq.com/doc/%s" % docid)


# ---------------- 钉钉 ----------------

def _dingtalk_token(item):
    base = _base(item, "https://api.dingtalk.com")
    data = _json_response(_request(
        "POST", base + "/v1.0/oauth2/accessToken", "dingtalk",
        json={"appKey": item["app_key"], "appSecret": item["app_secret"]}),
        "dingtalk", "获取 accessToken")
    token = data.get("accessToken")
    if not token:
        _raise("dingtalk", "获取 accessToken", data.get("message") or data.get("code"))
    crypto.remember_secret(token)
    return token


def _dingtalk_publish(item, title, markdown):
    base = _base(item, "https://api.dingtalk.com")
    token = _dingtalk_token(item)
    headers = {"x-acs-dingtalk-access-token": token,
               "Content-Type": "application/json"}
    workspace = str(item.get("workspace_id") or "").strip()
    operator = str(item.get("operator_id") or "").strip()
    created = _json_response(_request(
        "POST", base + "/v1.0/doc/workspaces/%s/docs" % workspace, "dingtalk",
        headers=headers, json={"docType": str(item.get("doc_type") or "doc"),
                               "name": title, "operatorId": operator}),
        "dingtalk", "新建文档")
    doc_key = created.get("docKey") or created.get("doc_key")
    url = created.get("url") or ""
    if not doc_key:
        _raise("dingtalk", "新建文档", created.get("message") or "没有返回 docKey")
    updated = _json_response(_request(
        "POST", base + "/v1.0/doc/suites/documents/%s/overwriteContent" % doc_key,
        "dingtalk", headers=headers,
        params={"operatorId": operator},
        json={"content": _body(markdown),
              "dataType": str(item.get("data_type") or "markdown")}),
        "dingtalk", "写入正文")
    if isinstance(updated, dict) and updated.get("success") is False:
        _raise("dingtalk", "写入正文", updated.get("message") or updated.get("code"))
    return url or ("https://docs.dingtalk.com/i/nodes/%s" % doc_key)
