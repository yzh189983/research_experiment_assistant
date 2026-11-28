"""卡卡高级能力：55 技能配置 / 56 RSI 自进化 / 57 上下文可视化 / 58 SuperAgent 会话路由。

设计原则（与 AI P0 一致）：
- 技能只影响提示词与参数，不自行改代码 / 判据 / 报告。
- RSI 默认关闭，只产出提案，须人工批准后才落地（提示词 / 技能参数），可回滚；
  不绕过权限与可信分级，不改代码、判据与报告结论。
- 上下文快照只记录"卡卡看到什么"，不写入未经核实的结论。
- 话题路由只在同用户、同权限 scope 内进行。
"""
import json
import re
import time

import config
from core import db

# ---------------- 55 卡卡技能 ----------------
# 官方技能市场条目：内置定义。每项是一段可注入 system 的行为说明 + 参数 schema。
# 字段：key / name / desc / category / prompt（注入卡卡 system）/ params（默认值+说明）/ tier
SKILL_MARKET = [
    {
        "key": "metric_watch", "name": "指标异常监测", "category": "监控",
        "desc": "盯指标曲线，连续多步不增长时用自然语言提示，而不只看数字。",
        "prompt": "当验证指标连续多步无增长时，用自然语言说明趋势并给出是否继续观察的建议。",
        "params": {"patience": {"default": 6, "desc": "连续多少步无增长才提示"}},
        "tier": "verified",
    },
    {
        "key": "anomaly_explain", "name": "异常诊断解读", "category": "监控",
        "desc": "运行失败或日志出现 NaN/OOM 时，先给证据行号再给修复建议。",
        "prompt": "发现失败或异常时，先引用日志证据行，再给出可执行的修复建议，不臆测。",
        "params": {"max_suggestions": {"default": 3, "desc": "最多给几条修复建议"}},
        "tier": "verified",
    },
    {
        "key": "hypothesis_review", "name": "假设审视", "category": "实验设计",
        "desc": "写方案时主动检查假设是否可证伪、是否有对照。",
        "prompt": "审视研究假设是否可证伪、是否设置基线与消融，缺失时明确指出。",
        "params": {"strict": {"default": True, "desc": "严格模式：缺对照即判为证据不足"}},
        "tier": "inferred",
    },
    {
        "key": "paper_polish", "name": "论文段落润色", "category": "写作",
        "desc": "总结时输出可直接进论文 Results 的客观段落，带关键数值。",
        "prompt": "写论文结果段落时只陈述实测数值，客观中性的语气，不夸大结论。",
        "params": {"max_chars": {"default": 250, "desc": "段落最多字数"}},
        "tier": "verified",
    },
    {
        "key": "dataset_curator", "name": "数据集管家", "category": "资料",
        "desc": "找数据集时优先官方来源，标注许可与年份范围。",
        "prompt": "整理数据集时优先官方来源，标注许可、年份与下载链接，不确定项标需人工确认。",
        "params": {"prefer_ccfa": {"default": True, "desc": "优先 CCF-A / 中科院一区论文"}},
        "tier": "supported",
    },
    {
        "key": "criteria_guard", "name": "判据守门员", "category": "规范",
        "desc": "在结论前检查判据是否已锁定，未锁定则提醒不能自动判通过。",
        "prompt": "给出结论前先确认预注册判据是否锁定；未锁定时提醒用户，不自动判定通过。",
        "params": {},
        "tier": "verified",
    },
    {
        "key": "concise_mode", "name": "简洁回答", "category": "写作",
        "desc": "让卡卡回答更短，直奔结论与证据。",
        "prompt": "回答保持简洁，2~4 句，先给结论再给证据，不写 Markdown 标题。",
        "params": {"max_sentences": {"default": 4, "desc": "最多几句"}},
        "tier": "inferred",
    },
]

_MARKET_BY_KEY = {s["key"]: s for s in SKILL_MARKET}


def market_list(uid=None):
    """官方技能市场清单（含是否已安装/启用）。"""
    installed = {}
    for s in db.list_kaka_skills(uid=uid):
        cfg = _j(s.get("config_json"), {})
        installed[s["skill_key"]] = {"enabled": s["enabled"], "config": cfg}
    out = []
    for s in SKILL_MARKET:
        row = dict(s)
        row["installed"] = s["key"] in installed
        row["enabled"] = bool(installed[s["key"]]["enabled"]) if s["key"] in installed else False
        row["user_config"] = installed[s["key"]]["config"] if s["key"] in installed else {}
        row["source"] = "builtin"
        out.append(row)
    # 追加从 ClawHub 导入的技能（统一展示，便于开关/卸载）
    for row in db.list_kaka_skills(uid=uid):
        src = str(row.get("source") or "")
        if not src.startswith("clawhub:"):
            continue
        out.append({
            "key": row["skill_key"], "name": row.get("name") or row["skill_key"],
            "category": "ClawHub", "desc": (row.get("description") or "")[:300],
            "prompt": row.get("prompt_text") or "", "params": {}, "tier": "supported",
            "installed": True, "enabled": bool(row["enabled"]), "user_config": {},
            "source": "clawhub", "version": row.get("version") or "",
            "source_url": row.get("source_url") or "",
        })
    return out


def install_skill(skill_key, config=None, uid=None):
    """从官方市场安装/更新一个技能。未知 key 拒绝。"""
    skill = _MARKET_BY_KEY.get(str(skill_key))
    if not skill:
        return {"error": "技能市场里没有这个技能"}
    cfg = _merge_defaults(skill, config or {})
    db.upsert_kaka_skill(skill["key"], enabled=True, config=cfg,
                         source="market:official", uid=uid)
    return {"ok": True, "skill": skill["key"], "config": cfg}


def uninstall_skill(skill_key, uid=None):
    db.delete_kaka_skill(skill_key, uid=uid)
    return {"ok": True}


def set_skill(skill_key, enabled=None, config=None, uid=None):
    """开关 / 改参数；内置市场技能与已安装的 ClawHub 技能都支持。"""
    cur = db.get_kaka_skill(skill_key, uid=uid)
    skill = _MARKET_BY_KEY.get(str(skill_key))
    is_hub = bool(cur and str(cur.get("source") or "").startswith("clawhub:"))
    if not skill and not is_hub:
        return {"error": "未知技能"}
    if skill:
        cfg = _merge_defaults(skill, config if config is not None else (cur["config"] if cur else {}))
    else:
        cfg = config if config is not None else (cur["config"] if cur else {})
    en = bool(enabled) if enabled is not None else (bool(cur["enabled"]) if cur else True)
    if is_hub:
        db.upsert_kaka_skill(skill_key, enabled=en, config=cfg, source=cur["source"],
                             name=cur.get("name") or "", description=cur.get("description") or "",
                             prompt_text=cur.get("prompt_text") or "", version=cur.get("version") or "",
                             source_url=cur.get("source_url") or "", uid=uid)
    else:
        db.upsert_kaka_skill(skill_key, enabled=en, config=cfg,
                             source=cur["source"] if cur else "builtin", uid=uid)
    return {"ok": True, "skill": skill_key, "enabled": en, "config": cfg}


def installed_skills(uid=None):
    """已启用技能，返回注入用的 prompt 与配置（含 ClawHub 导入技能）。"""
    out = []
    for row in db.list_kaka_skills(uid=uid):
        if not row["enabled"]:
            continue
        skill = _MARKET_BY_KEY.get(row["skill_key"])
        if skill:
            cfg = _merge_defaults(skill, _j(row.get("config_json"), {}))
            out.append({"key": skill["key"], "name": skill["name"],
                        "prompt": skill["prompt"], "config": cfg, "tier": skill["tier"],
                        "source": "builtin"})
        elif str(row.get("source") or "").startswith("clawhub:"):
            prompt = (row.get("prompt_text") or row.get("description") or "").strip()
            if prompt:
                out.append({"key": row["skill_key"], "name": row.get("name") or row["skill_key"],
                            "prompt": prompt[:1500], "config": _j(row.get("config_json"), {}),
                            "tier": "supported", "source": "clawhub"})
    return out


def skills_prompt(uid=None, selected_keys=None):
    """把技能拼成 system 注入文本。
    selected_keys=None 表示全部已启用（默认兼容）；列表表示仅注入这些 key。
    只从已启用集合里选，避免注入未启用的技能。
    """
    skills = installed_skills(uid=uid)
    if selected_keys is not None:
        wanted = set(str(k) for k in selected_keys)
        skills = [s for s in skills if s["key"] in wanted]
    if not skills:
        return ""
    lines = ["【本次对话使用的卡卡技能，回答时遵守】"]
    for s in skills:
        lines.append(f"- {s['name']}：{s['prompt']}")
    return "\n".join(lines)


def _merge_defaults(skill, user_cfg):
    out = {}
    for k, spec in (skill.get("params") or {}).items():
        out[k] = spec.get("default")
    if isinstance(user_cfg, dict):
        for k, v in user_cfg.items():
            if k in out:
                out[k] = v
    return out


def _j(value, default):
    if isinstance(value, default.__class__):
        return value
    try:
        return json.loads(value or "") if default is not None else default
    except Exception:
        return default


# ---------------- 56 RSI 自进化 ----------------
# 闭环：经验采集 → 提炼提案 → 人工批准 → 真正落到提示词 / 技能参数 → 可回滚。
# 边界不变：只改回答方式与技能参数，不改代码、判据、报告结论。
RSI_CONFIG_DEFAULT = {"enabled": False, "window": 50, "min_samples": 5}
RSI_APPLIED_LIMIT = 8          # 同时生效的偏好条数上限，防止提示词越堆越长
RSI_APPLIED_MAXLEN = 160       # 单条偏好注入 system 时的字数上限
_RSI_FORBIDDEN = ("修改代码", "改判据", "删除文件", "跳过核验", "忽略权限")


def _rsi_uid(uid=None):
    if uid is not None:
        return int(uid)
    cur = config.current_uid()
    return int(cur) if cur is not None else 1


def _rsi_raw(uid=None):
    u = _rsi_uid(uid)
    prof = db.get_profile(u) or {}
    rsi = prof.get("rsi")
    return (dict(rsi) if isinstance(rsi, dict) else {}), prof


def _rsi_store(uid=None):
    """配置 + 已生效条目。applied 与 enabled/window 同存 profile["rsi"]。"""
    rsi, prof = _rsi_raw(uid)
    cfg = dict(RSI_CONFIG_DEFAULT)
    cfg.update({k: rsi[k] for k in RSI_CONFIG_DEFAULT if k in rsi})
    cfg["applied"] = [a for a in (rsi.get("applied") or []) if isinstance(a, dict)]
    return cfg, prof


def rsi_config(uid=None):
    cfg, _ = _rsi_store(uid)
    cfg.pop("applied", None)
    return cfg


def set_rsi_config(patch, uid=None):
    u = _rsi_uid(uid)
    rsi, prof = _rsi_raw(u)
    cfg = dict(RSI_CONFIG_DEFAULT)
    cfg.update({k: rsi[k] for k in RSI_CONFIG_DEFAULT if k in rsi})
    for k in RSI_CONFIG_DEFAULT:
        if isinstance(patch, dict) and k in patch:
            cfg[k] = patch[k]
    cfg["enabled"] = bool(cfg["enabled"])
    try:
        cfg["window"] = max(5, min(500, int(cfg.get("window") or 50)))
        cfg["min_samples"] = max(1, min(500, int(cfg.get("min_samples") or 5)))
    except (TypeError, ValueError):
        cfg["window"], cfg["min_samples"] = 50, 5
    rsi.update(cfg)              # 保留 applied
    prof["rsi"] = rsi
    db.save_profile(u, prof)
    return dict(cfg)


def record_experience(behavior, context="", feedback="", outcome="", message_id=0, uid=None):
    """记录一次卡卡行为。RSI 关闭时也轻量记录，便于开启后立即有样本可用。"""
    try:
        return db.add_rsi_experience(behavior, context, feedback, outcome,
                                     message_id=message_id, uid=uid)
    except Exception:
        return None


def record_feedback(message_id, feedback, context="", uid=None):
    """反馈写回同一条回答的经验行；没有就先建一条，避免重复计数。"""
    if not message_id:
        return record_experience("answer", context=context, feedback=feedback, uid=uid)
    if db.update_rsi_experience_feedback(message_id, feedback, uid=uid):
        return True
    return record_experience("answer", context=context, feedback=feedback,
                             outcome="user_feedback", message_id=message_id, uid=uid)


def applied_rules(uid=None):
    """当前真正生效的改进：提示词偏好与已落地的技能参数。"""
    cfg, _ = _rsi_store(uid)
    out = []
    for a in cfg["applied"][-RSI_APPLIED_LIMIT:]:
        out.append({
            "proposal_id": int(a.get("proposal_id") or 0),
            "category": a.get("category") or "prompt",
            "target_key": a.get("target_key") or "kaka.system",
            "text": (a.get("new_value") or "")[:RSI_APPLIED_MAXLEN],
            "applied_at": a.get("applied_at") or 0,
        })
    return out


def rsi_prompt(uid=None):
    """把已生效改进拼成 system 片段。没有生效项返回空串，不改动原有提示词。"""
    rules = [r for r in applied_rules(uid=uid) if r["text"].strip()]
    if not rules:
        return ""
    lines = ["【已生效的回答偏好（来自你批准过的自进化提案，必须遵守）】"]
    for r in rules:
        lines.append(f"- {r['text'].strip()}")
    return "\n".join(lines)


def _parse_scalar(raw):
    s = str(raw).strip()
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    if s.lower() in ("true", "false"):
        return s.lower() == "true"
    return s


def _save_applied(uid, entries):
    u = _rsi_uid(uid)
    rsi, prof = _rsi_raw(u)
    rsi["applied"] = entries[-RSI_APPLIED_LIMIT:]
    prof["rsi"] = rsi
    db.save_profile(u, prof)


def _upsert_applied(uid, entry):
    cfg, _ = _rsi_store(uid)
    pid = int(entry.get("proposal_id") or 0)
    entries = [a for a in cfg["applied"] if int(a.get("proposal_id") or 0) != pid]
    entries.append(entry)
    _save_applied(uid, entries)


def _drop_applied(uid, proposal_id):
    cfg, _ = _rsi_store(uid)
    pid = int(proposal_id or 0)
    kept, dropped = [], None
    for a in cfg["applied"]:
        if int(a.get("proposal_id") or 0) == pid:
            dropped = a
        else:
            kept.append(a)
    if dropped is not None:
        _save_applied(uid, kept)
    return dropped


def _write_skill_config(skill_key, conf, uid):
    cur = db.get_kaka_skill(skill_key, uid=uid)
    if not cur:
        return False
    db.upsert_kaka_skill(skill_key, enabled=bool(cur.get("enabled", True)), config=conf,
                         source=cur.get("source") or "builtin",
                         name=cur.get("name") or "", description=cur.get("description") or "",
                         prompt_text=cur.get("prompt_text") or "", version=cur.get("version") or "",
                         source_url=cur.get("source_url") or "", uid=uid)
    return True


def apply_proposal(proposal, uid=None):
    """把提案真正落地。返回 (ok, message)。

    - prompt / retrieval：写进 profile 的 applied 列表，由 rsi_prompt 注入 system
    - skill_param：写进对应技能配置（如 metric_watch.patience），监控真会读
    幂等：同一提案重复批准只保留一份。
    """
    u = _rsi_uid(uid)
    pid = int(proposal.get("id") or 0)
    cat = (proposal.get("category") or "prompt").strip()
    target = (proposal.get("target_key") or "kaka.system").strip()
    new_value = (proposal.get("new_value") or "").strip()
    if not pid:
        return False, "提案无效"
    if not new_value:
        return False, "提案没有可落地的新值"
    for bad in _RSI_FORBIDDEN:
        if bad in new_value:
            return False, f"提案内容触碰安全边界（{bad}），拒绝落地"
    entry = {"proposal_id": pid, "category": cat, "target_key": target,
             "new_value": new_value[:RSI_APPLIED_MAXLEN * 2], "applied_at": time.time()}
    if cat == "skill_param":
        if "." not in target:
            return False, f"技能参数键应为 <skill>.<param>：{target}"
        skill_key, param = target.split(".", 1)
        cur = db.get_kaka_skill(skill_key, uid=u)
        if not cur:
            return False, f"技能 {skill_key} 未安装，无法落地参数"
        conf = dict(cur.get("config") or {})
        entry.update({"skill_key": skill_key, "param": param, "old_value": conf.get(param)})
        conf[param] = _parse_scalar(new_value)
        if not _write_skill_config(skill_key, conf, u):
            return False, f"技能 {skill_key} 写入失败"
    _upsert_applied(u, entry)
    return True, "已生效"


def revert_proposal(proposal, uid=None):
    """撤销一条已生效提案：提示词偏好直接移除，技能参数还原为落地前的值。"""
    u = _rsi_uid(uid)
    pid = int(proposal.get("id") or 0)
    entry = _drop_applied(u, pid)
    if not entry:
        return True, "没有生效中的改动"
    if entry.get("category") == "skill_param" and entry.get("skill_key"):
        cur = db.get_kaka_skill(entry["skill_key"], uid=u)
        if cur:
            conf = dict(cur.get("config") or {})
            param = entry.get("param") or ""
            if entry.get("old_value") is None:
                conf.pop(param, None)
            else:
                conf[param] = entry["old_value"]
            _write_skill_config(entry["skill_key"], conf, u)
    return True, "已回滚"


def _proposal_exists(target_key, title, uid):
    return db.has_rsi_proposal(target_key, title, uid=uid)


def _llm_proposal(exps, uid):
    """让卡卡模型从真实反馈里提炼一条回答准则；不可用时返回 None 走规则版。"""
    try:
        from core.agent import kaka as _kaka
        if not _kaka._llm_ready():
            return None
        samples = []
        for e in exps[:30]:
            fb = (e.get("feedback") or "none").lower()
            if fb in ("useful", "corrected", "ignored"):
                txt = (e.get("context") or "").strip().replace("\n", " ")[:80]
                if txt:
                    samples.append(f"[{fb}] {txt}")
        if len(samples) < 2:
            return None
        system = (
            "你在帮一个科研实验助手做受限自我改进。根据用户反馈样本，提炼一条可执行的回答准则。\n"
            "只输出 JSON：{\"title\":\"不超过12字\",\"rule\":\"不超过60字\",\"why\":\"一句话依据\"}。\n"
            "rule 只能约束回答方式（措辞、结构、先确认再结论、长度），"
            "不得涉及修改代码、判据、报告结论或权限。"
        )
        data = _kaka._llm_chat([{"role": "user",
                                 "content": "最近反馈样本：\n" + "\n".join(samples[:12])}],
                               system=system, json_mode=True)
        if not isinstance(data, dict):
            return None
        rule = str(data.get("rule") or "").strip()
        title = str(data.get("title") or "").strip() or "回答方式微调"
        why = str(data.get("why") or "").strip() or "由卡卡根据近期反馈提炼"
        if not rule or len(rule) > 80 or len(title) > 16:
            return None
        for bad in _RSI_FORBIDDEN:
            if bad in rule:
                return None
        return {"title": title, "rule": rule, "why": why}
    except Exception:
        return None


def generate_proposals(uid=None):
    """提炼改进提案：规则统计兜底 + 模型提炼个性化准则（可用时）。

    只产出 pending 提案，不自动生效；同名同类 pending 提案不会重复生成。
    """
    cfg, _ = _rsi_store(uid)
    if not cfg.get("enabled"):
        return {"error": "RSI 未启用：先在设置里打开「启用 RSI」，再生成提案", "count": 0}
    window = int(cfg.get("window") or 50)
    min_samples = int(cfg.get("min_samples") or 5)
    exps = db.list_rsi_experiences(uid=uid, limit=window)
    if len(exps) < min_samples:
        return {"error": f"样本不足（{len(exps)}/{min_samples}），暂不生成提案", "count": 0}

    feedback_counts, behavior_counts, corrected_samples = {}, {}, []
    for e in exps:
        fb = (e.get("feedback") or "none").lower()
        bh = e.get("behavior") or "other"
        feedback_counts[fb] = feedback_counts.get(fb, 0) + 1
        behavior_counts[bh] = behavior_counts.get(bh, 0) + 1
        if fb == "corrected" and (e.get("context") or "").strip():
            corrected_samples.append((e.get("context") or "").strip()[:80])

    made = []
    evidence = [{"feedback_counts": feedback_counts, "behavior_counts": behavior_counts,
                 "samples": corrected_samples[:3]}]

    def _add(category, title, target_key, rationale, old_value, new_value):
        if _proposal_exists(target_key, title, uid):
            return
        made.append(db.add_rsi_proposal(
            category=category, title=title, target_key=target_key, rationale=rationale,
            old_value=old_value, new_value=new_value, evidence=evidence, uid=uid))

    useful = feedback_counts.get("useful", 0)
    corrected = feedback_counts.get("corrected", 0)
    ignored = feedback_counts.get("ignored", 0)
    total = max(1, len(exps))

    if useful >= 2 and useful >= corrected:
        _add("prompt", "保留当前回答风格", "kaka.system",
             f"最近 {total} 次回答中 {useful} 次被标记有用，说明证据先行、结论随后的组织方式被接受，保持它。",
             "按默认提示词回答", "保持证据先行、结论随后：先给数据或日志依据，再下结论")
    if corrected >= 2:
        sample = "；".join(s for s in corrected_samples[:2]) or "多次纠正"
        _add("prompt", "先确认口径再结论", "kaka.system",
             f"最近 {total} 次回答中 {corrected} 次被标为需纠正（{sample}），这类问题先确认数据口径与时间范围。",
             "直接给出结论", "遇到可能存疑的问题，先确认数据口径、时间范围与指标定义，再给结论")
    if ignored >= 2:
        _add("prompt", "先直答再补依据", "kaka.system",
             f"最近 {total} 次回答中 {ignored} 次被标记忽略，多为绕开问题本身或说得太长。",
             "完整展开解释", "第一句直接回答用户问的那件事，再用一两句补证据，不铺垫")
    if behavior_counts.get("warning", 0) >= 3:
        cur = db.get_kaka_skill("metric_watch", uid=uid)
        old = (cur.get("config") or {}).get("patience") if cur else None
        old = 6 if old is None else old
        try:
            new = int(old) + 2
        except (TypeError, ValueError):
            new = 8
        _add("skill_param", "减少过早告警", "metric_watch.patience",
             f"最近触发 {behavior_counts['warning']} 次卡住告警，说明观察窗口偏短，把耐心步数调大两档。",
             str(old), str(new))

    extra = _llm_proposal(exps, uid)
    if extra:
        _add("prompt", extra["title"], "kaka.system", extra["why"],
             "按默认提示词回答", extra["rule"])

    return {"ok": True, "count": len(made),
            "proposals": db.list_rsi_proposals(uid=uid, status="pending", limit=10),
            "llm": bool(extra)}


def list_proposals(status=None, uid=None):
    return db.list_rsi_proposals(uid=uid, status=status, limit=100)


def decide_proposal(proposal_id, decision, uid=None):
    """审核提案：approve 会真正落地，rollback 会撤销落地并还原。"""
    p = db.get_rsi_proposal(proposal_id, uid=uid)
    if not p:
        return {"error": "提案不存在或无权操作"}
    decision = str(decision or "").strip()
    if decision == "approved":
        if p.get("status") == "approved" and p.get("applied_at"):
            return {"ok": True, "id": p["id"], "status": "approved", "applied": True,
                    "note": "该提案已在生效中", "applied_count": len(applied_rules(uid=uid))}
        ok, msg = apply_proposal(p, uid=uid)
        if not ok:
            return {"error": msg}
        db.decide_rsi_proposal(p["id"], "approved", uid=uid, applied_at=time.time())
        return {"ok": True, "id": p["id"], "status": "approved", "applied": True,
                "note": msg, "applied_count": len(applied_rules(uid=uid))}
    if decision == "rejected":
        db.decide_rsi_proposal(p["id"], "rejected", uid=uid)
        return {"ok": True, "id": p["id"], "status": "rejected", "applied": False,
                "applied_count": len(applied_rules(uid=uid))}
    if decision == "rolled_back":
        revert_proposal(p, uid=uid)
        db.decide_rsi_proposal(p["id"], "rolled_back", uid=uid)
        return {"ok": True, "id": p["id"], "status": "rolled_back", "applied": False,
                "note": "已回滚，提示词/技能参数还原", "applied_count": len(applied_rules(uid=uid))}
    return {"error": "无效操作（approved / rejected / rolled_back）"}


# ---------------- 57 上下文可视化 ----------------
def build_context_snapshot(kind, eid=None, pid=None, uid=None, system_name="", context_text=""):
    """把本次回答所用的上下文整理成可展示、可回查的结构。"""
    snap = {
        "scope_kind": kind,
        "system": system_name or "",
        "context": context_text or "",
        "experiment": None, "project": None,
        "metrics": [], "log_lines": [], "recent_messages": [],
        "evidence": {},
        "generated_at": time.time(),
    }
    try:
        if kind == "exp" and eid:
            exp = db.get_experiment(eid, uid=uid)
            if exp:
                snap["experiment"] = {
                    "id": eid, "title": exp.get("title"),
                    "status": exp.get("status"),
                    "innovation": (exp.get("innovation") or "")[:300],
                }
            series = db.metrics_series(db.latest_run(eid, uid=uid)["id"], limit=6) if db.latest_run(eid, uid=uid) else {}
            for name, pts in series.items():
                snap["metrics"].append({"name": name, "last": pts[-1]["v"] if pts else None,
                                        "points": len(pts)})
            tail = (db.latest_run(eid, uid=uid) or {}).get("log_tail") or ""
            snap["log_lines"] = [ln for ln in tail.splitlines() if ln.strip()][-6:]
        elif kind == "project" and pid:
            p = db.get_project(pid)
            if p:
                snap["project"] = {"id": pid, "name": p.get("name")}
    except Exception:
        pass
    return snap


# ---------------- 58 SuperAgent：话题路由 ----------------
_STOPWORDS = set("的 了 和 是 在 有 我 你 他 它 这 那 把 给 为 与 及 或 一个 什么 怎么 为什么 请问 帮我 一下 可以 吗 呢 吧".split())


def topic_keywords(text):
    """从问题里抽取话题关键词：英文整词 + 中文 2 字词（过滤停用词与碎片）。"""
    text = str(text or "")
    en = set(re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{1,}", text.lower()))
    zh = set()
    junk = set("的是有了和与及或把我你他它这那为给在从对将就都也很更最怎样个")
    for seg in re.split(r"[^\u4e00-\u9fa5]+", text):
        for i in range(len(seg) - 1):
            tok = seg[i:i + 2]
            if tok in _STOPWORDS:
                continue
            # 首尾含虚词的片段（如"的指""标曲"）多为跨词碎片，丢弃
            if tok[0] in junk or tok[1] in junk:
                continue
            zh.add(tok)
    return sorted(en)[:12] + sorted(zh)[:12]


def route_conversation(question, scope, uid=None, days=7):
    """话题路由：相同话题续接最近会话，不同话题新开。
    只在同用户、同 scope 内比对，杜绝跨权限串联。"""
    convs = db.list_kaka_conversations(uid=uid, days=days, limit=50)
    convs = [c for c in convs if c.get("scope") == scope]
    kws = topic_keywords(question)
    kwset = set(kws)
    best, best_score = None, 0.0
    for c in convs:
        existing = set((c.get("keywords") or "").split(",")) - {""}
        if not existing:
            continue
        inter = kwset & existing
        score = len(inter) / max(1, min(len(kwset), len(existing)))
        if score > best_score:
            best, best_score = c, score
    title = _make_title(question)
    if best and best_score >= 0.4:
        # 续接：补充关键词，刷新活跃时间
        merged = list(set((best.get("keywords") or "").split(",") + kws) - {""})[:20]
        db.update_kaka_conversation(best["id"], uid=uid, keywords=",".join(merged))
        return {"conversation_id": best["id"], "topic": best.get("topic") or title,
                "routed": "existing", "score": round(best_score, 2)}
    cid = db.create_kaka_conversation(scope, uid=uid, topic=title, keywords=",".join(kws[:20]))
    return {"conversation_id": cid, "topic": title, "routed": "new", "score": 0.0}


def _make_title(question, max_len=18):
    q = re.sub(r"\s+", " ", str(question or "")).strip()
    q = re.sub(r"^(请问|帮我|我想|麻烦)", "", q)
    return q[:max_len] or "新话题"


def archive_conversation(conv_id, uid=None):
    db.update_kaka_conversation(conv_id, uid=uid, status="archived")
    return {"ok": True}


def trash_conversation(conv_id, uid=None):
    db.trash_kaka_conversation(conv_id, uid=uid)
    return {"ok": True}


def restore_conversation(conv_id, uid=None):
    db.restore_kaka_conversation(conv_id, uid=uid)
    return {"ok": True}


def delete_conversation(conv_id, uid=None):
    if not db.delete_kaka_conversation(conv_id, uid=uid):
        return {"ok": False, "error": "会话不存在或无权限"}
    return {"ok": True}


def recent_conversations(uid=None, days=7, limit=50, status=None):
    convs = db.list_kaka_conversations(uid=uid, days=days, limit=limit, status=status)
    out = []
    for c in convs:
        last = db.list_kaka_messages(c["id"], uid=uid, limit=1)
        out.append({
            "id": c["id"], "scope": c.get("scope"), "topic": c.get("topic") or "未命名话题",
            "keywords": [k for k in (c.get("keywords") or "").split(",") if k][:8],
            "status": c.get("status") or "active",
            "updated_at": c.get("last_active_at") or c.get("updated_at"),
            "preview": (last[0]["content"][:80] if last else ""),
        })
    return out
