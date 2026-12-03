"""R4 技能标签：知道该找谁帮忙。

只存在 `users.profile_json.skills` 里，不建表、不建索引——好友上限 200，
筛一遍足够快，也省掉「改标签要同步索引表」的坑。
"""
from __future__ import annotations

import re

from core.storage import db

MAX_SKILLS = 8
MAX_LEN = 16
# 不按空白拆：「SSH 集群」「高斯泼溅 重建」都该是一个标签
_SPLIT_RE = re.compile(r"[,，、;；/|]+")


def normalize(value):
    """把输入（字符串或数组）规范成标签数组。

    返回 (skills, error)。超 8 个或单个超过 16 字直接报错，不静默截断——
    静默截断会让用户以为保存成功了。
    """
    if value is None:
        return [], None
    if isinstance(value, str):
        parts = _SPLIT_RE.split(value)
    elif isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.extend(_SPLIT_RE.split(item))
            else:
                return None, "技能标签只能是文字"
    else:
        return None, "技能标签格式不正确"

    out, seen = [], set()
    for raw in parts:
        tag = str(raw or "").strip()
        if not tag:
            continue
        if len(tag) > MAX_LEN:
            return None, "单个技能标签不能超过 %d 个字：%s" % (MAX_LEN, tag[:MAX_LEN])
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
    if len(out) > MAX_SKILLS:
        return None, "技能标签最多 %d 个" % MAX_SKILLS
    return out, None


def of_profile(profile: dict) -> list:
    """从已取到的 profile 里解析技能标签。

    好友发现页一次会看 10–60 个人，逐个 `get_profile()` 就是 N+1；
    调用方批量把 `users.profile_json` 读出来后用这个函数解析，不再回库。
    """
    profile = profile or {}
    raw = profile.get("skills")
    if isinstance(raw, list):
        return [str(x)[:MAX_LEN] for x in raw if isinstance(x, str) and str(x).strip()][:MAX_SKILLS]
    if isinstance(raw, str) and raw.strip():
        tags, err = normalize(raw)
        if not err:
            return tags
    return []


def of(uid: int) -> list:
    """读某人的技能标签；兼容历史上存成字符串的旧数据。"""
    return of_profile(db.get_profile(int(uid)) or {})


def matches_profile(profile: dict, tag: str) -> bool:
    tag = str(tag or "").strip().lower()
    if not tag:
        return True
    return any(s.lower() == tag for s in of_profile(profile))


def matches(uid: int, tag: str) -> bool:
    tag = str(tag or "").strip().lower()
    if not tag:
        return True
    return any(s.lower() == tag for s in of(uid))
