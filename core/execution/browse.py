"""服务器目录浏览：给「代码放哪个文件夹」提供可视化选择。

只为拿「父目录」服务：用户在弹窗里逐级进入目标目录，点「选择此目录」，
最终存下的仍然是 ``experiments.remote_subdir``。不在这里创建 run、不写业务表。

安全边界
--------
- 只能浏览当前用户自己的主机（路由层用 own_host_or_404 校验）；
- 只返回目录，不返回文件内容；
- 新建文件夹只允许单层、不能带 ``/`` 或 ``..``。
"""
import os
import posixpath
import stat as stat_mod

from core import db
from core.execution import backend, ssh_runner


class BrowseError(Exception):
    """目录不存在、没权限、名字非法等；消息可直接展示给用户。"""


def _host(host_id=None, local=False):
    # include_secrets=True：浏览目录要真的连 SSH，脱敏后的 host 没有密码/私钥
    if host_id:
        host = db.get_host(int(host_id), include_secrets=True)
    elif local:
        host = db.get_host(db.ensure_local_host(), include_secrets=True)
    else:
        host = None
    if not host:
        raise BrowseError("找不到可用的执行主机，请先在主机页添加服务器")
    return host


def _abs_path(client, host, raw):
    """把用户/调用方给的路径规范成远端绝对路径。

    空路径用主机 workdir；``~`` 与相对路径都按远端家目录展开；
    其余按 posix 规则规范化（不带 ``..`` 的越界由 normpath 收敛）。
    """
    is_local = backend.is_local(host)
    text = str(raw or "").strip()
    if not text:
        text = str(host.get("workdir") or "~").strip() or "~"
    if text == "~" or text.startswith("~/"):
        text = ssh_runner._resolve_remote_home(client, text, is_local=is_local)
    elif not text.startswith("/"):
        text = ssh_runner._resolve_remote_home(client, "~/" + text, is_local=is_local)
    path = posixpath.normpath(text)
    if is_local:
        path = os.path.normpath(os.path.expanduser(path))
    return path


def _home(client, host):
    return _abs_path(client, host, "~")


def browse(host_id=None, local=False, path=""):
    """列出一层目录。返回 path/parent/dirs/home/workdir。

    path 为空时从主机 workdir 开始；workdir 还没建出来（新主机很常见）就退回
    用户主目录，免得弹窗一打开就是「读取失败」。
    """
    host = _host(host_id, local)
    is_local = backend.is_local(host)
    client = backend.connect(host, timeout=15)

    def _list(target):
        sftp = client.open_sftp()
        try:
            return sftp.listdir_attr(target)
        finally:
            try:
                sftp.close()
            except Exception:
                pass

    try:
        home = _home(client, host)
        workdir = _abs_path(client, host, host.get("workdir") or "~")
        cur = _abs_path(client, host, path)
        try:
            entries = _list(cur)
        except (IOError, OSError) as e:
            if str(path or "").strip() or cur == home:
                raise BrowseError("目录不存在或没有权限：%s" % e)
            # 默认路径（主机 workdir）还没创建：退回主目录，用户可以在里面新建
            cur = home
            try:
                entries = _list(cur)
            except (IOError, OSError) as e2:
                raise BrowseError("目录不存在或没有权限：%s" % e2)
    finally:
        # SSH 连接走缓存池，不能在这里关；本机 close 是空实现
        if is_local:
            try:
                client.close()
            except Exception:
                pass
    dirs = []
    for ent in entries or []:
        name = str(getattr(ent, "filename", "") or "")
        if not name or name in (".", ".."):
            continue
        mode = getattr(ent, "st_mode", 0) or 0
        if not (stat_mod.S_ISDIR(mode) or stat_mod.S_ISLNK(mode)):
            continue
        dirs.append({"name": name, "path": posixpath.join(cur, name)})
    dirs.sort(key=lambda d: d["name"].lower())
    parent = posixpath.dirname(cur.rstrip("/")) or "/"
    if parent == cur.rstrip("/"):
        parent = ""
    return {"path": cur, "parent": parent, "dirs": dirs,
            "home": home, "workdir": workdir,
            "same_as_workdir": cur == workdir,
            "roots": [{"name": "主机工作目录", "path": workdir},
                      {"name": "用户主目录", "path": home}]}


def mkdir(host_id=None, local=False, parent="", name=""):
    """在 parent 下新建一层文件夹，返回新目录绝对路径。"""
    host = _host(host_id, local)
    name = str(name or "").strip()
    if not name or name in (".", ".."):
        raise BrowseError("请填写文件夹名")
    if "/" in name or "\\" in name or "\x00" in name:
        raise BrowseError("文件夹名不能包含 / 或 \\，新建后可在里面继续建子目录")
    if len(name) > 120:
        raise BrowseError("文件夹名太长")
    client = backend.connect(host, timeout=15)
    is_local = backend.is_local(host)
    try:
        cur = _abs_path(client, host, parent)
        target = posixpath.join(cur, name)
        sftp = client.open_sftp()
        try:
            sftp.mkdir(target)
        except (IOError, OSError) as e:
            raise BrowseError("新建文件夹失败（可能已存在或没有权限）：%s" % e)
        finally:
            try:
                sftp.close()
            except Exception:
                pass
        return target
    finally:
        if is_local:
            try:
                client.close()
            except Exception:
                pass
