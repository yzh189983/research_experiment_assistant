"""第二十版 H2：数据集同步（本机 ↔ SSH 执行机）。

范围诚实：只做「数据集目录」在一个用户自己的主机之间的搬运，带进度、断点与
校验；不做双向常驻同步、不接对象存储、不做主机到主机直连中转。

安全约束：
- 源 / 目标路径先规范化，拒绝 `..` 段与控制字符；
- 只允许用户自己的主机（调用方用 uid 取 host）；
- 目标端不传 `--delete`，不删除多余文件；覆盖前由调用方二次确认；
- 错误信息走 crypto.redact，不把密码 / 内网地址写进页面。

校验口径与 `data_manifest` 一致：单文件 > 64MB 只算首尾 1MB 指纹并标 sampled，
结果里「缺失 / 大小不同 / 哈希不同」分开列，不把没校验说成已校验。
"""
import hashlib
import json
import os
import posixpath
import shlex
import threading
import time

from core import crypto, db
from core.execution import backend, ssh_runner

MAX_FILES = 20000
MAX_BYTES = 2 * 1024 ** 4        # 2TB
SAMPLE_BYTES = 1024 * 1024
LARGE_BYTES = 64 * 1024 * 1024
CHUNK = 1024 * 1024
PROGRESS_SEC = 1.0
SCAN_TIMEOUT = 600

_progress_at = {}
_cancel = threading.Event()      # 仅用于测试里快速取消本地循环


def normalize_path(path, allow_home=True):
    """规范化用户填的路径：拒绝空、控制字符、`..` 段。"""
    text = str(path or "").strip()
    if not text:
        raise ValueError("路径不能为空")
    if len(text) > 4096:
        raise ValueError("路径过长")
    if any(ord(ch) < 32 for ch in text):
        raise ValueError("路径含非法控制字符")
    parts = text.replace("\\", "/").split("/")
    if any(seg == ".." for seg in parts):
        raise ValueError("路径不允许包含 ..（穿越上级目录）")
    if not allow_home and text.startswith("~"):
        raise ValueError("这个位置不支持 ~ 开头的路径")
    return text


def _expand_local(path):
    return os.path.expanduser(path)


def _host_or_error(host_id, uid, label):
    """主机必须属于当前用户；0 / 空表示本机。"""
    if not host_id:
        return None
    host = db.get_host(int(host_id), include_secrets=True, uid=uid)
    if not host:
        raise ValueError("%s不存在或不属于你" % label)
    return host


def _is_local_host(host):
    return host is None or backend.is_local(host)


def _sha_file(path, size):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        if size > LARGE_BYTES:
            h.update(f.read(SAMPLE_BYTES))
            f.seek(max(0, size - SAMPLE_BYTES))
            h.update(f.read(SAMPLE_BYTES))
            return h.hexdigest(), 1
        while True:
            data = f.read(CHUNK)
            if not data:
                break
            h.update(data)
    return h.hexdigest(), 0


def scan_local(root, limit=MAX_FILES):
    """本机目录清单：rel_path / size / mtime / sha256（大文件采样）。"""
    root = os.path.abspath(_expand_local(root))
    if not os.path.isdir(root):
        raise ValueError("源目录不存在或不是目录：%s" % root)
    files = []
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in names:
            if name.startswith("."):
                continue
            full = os.path.join(base, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if len(files) >= limit:
                return files, {"truncated": True}
            sha, sampled = _sha_file(full, st.st_size)
            files.append({"rel_path": rel, "size": int(st.st_size),
                          "mtime": float(st.st_mtime), "sha256": sha,
                          "sampled": sampled})
    return files, {"truncated": False}


_REMOTE_SCAN = r"""
ROOT=%(root)s
if [ ! -d "$ROOT" ]; then echo "__ERR__ 目录不存在：$ROOT"; exit 0; fi
fsize() { stat -c %%s "$1" 2>/dev/null || stat -f %%z "$1" 2>/dev/null || echo 0; }
fmtime() { stat -c %%Y "$1" 2>/dev/null || stat -f %%m "$1" 2>/dev/null || echo 0; }
fsha() { if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi; }
N=0
find "$ROOT" -type f 2>/dev/null | head -n %(limit)d | while IFS= read -r f; do
  size=$(fsize "$f"); mtime=$(fmtime "$f")
  case "$size" in ''|*[!0-9]*) size=0 ;; esac
  if [ "$size" -gt 67108864 ]; then
    hash=$({ head -c 1048576 "$f"; tail -c 1048576 "$f"; } 2>/dev/null | fsha)
    sampled=1
  else
    hash=$(fsha < "$f")
    sampled=0
  fi
  rel=${f#"$ROOT"/}
  printf '%%s\t%%s\t%%s\t%%s\t%%s\n' "$sampled" "$size" "$mtime" "$hash" "$rel"
done
"""


def scan_remote(host, root, limit=MAX_FILES):
    """远端目录清单，口径与 scan_local 一致。"""
    client = backend.connect(host, timeout=20)
    try:
        code, out, err = ssh_runner.run(
            client, _REMOTE_SCAN % {"root": shlex.quote(str(root)), "limit": int(limit)},
            timeout=SCAN_TIMEOUT)
        files = []
        for line in (out or "").splitlines():
            if line.startswith("__ERR__"):
                raise ValueError(line[len("__ERR__"):].strip())
            parts = line.split("\t", 4)
            if len(parts) != 5:
                continue
            sampled, size, mtime, digest, rel = parts
            if not rel:
                continue
            files.append({"rel_path": rel, "size": int(float(size or 0)),
                          "mtime": float(mtime or 0), "sha256": digest,
                          "sampled": 1 if sampled == "1" else 0})
        if not files and code != 0:
            raise ValueError(crypto.redact(err or "远端清单扫描失败")[:300])
        return files
    finally:
        try:
            client.close()
        except Exception:
            pass


def has_rsync(host):
    """执行机上有没有 rsync（本机恒有；没有就退回 SFTP）。"""
    if _is_local_host(host):
        return True
    try:
        client = backend.connect(host, timeout=15)
        try:
            code, _, _ = ssh_runner.run(client, "command -v rsync >/dev/null 2>&1 && echo yes || echo no",
                                        timeout=20)
            return code == 0
        finally:
            client.close()
    except Exception:
        return False


def _rsync_usable(host):
    """rsync 走系统 ssh：只有密钥认证、且不是本机时才用；密码认证退回 SFTP。"""
    if _is_local_host(host):
        return True
    if str(host.get("auth_type") or "") != "key":
        return False
    key = os.path.expanduser(host.get("key_path") or "")
    return bool(key and os.path.exists(key)) and has_rsync(host)


def _rsync_cmd(host, src, dst, remote_side):
    if _is_local_host(host):
        return ["rsync", "-a", "--partial", "--append-verify", src, dst]
    key = os.path.expanduser(host.get("key_path") or "")
    ssh = "ssh -i %s -p %s -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null" % (
        shlex.quote(key), int(host.get("port") or 22))
    target = "%s@%s:%s" % (host["username"], host["host"], dst)
    if remote_side == "target":
        return ["rsync", "-a", "--partial", "--append-verify", "--info=progress2",
                "-e", ssh, src, target]
    return ["rsync", "-a", "--partial", "--append-verify", "--info=progress2",
            "-e", ssh, "%s@%s:%s" % (host["username"], host["host"], src), dst]


def _update(tid, force=False, **fields):
    now = time.time()
    if not force and now - _progress_at.get(tid, 0) < PROGRESS_SEC:
        return
    _progress_at[tid] = now
    db.update_transfer(tid, **fields)


def _cancelled(tid):
    if _cancel.is_set():
        return True
    row = db.q1("SELECT state FROM data_transfers WHERE id=?", (int(tid),))
    return str((row or {}).get("state") or "") == "cancelled"


def _set_error(tid, message):
    db.update_transfer(tid, state="failed", error=crypto.redact(str(message))[:800],
                       finished_at=db.now())


# ---------------- 传输：本机 → 本机 ----------------
def _copy_local(src_root, dst_root, files, tid):
    done_bytes, done_files = 0, 0
    for f in files:
        if _cancelled(tid):
            raise _Cancelled()
        src = os.path.join(src_root, f["rel_path"])
        dst = os.path.join(dst_root, f["rel_path"])
        os.makedirs(os.path.dirname(dst) or dst_root, exist_ok=True)
        part = dst + ".part"
        try:
            if os.path.exists(dst) and os.path.getsize(dst) == f["size"]:
                done_bytes += f["size"]
                done_files += 1
                _update(tid, files_done=done_files, bytes_done=done_bytes)
                continue
        except OSError:
            pass
        with open(src, "rb") as rf, open(part, "wb") as wf:
            while True:
                if _cancelled(tid):
                    raise _Cancelled()
                data = rf.read(CHUNK)
                if not data:
                    break
                wf.write(data)
                done_bytes += len(data)
                _update(tid, files_done=done_files, bytes_done=done_bytes)
        os.replace(part, dst)
        try:
            os.utime(dst, (f["mtime"], f["mtime"]))
        except OSError:
            pass
        done_files += 1
    return done_files, done_bytes


class _Cancelled(Exception):
    pass


# ---------------- 传输：本机 → 执行机（SFTP 断点） ----------------
def _upload_sftp(host, src_root, dst_root, files, tid):
    client = backend.connect_fresh(host, timeout=20)
    done_bytes, done_files = 0, 0
    try:
        client.exec_command("mkdir -p %s" % shlex.quote(dst_root))[1].channel.recv_exit_status()
        sftp = client.open_sftp()
        try:
            for f in files:
                if _cancelled(tid):
                    raise _Cancelled()
                src = os.path.join(src_root, f["rel_path"])
                dst = posixpath.join(dst_root, f["rel_path"])
                parent = posixpath.dirname(dst)
                if parent:
                    try:
                        sftp.stat(parent)
                    except IOError:
                        _mkdirs(sftp, parent)
                # 远端已完成且大小一致：跳过（同大小 + 同 mtime 或显式覆盖）
                try:
                    st = sftp.stat(dst)
                    if int(st.st_size) == f["size"]:
                        done_bytes += f["size"]
                        done_files += 1
                        _update(tid, files_done=done_files, bytes_done=done_bytes)
                        continue
                except IOError:
                    pass
                part = dst + ".part"
                offset = 0
                try:
                    offset = int(sftp.stat(part).st_size)
                except IOError:
                    offset = 0
                if offset > f["size"]:
                    offset = 0
                with open(src, "rb") as rf, sftp.open(part, "ab" if offset else "wb") as wf:
                    rf.seek(offset)
                    done_bytes += offset
                    while True:
                        if _cancelled(tid):
                            raise _Cancelled()
                        data = rf.read(CHUNK)
                        if not data:
                            break
                        wf.write(data)
                        done_bytes += len(data)
                        _update(tid, files_done=done_files, bytes_done=done_bytes)
                sftp.rename(part, dst)
                done_files += 1
        finally:
            try:
                sftp.close()
            except Exception:
                pass
    finally:
        try:
            client.close()
        except Exception:
            pass
    return done_files, done_bytes


def _mkdirs(sftp, path):
    parts = []
    cur = path
    while cur and cur not in ("/", ""):
        parts.append(cur)
        cur = posixpath.dirname(cur)
    for p in reversed(parts):
        try:
            sftp.stat(p)
        except IOError:
            try:
                sftp.mkdir(p)
            except IOError:
                pass


# ---------------- 传输：执行机 → 本机（SFTP 断点） ----------------
def _download_sftp(host, src_root, dst_root, files, tid):
    client = backend.connect_fresh(host, timeout=20)
    done_bytes, done_files = 0, 0
    try:
        sftp = client.open_sftp()
        try:
            for f in files:
                if _cancelled(tid):
                    raise _Cancelled()
                src = posixpath.join(src_root, f["rel_path"])
                dst = os.path.join(dst_root, f["rel_path"])
                os.makedirs(os.path.dirname(dst) or dst_root, exist_ok=True)
                if os.path.exists(dst) and os.path.getsize(dst) == f["size"]:
                    done_bytes += f["size"]
                    done_files += 1
                    _update(tid, files_done=done_files, bytes_done=done_bytes)
                    continue
                part = dst + ".part"
                offset = 0
                if os.path.exists(part):
                    offset = os.path.getsize(part)
                if offset > f["size"]:
                    offset = 0
                with sftp.open(src, "rb") as rf, open(part, "ab" if offset else "wb") as wf:
                    rf.seek(offset)
                    done_bytes += offset
                    while True:
                        if _cancelled(tid):
                            raise _Cancelled()
                        data = rf.read(CHUNK)
                        if not data:
                            break
                        wf.write(data)
                        done_bytes += len(data)
                        _update(tid, files_done=done_files, bytes_done=done_bytes)
                os.replace(part, dst)
                try:
                    os.utime(dst, (f["mtime"], f["mtime"]))
                except OSError:
                    pass
                done_files += 1
        finally:
            try:
                sftp.close()
            except Exception:
                pass
    finally:
        try:
            client.close()
        except Exception:
            pass
    return done_files, done_bytes


def _rsync_copy(host, src, dst, remote_side, tid, files_total, bytes_total):
    """只有密钥认证 + 有 rsync 才走这里；失败返回 False 让调用方退回 SFTP。"""
    import subprocess
    if not _rsync_usable(host):
        return False
    cmd = _rsync_cmd(host, src, dst, remote_side)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
    except Exception:
        return False
    try:
        for line in proc.stdout or []:
            if _cancelled(tid):
                proc.terminate()
                raise _Cancelled()
            # --info=progress2 的输出是「已传字节 进度%」，用大写数字估进度
            digits = "".join(ch for ch in line if ch.isdigit())
            if digits:
                _update(tid, bytes_done=min(bytes_total, int(digits)))
        code = proc.wait(timeout=3600)
    except _Cancelled:
        raise
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return False
    if code != 0:
        return False
    return True


# ---------------- 校验 ----------------
def verify(src_files, dst_files):
    """按 rel_path 比对：缺失 / 大小不同 / 哈希不同，并标是否含采样。"""
    src = {f["rel_path"]: f for f in src_files}
    dst = {f["rel_path"]: f for f in dst_files}
    missing = [p for p in src if p not in dst]
    size_diff = [p for p in src if p in dst and int(dst[p]["size"]) != int(src[p]["size"])]
    hash_diff = [p for p in src if p in dst and int(dst[p]["size"]) == int(src[p]["size"])
                 and dst[p]["sha256"] != src[p]["sha256"]]
    extra = [p for p in dst if p not in src]
    sampled = sum(1 for p in src if src[p].get("sampled"))
    ok = not missing and not size_diff and not hash_diff
    return {
        "ok": ok,
        "checked_files": len(src),
        "missing": missing[:500],
        "size_diff": size_diff[:500],
        "hash_diff": hash_diff[:500],
        "extra_in_target": len(extra),
        "sampled": sampled,
        "sample_note": ("有 %d 个大文件只算首尾指纹，结论是近似值" % sampled) if sampled else "",
        "checked_at": db.now(),
        "note": "默认不删除目标端多余文件；extra_in_target 只统计，不处理。",
    }


def _total(files, key="size"):
    return sum(int(f.get(key) or 0) for f in files)


def _write_manifest(tid, files, root, host_label):
    payload = {
        "root": root, "host": host_label,
        "files": len(files), "bytes": _total(files),
        "scanned_at": db.now(),
        "sample": [{"rel_path": f["rel_path"], "size": f["size"],
                    "sha256": f["sha256"], "sampled": f.get("sampled")}
                   for f in files[:2000]],
        "truncated": len(files) > 2000,
    }
    db.update_transfer(tid, manifest_json=json.dumps(payload, ensure_ascii=False))


def run_transfer(tid, uid):
    """后台线程入口：跑一次传输。失败写 failed + error，不抛给线程外。"""
    t = db.get_transfer(tid)
    if not t:
        return
    try:
        t = dict(t)
        src_host = _host_or_error(t.get("source_host_id"), uid, "源主机")
        dst_host = _host_or_error(t.get("target_host_id"), uid, "目标主机")
        src_root = normalize_path(t.get("source_path"))
        dst_root = normalize_path(t.get("target_path"))
        db.update_transfer(tid, state="running", started_at=db.now(), error="")
        src_local = _is_local_host(src_host)
        dst_local = _is_local_host(dst_host)
        if src_local:
            src_root = os.path.abspath(_expand_local(src_root))
            files = scan_local(src_root)[0]
        else:
            files = scan_remote(src_host, src_root)
        if not files:
            _set_error(tid, "源目录里没有文件")
            return
        if len(files) >= MAX_FILES:
            _set_error(tid, "文件数超过上限（%d），建议用命令行 rsync/scp" % MAX_FILES)
            return
        total_bytes = _total(files)
        if total_bytes > MAX_BYTES:
            _set_error(tid, "总大小超过上限（2TB），建议用命令行 rsync/scp")
            return
        db.update_transfer(tid, files_total=len(files), bytes_total=total_bytes,
                           files_done=0, bytes_done=0)
        _write_manifest(tid, files, src_root,
                        "local" if src_local else (src_host or {}).get("name") or "remote")

        # 目标余量检查（远端用 df，本机用 disk_usage）
        if dst_local:
            try:
                free = os.statvfs(dst_root).f_bavail * os.statvfs(dst_root).f_frsize
                if free < total_bytes:
                    _set_error(tid, "目标磁盘空间不足：需要 %.1f MB，可用 %.1f MB"
                               % (total_bytes / 1048576.0, free / 1048576.0))
                    return
            except Exception:
                pass
        else:
            try:
                client = backend.connect(dst_host, timeout=15)
                try:
                    _, out, _ = ssh_runner.run(
                        client, "mkdir -p %s && df -Pk %s | tail -1"
                        % (shlex.quote(dst_root), shlex.quote(dst_root)), timeout=30)
                    parts = (out or "").split()
                    free = int(parts[3] or 0) * 1024 if len(parts) >= 4 else 0
                    if free and free < total_bytes:
                        _set_error(tid, "目标磁盘空间不足：需要 %.1f MB，可用 %.1f MB"
                                   % (total_bytes / 1048576.0, free / 1048576.0))
                        return
                finally:
                    client.close()
            except Exception:
                pass

        if src_local and dst_local:
            _copy_local(src_root, dst_root, files, tid)
        elif src_local and not dst_local:
            ok = False
            try:
                ok = _rsync_copy(dst_host, src_root + "/", dst_root + "/", "target",
                                 tid, len(files), total_bytes)
            except _Cancelled:
                raise
            if not ok:
                _upload_sftp(dst_host, src_root, dst_root, files, tid)
        elif (not src_local) and dst_local:
            ok = False
            try:
                ok = _rsync_copy(src_host, src_root + "/", dst_root + "/", "source",
                                 tid, len(files), total_bytes)
            except _Cancelled:
                raise
            if not ok:
                _download_sftp(src_host, src_root, dst_root, files, tid)
        else:
            _set_error(tid, "不支持主机到主机直连：请先 pull 到本机再 push")
            return

        db.update_transfer(tid, state="verifying", files_done=len(files),
                           bytes_done=total_bytes)
        if dst_local:
            dst_files = scan_local(dst_root)[0]
        else:
            dst_files = scan_remote(dst_host, dst_root)
        result = verify(files, dst_files)
        db.update_transfer(tid, verify_json=json.dumps(result, ensure_ascii=False),
                           state="done" if result["ok"] else "failed",
                           files_done=len(files), bytes_done=total_bytes,
                           finished_at=db.now(),
                           error="" if result["ok"] else _verify_reason(result))
    except _Cancelled:
        db.update_transfer(tid, state="cancelled", finished_at=db.now())
    except Exception as exc:
        _set_error(tid, str(exc))


def _verify_reason(result):
    parts = []
    if result["missing"]:
        parts.append("缺失 %d 个" % len(result["missing"]))
    if result["size_diff"]:
        parts.append("大小不同 %d 个" % len(result["size_diff"]))
    if result["hash_diff"]:
        parts.append("哈希不同 %d 个" % len(result["hash_diff"]))
    text = "校验未通过：" + "、".join(parts) if parts else "校验未通过"
    if result.get("sampled"):
        text += "（含采样指纹）"
    return text


def start_worker(tid, uid):
    def runner():
        from config import as_user
        with as_user(uid):
            run_transfer(tid, uid)
    th = threading.Thread(target=runner, daemon=True, name="data-sync-%s" % tid)
    th.start()
    return th


def suggest_target_path(dataset_name, direction="push"):
    """默认目标目录：数据根下 data-sync/<数据集名>，避开执行目录与代码目录。"""
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_"
                   for ch in str(dataset_name or "dataset"))[:60] or "dataset"
    if direction == "pull":
        return os.path.join("~", "rekit-data", safe)
    return posixpath.join("~", "rekit-data", safe)


def _manifest_digest(files):
    return hashlib.sha256(
        json.dumps(sorted([[str(f.get("rel_path")), str(f.get("sha256"))]
                           for f in files]), ensure_ascii=False).encode("utf-8")).hexdigest()


def _same_content(dataset_id, files):
    """已有版本的文件清单是否与本任务一致（都按同一套 sha256 / 采样口径）。"""
    existing = {str(f.get("rel_path")): f for f in db.list_dataset_files(dataset_id)}
    if not existing or len(existing) != len(files):
        return False
    for f in files:
        cur = existing.get(str(f.get("rel_path")))
        if not cur or str(cur.get("sha256")) != str(f.get("sha256")):
            return False
    return True


def register_version(tid, name="", version="", dataset_id=0, uid=None):
    """把传输完成的结果登记成数据版本；不静默改已有版本的 URL。

    - dataset_id 给定时：文件清单与内容指纹一致则复用该版本；不一致按现有规则
      新建一个版本（版本号自动递增），旧版本 URL 保持不变；
    - 不传 dataset_id：新建一个候选版本。
    返回 {ok, reused, dataset_id, content_hash, note}。
    """
    t = db.get_transfer(tid, uid=uid)
    if not t:
        return {"ok": False, "note": "传输任务不存在"}
    if t.get("state") != "done":
        return {"ok": False, "note": "只有已完成且校验通过的传输才能登记为版本"}
    verify = t.get("verify") or {}
    if verify and not verify.get("ok"):
        return {"ok": False, "note": "校验未通过，不能登记为版本"}
    try:
        manifest = json.loads(t.get("manifest_json") or "{}") or {}
    except Exception:
        manifest = {}
    files = manifest.get("sample") or []
    digest = _manifest_digest(files)
    pid = int(t.get("project_id") or 0)
    if pid <= 0:
        return {"ok": False, "note": "这个传输任务没有关联项目，无法登记数据版本"}
    url = (t.get("source_path") if t.get("direction") == "pull"
           else t.get("target_path")) or ""
    ds = db.q1("SELECT * FROM project_datasets WHERE id=? AND project_id=?",
               (int(dataset_id), pid)) if dataset_id else None
    if ds and _same_content(int(ds["id"]), files):
        return {"ok": True, "reused": True, "dataset_id": int(ds["id"]),
                "content_hash": digest,
                "note": "文件清单与现有版本一致，已复用该版本，未修改 URL"}
    label = name or (ds or {}).get("name") or "同步数据"
    evidence = ("由数据同步任务 #%s 校验通过（%d 个文件，%s）"
                % (tid, int(manifest.get("files") or 0),
                   "采样指纹" if verify.get("sampled") else "逐文件 sha256"))
    new_id = db.add_project_dataset(pid, label, uid=uid, version=version or "",
                                    url=url, url_type="path", evidence=evidence,
                                    status="candidate")
    if not new_id:
        return {"ok": False, "note": "登记数据版本失败"}
    if files and len(files) == int(manifest.get("files") or 0):
        db.replace_dataset_files(new_id, pid, files, {
            "source": "data_sync", "transfer_id": int(tid),
            "host": manifest.get("host") or "", "root": manifest.get("root") or "",
            "scanned_at": manifest.get("scanned_at") or 0,
        })
    db.update_transfer(tid, dataset_id=new_id)
    return {"ok": True, "reused": False, "dataset_id": new_id,
            "content_hash": digest,
            "note": ("文件清单与原版本不同，已新建版本；旧版本 URL 未改"
                     if ds else "已登记为新的候选数据版本")}
