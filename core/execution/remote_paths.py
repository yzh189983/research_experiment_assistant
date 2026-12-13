"""实验代码在服务器上的落点：可指定的父目录 + 每次运行独立子目录。

约定
----
- 主机有 ``workdir``（远程一般是 ``~/research-runs``，本机是 ``data/local-runs/uN``）；
- 实验可选 ``remote_subdir``：
    * 空 → 直接用主机 workdir；
    * 绝对路径（``/data/...``）或 ``~`` 开头 → 原样作为父目录；
    * 其他相对路径 → 拼在主机 workdir 下；
- 每次运行目录 = 父目录/exp<实验 id>_r<运行 id>，同一实验多次运行互不覆盖；
- 任何 ``..`` 一律拒绝，避免把代码写到预期之外。

这些函数是纯字符串计算，部署、页面展示、接口校验共用同一份规则，
不会出现「设置页说 A 目录、真正上传到 B 目录」的分叉。
"""
import posixpath


class PathError(ValueError):
    """用户填写的目录不合法（可读文案直接返回给前端）。"""


def clean_subdir(raw):
    """规范化用户填写的服务器目录；空串表示「使用主机默认工作目录」。

    返回标准化后的字符串（保留 ``~`` / 绝对 / 相对三种形态），
    非法输入抛 PathError，由调用方转成 400。
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    if "\x00" in s or "\n" in s or "\r" in s:
        raise PathError("目录名不能包含换行或空字符")
    s = s.replace("\\", "/")
    absolute = s.startswith("/")
    tilted = s.startswith("~")
    parts = []
    for p in s.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            raise PathError("目录不能包含 ..：会逃出主机工作目录")
        parts.append(p)
    if not parts:
        return ""
    if tilted:
        # ~、~/xxx、~user/xxx 原样拼接
        return "/".join(parts)
    if absolute:
        return "/" + "/".join(parts)
    return "/".join(parts)


def base_dir(host, exp=None):
    """代码父目录：主机 workdir（或实验指定的 remote_subdir）展开后的字符串。"""
    host_workdir = str((host or {}).get("workdir") or "").strip().rstrip("/")
    if not host_workdir:
        host_workdir = "~/research-runs"
    sub = clean_subdir((exp or {}).get("remote_subdir"))
    if not sub:
        return host_workdir
    if sub == "~" or sub.startswith("~/"):
        return sub
    if sub.startswith("/"):
        return sub
    return host_workdir + "/" + sub


def run_dir(host, exp, run_id):
    """这次运行在服务器上的绝对（或 ~ 相对）目录。"""
    eid = int((exp or {}).get("id") or 0)
    rid = int(run_id or 0)
    return posixpath.join(base_dir(host, exp).rstrip("/"), "exp%d_r%d" % (eid, rid))


def plan_dir(host, exp):
    """还没有运行时，给用户看的「下次会放在哪」：目录前缀 + 运行目录命名规则。"""
    eid = int((exp or {}).get("id") or 0)
    return "%s/exp%d_r<运行号>" % (base_dir(host, exp).rstrip("/"), eid)


def placement(exp, latest_run=None, host=None):
    """给页面/接口用的落点信息；拿不到主机时也返回可读的默认值。"""
    exp = exp or {}
    if host is None:
        host = _resolve_host(exp, latest_run)
    try:
        base = base_dir(host, exp) if host else ""
        planned = plan_dir(host, exp) if host else ""
        error = ""
    except PathError as e:
        # 脏数据（例如库里被手工改成含 ..）不能让整页渲染失败
        base, planned, error = "", "", str(e)
    info = {
        "host_id": int((host or {}).get("id") or 0),
        "host_name": str((host or {}).get("name") or ""),
        "host_kind": str((host or {}).get("kind") or ""),
        "workdir": str((host or {}).get("workdir") or ""),
        "remote_subdir": str(exp.get("remote_subdir") or ""),
        "download_source": str(exp.get("download_source") or ""),
        "remote_base": base,
        "remote_dir": str((latest_run or {}).get("remote_dir") or ""),
        "planned_dir": planned,
    }
    if error:
        info["error"] = error
    return info


def _resolve_host(exp, latest_run=None):
    """按「最近一次运行的主机 → 创建时选的主机 → 本机」找实验的执行主机。"""
    from core import db
    owner = exp.get("user_id")
    hid = int((latest_run or {}).get("host_id") or 0)
    if not hid:
        hid = int(exp.get("default_host_id") or 0)
    host = db.get_host(hid, uid=owner) if hid else None
    if host:
        return host
    if str(exp.get("exec_target") or "") == "local":
        try:
            local_id = db.ensure_local_host(owner)
            return db.get_host(local_id, uid=owner)
        except Exception:
            return None
    return None
