"""A7 命令策略：规范化命令 → 分段 → 项目策略 > 全局默认 → allow/confirm/approve/deny。

三条边界（改之前先读）：
1. **只做正则匹配，不做 shell 语义分析**。匹配的是规范化后的整段命令，
   原始命令原样写进审计，避免「正则看的是 A、执行的是 B」。
2. **全局默认只增不减**。项目规则可以加严（deny 覆盖 allow），不能放宽：
   最终动作取「全局默认」和「项目规则」里更严的那个。
3. **approve 只是「要 owner 点头」，不是自动执行**。超时视为拒绝。
"""
import re

from core import db

SEVERITY = {"allow": 0, "confirm": 1, "approve": 2, "deny": 3}
ACTION_LABELS = {"allow": "直接放行", "confirm": "操作者确认",
                 "approve": "需项目 owner 审批", "deny": "拒绝执行"}

# 内置全局默认：任何项目都不能放宽到比这更松
BUILTIN_RULES = [
    # 灾难级：任何人都不允许
    (r"^rm\s+-\w*[rf]\w*\s+(-\w+\s+)*/(\s|$|\*)", "deny", "all",
     "递归删除根目录"),
    (r"\bmkfs(\.\w+)?\b", "deny", "all", "格式化文件系统"),
    (r"\bdd\b[^|;&]*\bof=/dev/(sd|nvme|hd|disk|mmcblk)", "deny", "all",
     "直接写块设备"),
    (r"\b(shutdown|reboot|poweroff|halt)\b|\binit\s+0\b", "deny", "all",
     "关机 / 重启"),
    (r"\bchmod\s+(-\w+\s+)*777\s+/(\s|$)", "deny", "all", "根目录放开 777"),
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "deny", "all", "fork 炸弹"),
    # 非 owner 的高危操作
    (r"\brm\s+-\w*[rf]\w*", "deny", "member", "成员递归删除文件"),
    (r"\b(drop|truncate)\s+(table|database)\b", "deny", "member", "成员删表 / 库"),
    (r"\bgit\s+reset\s+--hard\b", "approve", "member", "成员硬重置代码"),
    (r"\bgit\s+push\b[^;&|]*\s(--force|-f)\b", "approve", "member",
     "成员强推远端"),
    (r"\bdocker\s+system\s+prune\b", "approve", "all", "清理 docker 全部缓存"),
    (r"\bdocker\s+(rm|rmi|volume\s+rm|network\s+rm)\b", "approve", "member",
     "删除 docker 资源"),
    (r"\b(curl|wget)\b[^;|&]*\|\s*(ba|z|k)?sh\b", "approve", "all",
     "下载脚本直接执行"),
]

# 「一键启用」模板：项目设置页勾选后写入 command_policies
TEMPLATES = [
    {"key": "rm-member", "name": "成员禁止递归删除",
     "pattern": r"\brm\s+-\w*[rf]\w*", "action": "deny", "role_scope": "member"},
    {"key": "docker-prune", "name": "docker 清理需审批",
     "pattern": r"\bdocker\s+system\s+prune\b", "action": "approve",
     "role_scope": "all"},
    {"key": "git-force", "name": "强推远端需审批",
     "pattern": r"\bgit\s+push\b[^;&|]*\s(--force|-f)\b", "action": "approve",
     "role_scope": "member"},
    {"key": "sql-drop", "name": "删表需审批",
     "pattern": r"\b(drop|truncate)\s+(table|database)\b", "action": "approve",
     "role_scope": "member"},
    {"key": "systemd", "name": "动系统服务需审批",
     "pattern": r"\bsystemctl\s+(stop|disable|mask)\b", "action": "approve",
     "role_scope": "member"},
]

_SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")
_LINE_CONT = re.compile(r"\\\r?\n")
_ENV_PREFIX = re.compile(r"^(\s*[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]*\s+)+")
# sudo 的选项可能带参数（sudo -u root ），把选项连同它的实参一起拿掉
_SUDO = re.compile(r"\bsudo\s+(?:-[A-Za-z-]+\s+(?:\S+\s+)?)*")


def normalize(command):
    """去掉行继续、sudo、前置环境变量，压缩空白；匹配与展示都用这一份。"""
    text = str(command or "").replace("\x00", " ")
    text = _LINE_CONT.sub(" ", text)
    text = _ENV_PREFIX.sub("", text.strip())
    text = _SUDO.sub("", text)
    text = text.replace("`", "")
    return re.sub(r"\s+", " ", text).strip()


def segments(command):
    """按 && / || / ; / | / 换行拆段；仿终端粘贴的多行命令任一段命中都算整条。"""
    text = normalize(command)
    parts = [p.strip() for p in _SPLIT_RE.split(text)]
    parts = [p for p in parts if p]
    return parts or ([text] if text else [])


def _scope_applies(scope, role):
    scope = (scope or "member").lower()
    role = (role or "viewer").lower()
    if role == "owner":
        return scope == "all"
    if scope == "all":
        return True
    if scope == "member":
        return role in ("editor", "member", "viewer")
    if scope == "viewer":
        return role == "viewer"
    return False


def _compile(pattern):
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return None


def _matches(rules, seg, role):
    """返回该段命中的最严规则（含规则来源），没有命中返回 None。"""
    best = None
    for r in rules:
        if not _scope_applies(r.get("role_scope"), role):
            continue
        rx = _compile(r.get("pattern") or "")
        if not rx or not rx.search(seg):
            continue
        if best is None or SEVERITY.get(r["action"], 0) > SEVERITY.get(best["action"], 0):
            best = r
    return best


def _builtin_rows():
    return [{"id": 0, "project_id": 0, "pattern": p, "action": a,
             "role_scope": s, "note": n, "source": "builtin"}
            for (p, a, s, n) in BUILTIN_RULES]


def builtin_rules():
    """给设置页展示的只读全局默认（不能删、不能放宽）。"""
    return [dict(r, id=-(i + 1)) for i, r in enumerate(_builtin_rows())]


def evaluate(command, project_id=0, role="member"):
    """返回 {action, rule, normalized, segments, matches, role}。

    action 取全局默认（内置 + 库内全局）与项目规则里最严的一个。
    """
    segs = segments(command)
    pid = int(project_id or 0)
    db_rules = db.list_command_policies(pid, include_global=True)
    builtin = _builtin_rows()
    global_rules = builtin + [dict(r, source="global")
                              for r in db_rules if int(r.get("project_id") or 0) == 0]
    project_rules = [dict(r, source="project")
                     for r in db_rules if pid > 0 and int(r.get("project_id") or 0) == pid]

    worst, matched = "allow", None
    hits = []
    # 整条命令也要看：`curl … | bash` 这类规则只有在管道完整时才成立
    targets = list(segs)
    full = normalize(command)
    if full and full not in targets:
        targets.append(full)
    for seg in targets:
        for rules in (global_rules, project_rules):
            hit = _matches(rules, seg, role)
            if not hit:
                continue
            hits.append({"segment": seg, "action": hit["action"],
                         "pattern": hit["pattern"], "rule_id": hit.get("id") or 0,
                         "source": hit.get("source") or ""})
            if SEVERITY.get(hit["action"], 0) > SEVERITY.get(worst, 0):
                worst, matched = hit["action"], hit

    return {
        "action": worst,
        "rule": ({k: matched.get(k) for k in ("id", "pattern", "action",
                                              "role_scope", "note", "source")}
                 if matched else None),
        "normalized": normalize(command),
        "segments": segs,
        "matches": hits,
        "role": (role or "").lower(),
        "project_id": pid,
    }


def needs_owner_approval(ev, role=""):
    """approve 级且操作者不是 owner：需要真正走审批单。"""
    return (ev or {}).get("action") == "approve" and (role or "") != "owner"


class LineGate:
    """把终端输入切成「文本」与「回车」事件，只在回车时判定整行命令。

    只处理可打印字符和退格；ANSI 转义序列整段跳过（方向键、括号粘贴标记），
    否则会把 `[A` 这类序列混进命令里，出现「看到的」和「匹配的」不一致。
    """

    def __init__(self):
        self.buffer = ""
        self._esc = 0        # 0=正常 1=刚收到 ESC 2=CSI 序列中

    def reset(self):
        self.buffer = ""
        self._esc = 0

    def feed(self, text):
        """返回 [("text", 原文), ("enter", 整行命令), ...]，保持输入顺序。"""
        events, buf = [], []
        for ch in str(text or ""):
            if self._esc:
                buf.append(ch)
                if self._esc == 1:
                    # ESC [ / ESC O 开启控制序列，其余单字符转义到此结束
                    self._esc = 2 if ch in "[O" else 0
                elif "@" <= ch <= "~":
                    self._esc = 0
                continue
            if ch == "\x1b":
                self._esc = 1
                buf.append(ch)
            elif ch in "\r\n":
                if buf:
                    events.append(("text", "".join(buf)))
                    buf = []
                cmd = self.buffer.strip()
                self.buffer = ""
                if cmd:
                    events.append(("enter", cmd))
            elif ch in ("\x7f", "\x08"):
                self.buffer = self.buffer[:-1]
                buf.append(ch)
            elif ch in ("\x03", "\x15"):
                self.buffer = ""
                buf.append(ch)
            elif ch >= " ":
                self.buffer += ch
                buf.append(ch)
            else:
                buf.append(ch)
        if buf:
            events.append(("text", "".join(buf)))
        return events


def seed_templates(project_id, keys=None, uid=None):
    """按模板一键启用；按 pattern 去重，允许只启用其中几条。"""
    want = set(keys or [t["key"] for t in TEMPLATES])
    existing = {r["pattern"] for r in db.list_command_policies(project_id,
                                                              include_global=False)}
    added = []
    for t in TEMPLATES:
        if t["key"] not in want or t["pattern"] in existing:
            continue
        pid = db.create_command_policy(project_id, t["pattern"], t["action"],
                                       role_scope=t["role_scope"],
                                       note=t["name"], uid=uid)
        added.append({"id": pid, "key": t["key"], "name": t["name"]})
    return added
