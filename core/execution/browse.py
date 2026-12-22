"""服务器目录浏览：给「代码放哪个文件夹」提供可视化选择。

两处使用：
- /api/browse：已保存的主机（本机或 SSH），给「代码放哪个文件夹」弹窗逐级选择；
- /api/hosts/probe：服务器页添加/编辑表单里的工作目录下拉框——用表单里
  尚未保存的连接参数新开一条连接，自动测试凭据并列出候选目录。

只为拿「父目录 / 工作目录」服务，不在这里创建 run、不写业务表。

安全边界
--------
- 已保存主机只能浏览当前用户自己的（路由层用 own_host_or_404 校验）；
- 表单探测只返回目录，不返回文件内容，也不落库；
- 新建文件夹只允许单层、不能带 ``/`` 或 ``..``。
"""
import os
import posixpath
import stat as stat_mod

from core import db
from core.execution import backend, local_runner, ssh_runner

DEFAULT_WORKDIR = "~/research-runs"
_PROBE_TIMEOUT = 10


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


def _list_dir(client, target):
    sftp = client.open_sftp()
    try:
        return sftp.listdir_attr(target)
    finally:
        try:
            sftp.close()
        except Exception:
            pass


def _browse_client(client, host, path=""):
    """在已连上的连接上列出一层目录（调用方负责建连与关连接）。

    path 为空时从主机 workdir 开始；workdir 还没建出来（新主机很常见）就退回
    用户主目录，免得一打开就是「读取失败」。fallback_from 记录被退回的原目录，
    没发生退回时为空串。
    """
    home = _home(client, host)
    workdir = _abs_path(client, host, host.get("workdir") or "~")
    cur = _abs_path(client, host, path) if str(path or "").strip() else workdir
    fallback_from = ""
    try:
        entries = _list_dir(client, cur)
    except (IOError, OSError) as e:
        if str(path or "").strip() or cur == home:
            raise BrowseError("目录不存在或没有权限：%s" % e)
        # 默认路径（主机 workdir）还没创建：退回主目录，用户可以在里面新建 / 另选
        fallback_from = cur
        cur = home
        try:
            entries = _list_dir(client, cur)
        except (IOError, OSError) as e2:
            raise BrowseError("目录不存在或没有权限：%s" % e2)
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
            "fallback_from": fallback_from,
            "roots": [{"name": "主机工作目录", "path": workdir},
                      {"name": "用户主目录", "path": home}]}


def browse(host_id=None, local=False, path=""):
    """列出一层目录。返回 path/parent/dirs/home/workdir。"""
    host = _host(host_id, local)
    is_local = backend.is_local(host)
    client = backend.connect(host, timeout=15)
    try:
        return _browse_client(client, host, path)
    finally:
        # SSH 连接走缓存池，不能在这里关；本机 close 是空实现
        if is_local:
            try:
                client.close()
            except Exception:
                pass


def probe(host, path=""):
    """表单里未保存（或刚改过）的主机：自动测试连接并列出工作目录。

    返回 ``(data, info)``：data 与 browse() 结构相同，另带 default_path
    （默认目录 ~/research-runs 的绝对路径）；info 与 test_connection 的环境信息一致。

    不复用连接池：连接池按 host:port:username:auth_type 命中，改了密码 / 私钥
    也会复用旧连接，测不出表单里的凭据是否真的能连上。
    """
    is_local = backend.is_local(host)
    if is_local:
        client = local_runner.connect(host)
    else:
        client = ssh_runner.connect(host, timeout=_PROBE_TIMEOUT)
    try:
        # 同一条连接上完成自检与列目录，避免两次握手
        info = ssh_runner.connection_info(client, host)
        data = _browse_client(client, host, path)
        data["default_path"] = _abs_path(client, host, DEFAULT_WORKDIR)
    finally:
        try:
            client.close()
        except Exception:
            pass
    return data, info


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
