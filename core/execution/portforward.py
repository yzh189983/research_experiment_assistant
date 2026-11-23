"""端口转发（T-10）：把远程主机上的端口映射到本机 127.0.0.1。

典型用法：远端跑着 TensorBoard(:6006) / Jupyter(:8888) / FastAPI(:8000)，
在终端侧边栏建一条转发，本机浏览器直接开 http://127.0.0.1:<port> 就能访问。

实现：paramiko `transport.open_channel("direct-tcpip", ...)` + 本地 socket 监听。
约束（安全）：
- 只监听 127.0.0.1，不对外网暴露；
- 每个用户最多同时 MAX_PER_USER 条；
- 连接随 Flood 请求建立了会话级 SSH 连接，停止转发即关闭。
"""
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request

import paramiko

from core.execution import ssh_runner

MAX_PER_USER = 8
_IDLE_TIMEOUT = 30

# 建立转发后探测「服务真实路径」：很多服务不在根路径（Jupyter 常见 /jupyter/）
_PATH_CANDIDATES = {
    8888: ["/jupyter/", "/lab", "/tree", "/"],
    8889: ["/jupyter/", "/"],
    6006: ["/", "/#scalars"],
    8000: ["/", "/docs", "/v1/models"],
    5000: ["/", "/docs"],
    8080: ["/", "/docs"],
    3000: ["/", "/login"],
    9090: ["/", "/graph"],
    8265: ["/", "/#/"],
    7860: ["/", "/?__theme=light"],
    8501: ["/"],
}
_DEFAULT_PATHS = ["/", "/index.html", "/docs"]

_JUPYTER_URL_RE = re.compile(
    r"http://[^\s/]+:(?P<port>\d+)(?P<path>/[^\s?]*)\?token=(?P<token>[A-Za-z0-9_\-]+)")
_TITLE_RE = re.compile(r"<title[^>]*>([^<]{1,80})</title>", re.I)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随 302：需要看 Location 判断真实入口。"""

    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http(url, timeout=1.4):
    """探测本机转发端口，返回 (status, location, html)；连不上给 (0, '', '')。"""
    req = urllib.request.Request(url, headers={"User-Agent": "rekit-forward-probe"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.headers.get("Location") or "", r.read(4096).decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location") or "", ""
    except Exception:  # noqa: BLE001 - 服务没起来 / 超时都算探测失败
        return 0, "", ""


class ForwardError(Exception):
    pass


class _Item:
    """一条转发：本地监听 + 每连接一条 direct-tcpip 通道。"""

    def __init__(self, uid, host, remote_host, remote_port, local_port):
        self.id = secrets.token_hex(4)
        self.uid = uid
        self.host_id = host["id"]
        self.host_label = host.get("name") or host.get("host") or ""
        self.remote_host = remote_host
        self.remote_port = int(remote_port)
        self.local_port = int(local_port)
        self.created_at = time.time()
        self.connections = 0
        self.last_error = ""
        self.closed = False
        self.path = "/"          # 服务真实入口路径，如 /jupyter/
        self.token = ""          # Jupyter 之类需要票据时带上
        self.service = ""        # 从页面 <title> 猜到的服务名
        self.probed = False
        self._client = None
        self._server = None
        self._threads = []

    # ---- 生命周期 ----
    def open(self, ssh_host):
        self._client = ssh_runner.connect(ssh_host)
        transport = self._client.get_transport()
        if transport:
            transport.set_keepalive(20)
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._server.bind(("127.0.0.1", self.local_port))
        except OSError as e:
            self.close()
            raise ForwardError(f"本地端口 {self.local_port} 绑定失败：{e}")
        self._server.listen(16)
        self.local_port = self._server.getsockname()[1]
        t = threading.Thread(target=self._accept_loop, daemon=True)
        t.start()
        self._threads.append(t)
        return self

    def _accept_loop(self):
        while not self.closed:
            try:
                conn, addr = self._server.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._handle, args=(conn, addr), daemon=True).start()

    def _handle(self, conn, addr):
        chan = None
        try:
            transport = self._client.get_transport() if self._client else None
            if not transport or not transport.is_active():
                raise ForwardError("SSH 连接已断开")
            chan = transport.open_channel(
                "direct-tcpip", (self.remote_host, self.remote_port), addr)
        except Exception as e:  # noqa: BLE001 - 远端拒绝/断开都归到同一提示
            self.last_error = str(e)[:200]
            try:
                conn.close()
            except OSError:
                pass
            return
        threading.Thread(target=self._pump, args=(conn, chan), daemon=True).start()
        threading.Thread(target=self._pump, args=(chan, conn), daemon=True).start()

    @staticmethod
    def _pump(src, dst):
        """socket 与 paramiko.Channel 都有 recv/sendall/close，可直接对拷。"""
        try:
            while True:
                data = src.recv(32768)
                if not data:
                    break
                dst.sendall(data)
        except Exception:  # noqa: BLE001 - 任一方向断开即收尾
            pass
        finally:
            for x in (src, dst):
                try:
                    x.close()
                except Exception:  # noqa: BLE001
                    pass

    # ---- 服务识别 ----
    def _jupyter_tokens(self):
        """从远端 `jupyter server list` 里取本端口的 (path, token) 候选。"""
        out = []
        if not self._client:
            return out
        try:
            _code, txt, _err = ssh_runner.run(
                self._client, "jupyter server list 2>/dev/null", timeout=6)
        except Exception:  # noqa: BLE001 - 没有 jupyter 或连接抖动都跳过
            return out
        for m in _JUPYTER_URL_RE.finditer(txt or ""):
            if int(m.group("port")) != self.remote_port:
                continue
            pair = (m.group("path"), m.group("token"))
            if pair not in out:
                out.append(pair)
        return out

    def detect(self):
        """探测真实入口路径（+ Jupyter token），让 url 能一次点开。"""
        base = f"http://127.0.0.1:{self.local_port}"
        path, token, service, ok = "/", "", self.service, False

        # Jupyter：/jupyter/ 无论 token 对错都 302，必须用 api/status 严格校验
        if self.remote_port == 8888:
            pairs = self._jupyter_tokens()
            for p, tok in pairs + [(p, "") for p, _t in pairs]:
                url = f"{base}{p}api/status" + (f"?token={tok}" if tok else "")
                st, _loc, _html = _http(url, timeout=2.0)
                if st == 200:
                    path, token, ok = p, tok, True
                    break
            if not ok:   # token 全失效时仍给出 base_url，至少能到登录页
                for p, _t in pairs:
                    st, _loc, _html = _http(base + p)
                    if st in (200, 302):
                        path, ok = p, True
                        break

        if not ok:
            for p in _PATH_CANDIDATES.get(self.remote_port, _DEFAULT_PATHS):
                st, _loc, html = _http(base + p)
                if st in (200, 302, 401, 403):
                    path, ok = p, True
                    m = _TITLE_RE.search(html or "")
                    if m:
                        service = m.group(1).strip()
                    break

        # 根路径可访问时才退回 "/"
        self.path = path or "/"
        self.token = token
        self.service = service or ""
        self.probed = ok
        return ok

    def close(self):
        self.closed = True
        try:
            if self._server:
                self._server.close()
        except OSError:
            pass
        try:
            if self._client:
                self._client.close()
        except Exception:  # noqa: BLE001
            pass

    def info(self):
        base = f"http://127.0.0.1:{self.local_port}"
        path = self.path if self.path.startswith("/") else "/" + self.path
        query = f"?token={self.token}" if self.token else ""
        return {
            "id": self.id,
            "host_id": self.host_id,
            "host": self.host_label,
            "remote_host": self.remote_host,
            "remote_port": self.remote_port,
            "local_port": self.local_port,
            "base_url": base,
            "path": path,
            "url": base + path + query,
            "service": self.service,
            "probed": self.probed,
            "has_token": bool(self.token),
            "connections": self.connections,
            "created_at": self.created_at,
            "error": self.last_error,
        }


class ForwardManager:
    def __init__(self):
        self._items = {}
        self._lock = threading.Lock()

    def start(self, host, remote_port, remote_host="127.0.0.1", local_port=0, uid=None):
        remote_port = int(remote_port or 0)
        if not (0 < remote_port < 65536):
            raise ForwardError("远程端口需在 1-65535 之间")
        local_port = int(local_port or 0)
        if local_port and not (1024 <= local_port < 65536):
            raise ForwardError("本地端口需在 1024-65535 之间（避免占用系统端口）")
        with self._lock:
            mine = [i for i in self._items.values() if i.uid == uid and not i.closed]
            if len(mine) >= MAX_PER_USER:
                raise ForwardError(f"同时最多 {MAX_PER_USER} 条转发，先停掉不用的")
            item = _Item(uid, host, remote_host or "127.0.0.1", remote_port, local_port)
            self._items[item.id] = item
        try:
            item.open(host)
        except Exception:
            with self._lock:
                self._items.pop(item.id, None)
            raise
        try:
            item.detect()   # 尽快算出可直接打开的 URL；探测失败不影响转发本身
        except Exception:  # noqa: BLE001
            pass
        return item.info()

    def probe(self, fid, uid=None):
        """重新探测服务入口路径（服务晚于转发启动时用）。"""
        with self._lock:
            item = self._items.get(fid)
        if not item or item.closed:
            raise ForwardError("转发不存在或已停止")
        if uid is not None and item.uid != uid:
            raise ForwardError("无权操作该转发")
        try:
            item.detect()
        except Exception as e:  # noqa: BLE001
            raise ForwardError(f"识别失败：{e}")
        return item.info()

    def stop(self, fid, uid=None):
        with self._lock:
            item = self._items.pop(fid, None)
        if not item:
            raise ForwardError("转发不存在或已停止")
        if uid is not None and item.uid != uid:
            self._items[fid] = item
            raise ForwardError("无权操作该转发")
        item.close()
        return True

    def list(self, uid=None, host_id=None):
        with self._lock:
            items = list(self._items.values())
        out = []
        for i in items:
            if i.closed:
                continue
            if uid is not None and i.uid != uid:
                continue
            if host_id and i.host_id != int(host_id):
                continue
            out.append(i.info())
        return out

    def stop_host(self, host_id, uid=None):
        for i in self.list(uid=uid, host_id=host_id):
            try:
                self.stop(i["id"], uid)
            except ForwardError:
                pass

    def stop_all(self, uid=None):
        for i in self.list(uid=uid):
            try:
                self.stop(i["id"], uid)
            except ForwardError:
                pass


_manager = ForwardManager()


def manager():
    return _manager
