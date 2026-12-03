"""终端会话录制（T-12）。

按「帧」记录 PTY 输出（时间戳 + 原始字节），既能回放，也能导成纯文本。
文件放 data/recordings/<uid>/*.jsonl，库里只存元信息（db.term_recordings）。

体积上限默认 4MB（够一次调参会话），到达上限自动停止，避免把磁盘写满。
"""
import json
import os
import re
import secrets
import time

import config
from core import db

MAX_BYTES = int(os.environ.get("REKIT_TERM_REC_MAX") or 4 * 1024 * 1024)
REC_ROOT = os.path.join(config.DATA_DIR, "recordings")

_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[a-zA-Z]"          # CSI
    r"|\x1b\][^\x07\x1b]*(\x07|\x1b\\)"  # OSC
    r"|\x1b[()][A-Z0-9]"                # 字符集
    r"|\x1b[=>]"                        # 键区模式
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f]"    # 其它控制字符（保留 \n \t \r）
)


def strip_ansi(text):
    return _ANSI_RE.sub("", text)


class TerminalRecorder:
    """一条终端会话的录制器；write() 线程安全由调用方（WS 单线程）保证。"""

    def __init__(self, uid, host_id, title="", read_only=False,
                 step_id=0, task_id=0):
        self.uid = int(uid)
        self.host_id = int(host_id)
        self.title = str(title or "")[:200]
        self.read_only = read_only
        # A7：终端从某条 agent 步骤打开时，帧上带 step_id / task_id，
        # 审计页可以直接跳到「这条命令执行的那一刻」。
        self.step_id = int(step_id or 0)
        self.task_id = int(task_id or 0)
        self.started_at = time.time()
        self.bytes = 0
        self.frames = 0
        self.stopped_at = None
        self._stopped = False
        d = os.path.join(REC_ROOT, str(self.uid))
        os.makedirs(d, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.path = os.path.join(d, f"term-{self.host_id}-{stamp}-{secrets.token_hex(3)}.jsonl")
        self._fh = open(self.path, "w", encoding="utf-8")
        self.stop_reason = ""

    # ---- 写入 ----
    def write(self, data):
        if self._stopped or not data:
            return
        if isinstance(data, bytes):
            text = data.decode("utf-8", "replace")
            size = len(data)
        else:
            text = str(data)
            size = len(text.encode("utf-8", "replace"))
        self.frames += 1
        self.bytes += size
        frame = {"t": round(time.time() - self.started_at, 3), "d": text}
        if self.step_id:
            frame["step_id"] = self.step_id
        if self.task_id:
            frame["task_id"] = self.task_id
        try:
            self._fh.write(json.dumps(frame, ensure_ascii=False) + "\n")
            if self.frames % 40 == 0:
                self._fh.flush()
        except OSError:
            self._stopped = True
            self.stop_reason = "磁盘写入失败"
            return
        if self.bytes >= MAX_BYTES:
            self.stop("达到体积上限自动停止")

    # ---- 结束 ----
    def stop(self, reason=""):
        if self._stopped:
            return None
        self._stopped = True
        self.stop_reason = reason or self.stop_reason
        self.stopped_at = time.time()
        try:
            self._fh.flush()
            self._fh.close()
        except OSError:
            pass
        try:
            rid = db.add_term_recording(
                self.host_id, self.path, title=self.title, nbytes=self.bytes,
                frames=self.frames, started_at=self.started_at,
                ended_at=self.stopped_at, read_only=self.read_only, uid=self.uid)
        except Exception:  # noqa: BLE001 - 录制落库失败不影响终端本身
            return None
        return {"id": rid, "path": self.path, "bytes": self.bytes,
                "frames": self.frames, "reason": self.stop_reason}

    @property
    def stopped(self):
        return self._stopped

    def status(self):
        return {
            "recording": not self._stopped,
            "frames": self.frames,
            "bytes": self.bytes,
            "limit": MAX_BYTES,
            "path": os.path.basename(self.path),
        }


def read_frames(path, limit_bytes=MAX_BYTES):
    """读回录制的帧，返回 [{'t':秒, 'd':文本}]。"""
    frames, size = [], 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                size += len(ln)
                if size > limit_bytes * 2:
                    break
                try:
                    frames.append(json.loads(ln))
                except ValueError:
                    continue
    except OSError:
        return []
    return frames


def to_text(path):
    """把录制转成纯文本（去掉 ANSI 控制序列），供导出与检索。"""
    text = "".join(str(f.get("d") or "") for f in read_frames(path))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return strip_ansi(text)


def search_recordings(uid, q="", host_id=None, limit=30):
    """历史检索：标题匹配 + 正文关键字匹配（正文只扫前 512KB，避免大开大合）。"""
    rows = db.list_term_recordings(host_id=host_id, uid=uid, limit=200)
    q = (q or "").strip().lower()
    out = []
    for r in rows:
        item = {
            "id": r["id"], "host_id": r["host_id"], "title": r["title"],
            "bytes": r["bytes"], "frames": r["frames"],
            "started_at": r["started_at"], "ended_at": r["ended_at"],
            "read_only": bool(r["read_only"]), "hits": 0, "matches": [],
        }
        if not q:
            out.append(item)
        else:
            text = ""
            try:
                with open(r["path"], "r", encoding="utf-8") as f:
                    raw = f.read(512 * 1024)
                text = strip_ansi("".join(
                    str(json.loads(ln).get("d") or "")
                    for ln in raw.splitlines() if ln.strip().endswith("}")
                ).replace("\r\n", "\n"))
            except (OSError, ValueError):
                text = ""
            if q in (r["title"] or "").lower():
                item["hits"] += 1
                item["matches"].append({"line": 0, "text": r["title"]})
            for i, line in enumerate(text.splitlines(), 1):
                if q in line.lower():
                    item["hits"] += 1
                    if len(item["matches"]) < 5:
                        item["matches"].append({"line": i, "text": line[:200]})
            if item["hits"]:
                out.append(item)
        if len(out) >= limit:
            break
    return out
