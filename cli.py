#!/usr/bin/env python3
"""rekit —— 科研实验助手命令行。

把 Web 界面能干的事搬到终端：建实验、出方案、写代码、部署跑、盯进度、看报告。
只依赖标准库，服务没起时自动在后台拉起。

    rekit                     概览
    rekit auto -i 想法.md     一句话从想法跑到报告
    rekit run 3 --follow      部署并实时跟随
"""
import argparse
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

def _find_root():
    """定位项目根目录（有 app.py 的那层），支持在任意目录调用。"""
    env = os.environ.get("REKIT_ROOT")
    if env and os.path.exists(os.path.join(env, "app.py")):
        return os.path.abspath(env)
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.exists(os.path.join(here, "app.py")):
        return here
    cwd = os.getcwd()
    if os.path.exists(os.path.join(cwd, "app.py")):
        return cwd
    return here


ROOT = _find_root()
sys.path.insert(0, ROOT)

import config
from core import auth, crypto

_srv = config.load_global_config()["server"]
HOST = os.environ.get("REKIT_HOST", _srv.get("host", "127.0.0.1"))
PORT = int(os.environ.get("REKIT_PORT", _srv.get("port", 7788)))
SCHEME = os.environ.get("REKIT_SCHEME", _srv.get("scheme", "https"))
BASE = f"{SCHEME}://{HOST}:{PORT}"
SERVER_LOG = os.path.join(ROOT, "data", "server.log")
SERVER_PID = os.path.join(ROOT, "data", "server.pid")
TOKEN_FILE = os.path.join(ROOT, "data", "cli_token")


def _auth_token():
    """令牌优先级：环境变量 > 本地文件。"""
    env = os.environ.get("REKIT_TOKEN")
    if env:
        return env.strip()
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return crypto.decrypt(f.read().strip())
    except Exception:
        return ""


def _save_token(token):
    os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(crypto.encrypt(token.strip()))
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except Exception:
        pass


def _clear_token():
    try:
        os.remove(TOKEN_FILE)
    except Exception:
        pass

# ---------------- 终端样式 ----------------

_NO_COLOR = bool(os.environ.get("NO_COLOR")) or not sys.stdout.isatty()


class C:
    R = "\033[0m"
    B = "\033[1m"
    D = "\033[2m"
    G = "\033[32m"
    RE = "\033[31m"
    Y = "\033[33m"
    BL = "\033[34m"
    CY = "\033[36m"
    GY = "\033[90m"


def c(text, *styles):
    if _NO_COLOR:
        return str(text)
    return "".join(styles) + str(text) + C.R


def say(msg=""):
    print(msg, flush=True)


def ok(msg):
    say(f"  {c('✓', C.G)} {msg}")


def err(msg):
    say(f"  {c('✕', C.RE)} {msg}")


def warn(msg):
    say(f"  {c('!', C.Y)} {msg}")


def hint(msg):
    say(f"  {c(msg, C.GY)}")


def title(msg):
    say(f"\n{c(msg, C.B)}")


def rule():
    w = min(shutil.get_terminal_size((80, 20)).columns, 76)
    say(c("─" * w, C.GY))


# ---------------- HTTP ----------------


def _opener():
    """本地自签证书默认不校验证书；可用 REKIT_TLS_VERIFY=1 强制校验。"""
    ctx = ssl.create_default_context()
    if (SCHEME == "https" and HOST in ("127.0.0.1", "localhost", "::1")
            and not os.environ.get("REKIT_TLS_VERIFY")):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))


class CliError(Exception):
    pass


def api(method, path, body=None, timeout=120, base=None):
    url = (base or BASE) + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    token = _auth_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # 本地服务不走系统代理
    opener = _opener()
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error") or detail
        except Exception:
            pass
        raise CliError(f"{e.code} {detail[:300]}")
    except urllib.error.URLError as e:
        raise CliError(f"连不上服务 {BASE}：{e.reason}")
    except socket.timeout:
        raise CliError("请求超时")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def server_alive(timeout=1.5):
    """探测服务是否监听：用公开的 /login 端点。

    鉴权模式下 /api/* 未登录会返回 401，不能用它判断存活（会误判成服务没起）。
    只要 /login 能返回任意 HTTP 响应，就说明服务活着。
    """
    opener = _opener()
    try:
        with opener.open(BASE + "/login", timeout=timeout) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500   # 401/403 也算服务活着
    except Exception:
        return False


def _gunicorn_cmd():
    """A8：生产模式用 gunicorn；没装就返回 None，交给调用方回退。"""
    import importlib.util
    if not importlib.util.find_spec("gunicorn"):
        return None
    workers = os.environ.get("REKIT_GUNICORN_WORKERS") or "4"
    threads = os.environ.get("REKIT_GUNICORN_THREADS") or "8"
    klass = os.environ.get("REKIT_GUNICORN_WORKER_CLASS") or "gthread"
    cmd = [sys.executable, "-m", "gunicorn", "-w", str(workers),
           "-k", str(klass), "--threads", str(threads), "--timeout", "120",
           "--access-logfile", "-", "-b", f"{HOST}:{PORT}"]
    if SCHEME == "https":
        cert = os.path.join(ROOT, "data", "certs", "local-cert.pem")
        key = os.path.join(ROOT, "data", "certs", "local-key.pem")
        if os.path.exists(cert) and os.path.exists(key):
            cmd += ["--certfile", cert, "--keyfile", key]
    return cmd + ["app:app"]


def ensure_server(quiet=False, prod=False):
    """服务没起就在后台拉起来，等它可用。prod=True 优先用 gunicorn（REKIT_ROLE=web）。"""
    if server_alive():
        return True
    if not quiet:
        hint("服务未运行，正在后台启动…")
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    log = open(SERVER_LOG, "a", buffering=1)
    env = dict(os.environ, PORT=str(PORT))
    cmd = [sys.executable, os.path.join(ROOT, "app.py")]
    if prod:
        gcmd = _gunicorn_cmd()
        if gcmd:
            cmd = gcmd
            env["REKIT_ROLE"] = "web"     # 执行与巡检交给 python -m core.execution.daemon
        elif not quiet:
            hint("未安装 gunicorn，已回退到单进程模式（pip install gunicorn 后可用 --prod）")
    try:
        p = subprocess.Popen(
            cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True, env=env,
        )
        with open(SERVER_PID, "w") as f:
            f.write(str(p.pid))
    except Exception as e:
        raise CliError(f"启动服务失败：{e}")
    for _ in range(40):
        time.sleep(0.5)
        if server_alive():
            if not quiet:
                ok(f"服务已就绪 {c(BASE, C.GY)}")
            return True
    raise CliError(f"服务启动超时，看日志：{SERVER_LOG}")


def _read_pid():
    try:
        with open(SERVER_PID) as f:
            return int(f.read().strip())
    except Exception:
        return None


def _pids_on_port():
    """pid 文件丢了也能把占着端口的进程找出来（macOS/Linux 都靠 lsof）。"""
    try:
        out = subprocess.run(["lsof", "-ti", f"tcp:{PORT}"],
                             capture_output=True, text=True, timeout=5).stdout
        return [int(x) for x in out.split() if x.isdigit()]
    except Exception:
        return []


def stop_server():
    pids = {p for p in (_read_pid(),) if p}
    pids.update(_pids_on_port())
    if not pids:
        hint("服务没在运行")
        return
    import signal
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            err(f"没有权限结束进程 {pid}")
    for _ in range(30):
        if not server_alive(0.4):
            break
        time.sleep(0.3)
    else:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    try:
        os.remove(SERVER_PID)
    except Exception:
        pass
    ok("服务已停止")


# ---------------- SSE ----------------


def sse(exp_id, on_event, stop_on_summary=True, idle_timeout=600, run_id=None):
    """订阅实验事件流。断线自动重连，直到当前 run 结束。

    run_id 必须传：缓冲区按实验存，会重放上一次运行的事件，
    不过滤的话会收到旧的「已完成」而立刻返回。
    """
    url = f"{BASE}/api/experiments/{exp_id}/stream"
    opener = _opener()
    last = time.time()
    retries = 0
    while True:
        if time.time() - last > idle_timeout:
            return "timeout"
        try:
            hdrs = {"Accept": "text/event-stream"}
            token = _auth_token()
            if token:
                hdrs["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(url, headers=hdrs)
            with opener.open(req, timeout=idle_timeout) as r:
                retries = 0
                for raw in r:
                    line = raw.decode("utf-8", "replace").rstrip("\n")
                    if not line.startswith("data: "):
                        last = time.time()
                        continue
                    last = time.time()
                    try:
                        ev = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
                    rid = ev.get("run_id")
                    mine = rid is None or run_id is None or rid == run_id
                    if on_event(ev) == "stop":
                        return "stopped"
                    if not mine:
                        continue
                    if ev.get("type") == "status" and ev.get("status") in ("done", "failed"):
                        return "finished"
                    if stop_on_summary and ev.get("type") == "summary":
                        return "finished"
        except (urllib.error.URLError, socket.timeout, ConnectionResetError):
            retries += 1
            if retries > 20:
                return "lost"
            time.sleep(min(2 * retries, 6))


# ---------------- 展示 ----------------


def spark(vals, width=32):
    bars = "▁▂▃▄▅▆▇█"
    v = vals[-width:]
    if not v:
        return ""
    lo, hi = min(v), max(v)
    if hi - lo < 1e-12:
        return bars[3] * len(v)
    return "".join(bars[min(7, int((x - lo) / (hi - lo) * 7))] for x in v)


def fmt_num(v):
    if v is None:
        return "—"
    a = abs(v)
    if a >= 1000:
        return f"{v:.0f}"
    if a >= 1:
        return f"{v:.4f}"
    if a >= 0.001:
        return f"{v:.5f}"
    return f"{v:.3e}"


def fmt_dur(sec):
    if not sec or sec < 0:
        return "—"
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


STATUS_TEXT = {
    "draft": ("待开始", C.GY), "planned": ("方案就绪", C.GY), "coded": ("代码就绪", C.GY),
    "running": ("运行中", C.CY), "uploading": ("上传中", C.CY), "setup": ("配置环境", C.CY),
    "pending": ("排队中", C.CY), "done": ("已完成", C.G), "finished": ("已完成", C.G),
    "failed": ("失败", C.RE), "lost": ("失联", C.RE), "stopped": ("已停止", C.Y),
}


def status_str(st):
    label, color = STATUS_TEXT.get(st, (st or "未知", C.GY))
    return c(f"● {label}", color)


def one_line(msg, width=76):
    msg = " ".join(str(msg).split())
    return msg if len(msg) <= width else msg[:width - 1] + "…"


def disp_width(s):
    """粗略计算显示宽度（中文按 2 算）。"""
    w = 0
    for ch in s:
        w += 2 if ord(ch) > 0x2E80 else 1
    return w


# ---------------- 命令 ----------------

def exp_or_die(eid):
    try:
        return api("GET", f"/api/experiments/{eid}")
    except CliError as e:
        if "404" in str(e):
            err(f"实验 #{eid} 不存在")
            sys.exit(1)
        raise


_REQUIRED_PACKAGES = (
    ("flask", "flask"), ("flask_sock", "flask-sock"), ("paramiko", "paramiko"),
    ("cryptography", "cryptography"), ("docx", "python-docx"), ("pypdf", "pypdf"),
    ("requests", "requests"), ("simple_websocket", "simple-websocket"),
)


def _check_dependencies(fix=False):
    """检查运行依赖是否齐全；--fix 时打印可一键执行的安装命令。"""
    import importlib.util
    missing = []
    for module, package in _REQUIRED_PACKAGES:
        try:
            if importlib.util.find_spec(module) is None:
                missing.append(package)
        except (ImportError, ValueError):
            missing.append(package)
    if not missing:
        ok("Python 依赖齐全")
        return
    err(f"缺少依赖：{' '.join(missing)}")
    req = os.path.join(ROOT, "requirements.txt")
    cmd = f'"{sys.executable}" -m pip install -r "{req}"'
    hint(f"安装命令：{cmd}")
    if fix:
        say(f"  正在安装… {cmd}")
        rc = subprocess.call([sys.executable, "-m", "pip", "install", "-r", req])
        if rc == 0:
            ok("依赖安装完成，建议重启服务：rekit server restart")
        else:
            err("依赖安装失败，请手动执行上面的命令")


def cmd_worker(args):
    """独立执行器：轮询 pending run，靠租约保证同一 run 只被一个进程执行。"""
    from core.execution import worker as executor
    title("执行器")
    say(f"owner = {executor.owner_id()}")
    say(f"轮询间隔 = {getattr(args, 'poll', 5.0)}s（Ctrl-C 退出）")
    executor.Executor(poll=getattr(args, "poll", 5.0)).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        say("已停止")


def cmd_doctor(args):
    code = _data_checks(args)
    if getattr(args, "data", False) or getattr(args, "json", False):
        return code
    title("环境体检")
    _check_dependencies(fix=getattr(args, "fix", False))
    say()
    ensure_server()
    ok(f"服务 {BASE}")

    s = api("GET", "/api/settings")
    llm = s.get("llm", {})
    if llm.get("api_key") and "*" not in llm.get("api_key", "*"):
        r = api("POST", "/api/llm/test")
        if r.get("ok"):
            ok(f"大模型可用：{llm.get('model')} @ {llm.get('base_url')}")
        else:
            err(f"大模型不可用：{one_line(r.get('error'), 100)}")
    else:
        hint("大模型未配置（只能用占位方案和占位代码）→ rekit config --edit")

    hosts = api("GET", "/api/hosts")
    if not hosts:
        hint("还没有服务器 → rekit host add")
    for h in hosts:
        say()
        r = api("POST", f"/api/hosts/{h['id']}/test")
        if r.get("ok"):
            info = r["info"]
            ok(f"{h['name']} {h['username']}@{h['host']}:{h['port']}  "
               f"{info.get('os','')[:28]} | {info.get('python','').strip()[:20]}")
            if info.get("has_gpu"):
                hint(f"GPU: {info.get('gpu','').strip()[:60]}")
        else:
            err(f"{h['name']} 连接失败：{one_line(r.get('error'), 90)}")
    return code


def cmd_envcheck(args):
    """E5：对「这一次实验、这一台机器」做开跑前体检。"""
    ensure_server()
    d = exp_or_die(args.id)
    payload = {}
    if getattr(args, "host", None):
        payload["host_id"] = args.host
    if getattr(args, "refresh", False):
        payload["refresh"] = True
    r = api("POST", f"/api/experiments/{d['id']}/envcheck", payload)
    if getattr(args, "json", False):
        say(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else 1
    title(f"环境体检 · #{d['id']} {one_line(d.get('title'), 40)}")
    if not r.get("checks"):
        err(one_line(r.get("error") or r.get("summary") or "体检未返回结果", 200))
        return 1
    icon = {"ok": c("✓", C.G), "warn": c("!", C.Y), "fail": c("✗", C.RE)}
    for item in r["checks"]:
        say(f"  {icon.get(item.get('status'), '?')} {item.get('label')}  "
            f"{one_line(item.get('detail'), 110)}")
        if item.get("fix") and item.get("status") != "ok":
            say(f"      {c('修复：' + item['fix'], C.GY)}")
    say()
    if r.get("cached"):
        hint("（结果来自 10 分钟内的缓存，--refresh 可重新体检）")
    if r.get("ok"):
        ok(r.get("summary") or "全部检查通过")
    else:
        err(r.get("summary") or "体检未通过")
    return 0 if r.get("ok") else 1


def cmd_list(args):
    ensure_server()
    exps = api("GET", "/api/experiments")
    if not exps:
        hint("还没有实验 → rekit new")
        return
    title("实验列表")
    for e in exps:
        say(f"  {c('#' + str(e['id']), C.GY).ljust(6)} {status_str(e['status'])}  "
            f"{one_line(e['title'], 48)}  {c(str(e['run_count']) + ' 次运行', C.GY)}")


def cmd_show(args):
    ensure_server()
    d = exp_or_die(args.id)
    p = d.get("plan")
    title(f"#{d['id']}  {d['title']}")
    say(f"  状态 {status_str(d['status'])}")
    rule()

    say(c("创新点", C.GY))
    say("  " + "\n  ".join(textwrap_wrap(d["innovation"], 72)))

    if not p:
        hint("还没有方案 → rekit plan " + str(d["id"]))
        return

    say()
    say(c("实验方案", C.GY))
    say(f"  核心命题  {p.get('core_claim','')}")
    if p.get("hypothesis"):
        say("  假设")
        for h in p["hypothesis"]:
            say(f"    · {h}")
    if p.get("metrics"):
        say("  指标      " + "、".join(
            f"{m['name']}{'↑' if m.get('higher_better', True) else '↓'}" for m in p["metrics"]))
    if p.get("baselines"):
        say("  基线      " + "、".join(p["baselines"]))
    if p.get("ablations"):
        say("  消融      " + "、".join(p["ablations"]))

    code = d.get("code")
    if code:
        say()
        say(c("代码", C.GY) + f"  {len(code.get('files', []))} 个文件: "
            + ", ".join(f["path"] for f in code.get("files", [])))

    run = d.get("latest_run")
    if run:
        say()
        say(c("最近运行", C.GY))
        say(f"  run #{run['id']}  {status_str(run['status'])}  "
            f"exit={run.get('exit_code') or '—'}  "
            f"耗时 {fmt_dur((run.get('finished_at') or time.time()) - (run.get('started_at') or time.time()))}")

    if d.get("summary"):
        say()
        print_summary(d["summary"])


def textwrap_wrap(s, width):
    out, cur = [], ""
    for ch in s:
        cur += ch
        if disp_width(cur) >= width - 2 or ch == "\n":
            out.append(cur.rstrip("\n"))
            cur = ""
    if cur:
        out.append(cur)
    return out


def read_idea(arg):
    """-i @文件 时读本地文稿；.docx / .pdf 也能读（复用 core.extract）。"""
    path = os.path.expanduser(arg[1:])
    if not os.path.isfile(path):
        err(f"找不到文件：{path}")
        sys.exit(1)
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from core import extract
        text = extract.extract_path(path)
    except Exception as e:
        try:                                  # 退化成纯文本读
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except Exception:
            err(f"读取失败：{e}")
            sys.exit(1)
    hint(f"已从 {path} 读取创新点（{len(text)} 字）")
    return text


def cmd_new(args):
    ensure_server()
    title_new = args.title
    innovation = args.innovation

    if innovation and innovation.startswith("@"):
        innovation = read_idea(innovation)

    if not title_new:
        title_new = input(c("实验标题：", C.B)).strip()
    if not innovation:
        say(c("写下你的创新点（写完按 Ctrl-D 结束，或先写到文件用 -i @文件）", C.GY))
        lines = []
        try:
            while True:
                lines.append(input())
        except EOFError:
            pass
        innovation = "\n".join(lines).strip()

    if len(innovation) < 10:
        err("创新点太短了，至少写 10 个字")
        sys.exit(1)

    r = api("POST", "/api/experiments",
            {"title": title_new or "未命名实验", "innovation": innovation})
    ok(f"实验 #{r['id']} 已创建")
    hint(f"下一步：rekit plan {r['id']}")


def _wait_job(eid, kind, label, timeout=300):
    """等后台 job 完成，边等边转圈；一旦事件流里出现错误就立刻退出。"""
    t0 = time.time()
    frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    i = 0
    while time.time() - t0 < timeout:
        d = api("GET", f"/api/experiments/{eid}")
        done = (kind == "plan" and d.get("plan")) or (kind == "code" and d.get("code"))
        if done:
            say(f"\r  {c('✓', C.G)} {label}完成{' ' * 24}")
            return d["plan"] if kind == "plan" else d["code"]

        for ev in reversed(d.get("events") or []):
            if ev.get("level") == "error" and ev.get("ts", 0) > t0 - 5:
                say("")
                raise CliError(one_line(ev.get("message"), 200))
        if sys.stdout.isatty():
            sys.stdout.write(f"\r  {c(frames[i % 10], C.CY)} {label}中… {int(time.time()-t0)}s ")
            sys.stdout.flush()
        i += 1
        time.sleep(1.2)
    say("")
    raise CliError(f"{label}超时，去网页看看发生了什么：{BASE}/exp/{eid}")


def cmd_plan(args):
    ensure_server()
    exp_or_die(args.id)
    api("POST", f"/api/experiments/{args.id}/plan", {"feedback": args.feedback or ""})
    p = _wait_job(args.id, "plan", "生成方案")
    say()
    say(f"  {c(p['title'], C.B)}")
    say(f"  {one_line(p.get('core_claim'), 72)}")
    if p.get("hypothesis"):
        for h in p["hypothesis"]:
            say(f"   · {one_line(h, 70)}")
    say()
    hint(f"下一步：rekit code {args.id}")


def cmd_code(args):
    ensure_server()
    exp_or_die(args.id)
    api("POST", f"/api/experiments/{args.id}/code", {"feedback": args.feedback or ""})
    code = _wait_job(args.id, "code", "编写代码")
    say()
    for f in code.get("files", []):
        n = len(f.get("content", "").split("\n"))
        say(f"  {c('▸', C.CY)} {f['path']}  {c(f'{n} 行', C.GY)}")
    if code.get("notes"):
        say()
        hint(one_line(code["notes"], 74))
    say()
    hint(f"下一步：rekit run {args.id} --follow")


def cmd_run(args):
    ensure_server()
    d = exp_or_die(args.id)
    eid = args.id

    if not d.get("plan"):
        hint("还没有方案，先生成")
        cmd_plan(argparse.Namespace(id=eid, feedback=None))
    d = exp_or_die(eid)
    if not d.get("code"):
        hint("还没有代码，先生成")
        cmd_code(argparse.Namespace(id=eid, feedback=None))

    host_id = args.host
    hosts = api("GET", "/api/hosts")
    if not hosts:
        err("还没有服务器 → rekit host add")
        sys.exit(1)
    if host_id is None:
        if len(hosts) == 1:
            host_id = hosts[0]["id"]
        else:
            title("选择服务器")
            for i, h in enumerate(hosts, 1):
                say(f"  [{i}] {h['name']}  {h['username']}@{h['host']}:{h['port']}")
            try:
                pick = input(c("序号：", C.B)).strip()
            except EOFError:
                pick = "1"
            host_id = hosts[int(pick or 1) - 1]["id"]
    host = next((h for h in hosts if h["id"] == host_id), None)
    if not host:
        err("主机不存在")
        sys.exit(1)

    say()
    say(f"  {c('▸', C.CY)} 部署到 {c(host['name'], C.B)} ({host['username']}@{host['host']})")
    r = api("POST", f"/api/experiments/{eid}/run", {"host_id": host_id})
    run_id = r["run_id"]
    say(f"  {c('▸', C.CY)} run #{run_id} 已排队")
    say()

    if args.detach:
        ok("已提交，后台运行中")
        hint(f"查看进度：rekit logs {eid} -f    /    rekit watch {eid}")
        return

    follow(eid, run_id, show_metrics=not args.no_metrics)


def follow(eid, run_id, show_metrics=True):
    """实时跟随日志直到结束，然后打印总结。"""
    series = {}
    state = {"stage": "启动中", "t0": time.time(), "exit": None}
    last_draw = 0.0
    metrics_mode = show_metrics

    def draw_status(force=False):
        nonlocal last_draw
        if not sys.stdout.isatty():
            return
        now = time.time()
        if not force and now - last_draw < 0.5:
            return
        last_draw = now
        el = fmt_dur(now - state["t0"])
        tail = ""
        if series:
            name = max(series, key=lambda k: len(series[k]))
            vals = [p["v"] for p in series[name][-1:]]
            tail = f"  {name}={fmt_num(vals[0])}" if vals else ""
        line = f"\r  {c('●', C.CY)} {state['stage']}  {c(el, C.GY)}{tail}          "
        sys.stdout.write(line)
        sys.stdout.flush()

    def on_event(ev):
        # SSE 的缓冲区按实验存，会重放上一次运行的日志，这里按 run_id 过滤
        rid = ev.get("run_id")
        if rid is not None and rid != run_id:
            return None
        t = ev.get("type")
        if t == "log":
            line = ev.get("line", "")
            if line.startswith("@@METRIC"):
                if metrics_mode:
                    kv = dict(p.split("=", 1) for p in line[8:].split() if "=" in p)
                    name = kv.get("name", "?")
                    try:
                        val = float(kv.get("value", "nan"))
                    except ValueError:
                        return None
                    series.setdefault(name, []).append({"v": val})
                    if sys.stdout.isatty():
                        say(f"\r  {c('·', C.GY)} {name:<18}{c(fmt_num(val), C.B)}"
                            f"  {c(spark([p['v'] for p in series[name]]), C.G)}   ")
                    else:
                        say(f"{name}={fmt_num(val)}")
                    return None
                return None
            if not sys.stdout.isatty() and not line.strip():
                return None
            say(f"  {c('│', C.GY)} {line}")
        elif t == "note":
            lvl = ev.get("level")
            mark = c("!", C.Y) if lvl == "warn" else (c("✕", C.RE) if lvl == "error" else c("▸", C.CY))
            say(f"  {mark} {ev.get('message','')}")
            state["stage"] = one_line(ev.get("message", ""), 30)
        elif t == "status":
            st = ev.get("status")
            state["stage"] = STATUS_TEXT.get(st, (st, ""))[0]
            if st in ("setup", "running", "uploading"):
                state["t0"] = time.time() if st == "running" else state["t0"]
        elif t == "summary":
            return "stop"
        return None

    say(c("实时日志", C.GY))
    try:
        result = sse(eid, on_event, run_id=run_id)
    except KeyboardInterrupt:
        say("")
        hint("已断开跟随（实验仍在服务器上跑）")
        return
    say("")
    if result == "stopped":
        time.sleep(0.4)

    d = exp_or_die(eid)
    run = None
    for r in d.get("runs", []):
        if r["id"] == run_id:
            run = r
            break
    say()
    if run:
        st = run["status"]
        dur = fmt_dur((run.get("finished_at") or time.time()) - (run.get("started_at") or time.time()))
        say(f"  {status_str(st)}  exit={run.get('exit_code') or '—'}  {c(dur, C.GY)}")
    if d.get("summary"):
        say()
        print_summary(d["summary"])


def print_summary(s):
    if s.get("error"):
        err(f"总结失败：{s['error']}")
        return
    rule()
    say(c("实验结论", C.B))
    v = s.get("verdict", "")
    color = C.G if v.startswith("支持") else (C.RE if v.startswith("不支持") else C.Y)
    say(f"  {c(v, color)}  {s.get('one_liner','')}")
    say()

    for h in s.get("hypothesis_results") or []:
        tag = {"supported": c("支持", C.G), "refuted": c("不支持", C.RE)}.get(
            h.get("verdict"), c("不确定", C.Y))
        say(f"  [{tag}] {one_line(h.get('hypothesis'), 60)}")
        if h.get("evidence"):
            say(f"        {c(one_line(h['evidence'], 64), C.GY)}")

    stats = s.get("metrics_stats") or []
    if stats:
        say()
        say(c("指标", C.GY))
        for m in stats:
            arrow = "↑" if (m.get("change_pct") or 0) > 0 else "↓"
            say(f"  {m['name']:<20} {fmt_num(m['first']):>10} {arrow} {fmt_num(m['last']):>10}"
                f"   最优 {c(fmt_num(m['best']), C.B)}  {c(str(m.get('points', 0)) + ' 点', C.GY)}")

    for label, key, color in (("关键发现", "key_findings", C.CY),
                              ("异常", "anomalies", C.Y),
                              ("局限", "limitations", C.GY),
                              ("下一步", "next_steps", C.CY)):
        items = s.get(key) or []
        if not items:
            continue
        say()
        say(c(label, C.GY))
        for x in items[:6]:
            say(f"  · {one_line(x, 70)}")

    if s.get("paper_paragraph") and not s["paper_paragraph"].startswith("（"):
        say()
        say(c("可直接进论文的段落", C.GY))
        for ln in textwrap_wrap("  " + s["paper_paragraph"], 72):
            say("  " + c(ln, C.D))


def cmd_logs(args):
    ensure_server()
    d = exp_or_die(args.id)
    run = d.get("latest_run")
    if not run:
        hint("还没有运行记录")
        return

    tail = [x for x in (run.get("log_tail") or "").split("\n") if x]

    if not args.follow:
        if not tail:
            hint("没有日志")
        for line in tail[-args.n:]:
            say(f"  {c('│', C.GY)} {line}")
        return

    # 跟随模式：只打几行上下文，剩下的靠事件流补（避免整段重复）
    for line in tail[-5:]:
        say(f"  {c('│', C.GY)} {line}")
    say(c("— 继续跟随 —", C.GY))

    run_id = run["id"]

    def on_event(ev):
        rid = ev.get("run_id")
        if rid is not None and rid != run_id:
            return None
        if ev.get("type") == "log":
            line = ev.get("line", "")
            if not line.startswith("@@METRIC"):
                say(f"  {c('│', C.GY)} {line}")
        elif ev.get("type") == "note":
            say(f"  {c('▸', C.CY)} {ev.get('message', '')}")
        elif ev.get("type") == "status" and ev.get("status") in ("done", "failed"):
            return "stop"
        return None

    try:
        sse(args.id, on_event, run_id=run_id)
    except KeyboardInterrupt:
        say("")
        hint("已断开")


def cmd_watch(args):
    ensure_server()
    d = exp_or_die(args.id)
    run = d.get("latest_run")
    if not run:
        hint("还没有运行记录")
        return

    series = {}
    t0 = run.get("started_at") or time.time()

    def fetch():
        m = api("GET", f"/api/experiments/{args.id}/metrics?run_id={run['id']}")
        return m.get("series") or {}

    def render():
        cols = min(shutil.get_terminal_size((80, 20)).columns - 4, 76)
        lines = []
        el = fmt_dur((run.get("finished_at") or time.time()) - t0)
        lines.append(f"  {status_str(run['status'])}  run #{run['id']}  {c(el, C.GY)}")
        for name, pts in sorted(series.items()):
            vals = [p["v"] for p in pts]
            if not vals:
                continue
            lines.append(f"  {c(name.ljust(16), C.B)} {fmt_num(vals[-1]):>10}  "
                         f"{c(spark(vals, cols - 34), C.G)}")
        return "\n".join(lines)

    try:
        while True:
            series = fetch()
            out = render()
            if sys.stdout.isatty():
                sys.stdout.write("\033[2J\033[H")
            say(out)
            rd = exp_or_die(args.id)["latest_run"]
            if rd["status"] in ("finished", "failed", "lost", "stopped"):
                say()
                ok(f"实验结束：{rd['status']} exit={rd.get('exit_code') or '—'}")
                return
            time.sleep(2)
    except KeyboardInterrupt:
        say("")
        hint("已停止刷新")


def cmd_report(args):
    ensure_server()
    d = exp_or_die(args.id)
    s = d.get("summary")
    if not s:
        hint("还没有总结。实验跑完会自动生成；也可以手动：rekit report 前先让实验结束")
        hint("或者直接调用：POST /api/runs/<id>/summarize")
        return
    title(f"#{d['id']} {d['title']}")
    print_summary(s)

    if args.markdown:
        path = args.markdown
        with open(path, "w", encoding="utf-8") as f:
            f.write(to_markdown(d, s))
        ok(f"已导出 {path}")


def to_markdown(d, s):
    p = d.get("plan") or {}
    L = [f"# {d['title']}", "",
         f"> {s.get('verdict','')} —— {s.get('one_liner','')}", "",
         "## 核心命题", p.get("core_claim", ""), "", "## 可检验假设"]
    L += [f"- {h}" for h in p.get("hypothesis", [])] or ["- （无）"]
    L += ["", "## 假设检验结果"]
    for h in s.get("hypothesis_results") or []:
        L.append(f"- **{h.get('hypothesis','')}** → `{h.get('verdict','')}`")
        if h.get("evidence"):
            L.append(f"  - {h['evidence']}")
    L += ["", "## 关键发现"]
    L += [f"- {x}" for x in s.get("key_findings") or []]
    if s.get("comparison"):
        L += ["", "## 对比结论", s["comparison"]]
    stats = s.get("metrics_stats") or []
    if stats:
        L += ["", "## 指标汇总", "| 指标 | 点数 | 起始 | 结束 | 最优 |", "|---|---|---|---|---|"]
        for m in stats:
            L.append(f"| {m['name']} | {m['points']} | {m['first']} | {m['last']} | {m['best']} |")
    for label, key in (("异常", "anomalies"), ("局限", "limitations"), ("下一步", "next_steps")):
        items = s.get(key) or []
        if items:
            L += ["", f"## {label}"] + [f"- {x}" for x in items]
    if s.get("paper_paragraph"):
        L += ["", "## 论文段落", s["paper_paragraph"]]
    L += ["", "---", f"运行状态：{s.get('run_status','')} | 耗时：{s.get('duration','')}"]
    return "\n".join(L) + "\n"


def cmd_stop(args):
    ensure_server()
    d = exp_or_die(args.id)
    run = d.get("latest_run")
    if not run:
        hint("没有可停止的运行")
        return
    if not args.yes:
        try:
            if input(c(f"确认停止 run #{run['id']}？[y/N] ", C.B)).strip().lower() != "y":
                return
        except EOFError:
            return
    api("POST", f"/api/runs/{run['id']}/stop")
    ok("已发送停止信号")


def cmd_host_list(args):
    ensure_server()
    hosts = api("GET", "/api/hosts")
    if not hosts:
        hint("还没有服务器 → rekit host add -a 1.2.3.4 -u root")
        return
    title("服务器")
    for h in hosts:
        gpu = c(" · GPU", C.G) if h.get("gpu") else ""
        say(f"  {c('#' + str(h['id']), C.GY).ljust(6)} {h['name']:<14} "
            f"{h['username']}@{h['host']}:{h['port']}{gpu}")
        say(f"         {c(h.get('workdir', ''), C.GY)}   {c(h.get('python_bin', ''), C.GY)}")


def cmd_host_add(args):
    ensure_server()
    title("添加服务器")
    d = {
        "name": args.name or "server",
        "host": args.address,
        "port": args.port or 22,
        "username": args.user,
        "auth_type": "key" if args.key else "password",
        "key_path": args.key or "",
        "password": args.password or "",
        "workdir": args.workdir or "~/research-runs",
        "python_bin": args.python or "python3",
        "gpu": 1 if args.gpu else 0,
    }
    if not d["host"] or not d["username"]:
        err("需要 -a 地址 和 -u 用户名")
        sys.exit(1)
    if d["auth_type"] == "password" and not d["password"]:
        import getpass
        d["password"] = getpass.getpass(c("密码：", C.B))
    r = api("POST", "/api/hosts", d)
    ok(f"已添加 #{r['id']}")
    t = api("POST", f"/api/hosts/{r['id']}/test")
    if t.get("ok"):
        info = t["info"]
        ok(f"连接成功：{info.get('os', '')[:30]} | {info.get('python', '').strip()[:24]}")
        if info.get("has_gpu"):
            hint(f"GPU: {info.get('gpu', '').strip()[:60]}")
    else:
        err(f"连接失败：{one_line(t.get('error'), 90)}")


def cmd_host_rm(args):
    ensure_server()
    hosts = api("GET", "/api/hosts")
    h = next((x for x in hosts if x["id"] == args.id), None)
    if not h:
        err("主机不存在")
        sys.exit(1)
    api("DELETE", f"/api/hosts/{args.id}")
    ok(f"已删除 {h['name']}")


def cmd_host_test(args):
    ensure_server()
    hosts = api("GET", "/api/hosts")
    target = hosts if args.id is None else [h for h in hosts if h["id"] == args.id]
    if not target:
        hint("没有可测的服务器")
        return
    title("连接测试")
    for h in target:
        r = api("POST", f"/api/hosts/{h['id']}/test")
        if r.get("ok"):
            info = r["info"]
            ok(f"{h['name']}：{info.get('os', '')[:30]} | {info.get('python', '').strip()[:24]}")
            if info.get("has_gpu"):
                hint(f"GPU: {info.get('gpu', '').strip()[:70]}")
            else:
                hint("无 GPU 或未装 nvidia-smi")
        else:
            err(f"{h['name']}：{one_line(r.get('error'), 90)}")


def cmd_server(args):
    act = getattr(args, "server_cmd", None) or "status"
    prod = bool(getattr(args, "prod", False))

    if act == "start":
        ensure_server(prod=prod)
        return
    if act == "stop":
        stop_server()
        return
    if act == "restart":
        say(c("重启服务", C.B))
        stop_server()
        time.sleep(0.6)
        ensure_server(prod=prod)
        return
    if act == "logs":
        if not os.path.exists(SERVER_LOG):
            hint("还没有日志")
            return
        with open(SERVER_LOG, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        for ln in lines[-(args.n or 40):]:
            say("  " + ln.rstrip())
        if not args.follow:
            return
        pos = os.path.getsize(SERVER_LOG)
        say(c("— 继续跟随 —", C.GY))
        try:
            while True:
                time.sleep(0.6)
                size = os.path.getsize(SERVER_LOG)
                if size < pos:
                    pos = 0
                if size > pos:
                    with open(SERVER_LOG, encoding="utf-8", errors="replace") as f:
                        f.seek(pos)
                        for ln in f:
                            say("  " + ln.rstrip())
                        pos = f.tell()
        except KeyboardInterrupt:
            say("")
        return

    alive = server_alive()
    pid = _read_pid()
    title("服务状态")
    if alive:
        ok(f"运行中  {c(BASE, C.GY)}" + (f"  pid={pid}" if pid else ""))
        try:
            exps = api("GET", "/api/experiments")
            running = [e for e in exps if e["status"] == "running"]
            say(f"     实验 {len(exps)} 个" + (f"，{len(running)} 个在跑" if running else ""))
        except CliError:
            pass
    else:
        warn("未运行（任何命令都会自动拉起）")
    say(f"     {c('日志', C.GY)}  {SERVER_LOG}")
    say()
    hint("rekit server start / stop / restart / logs -f")


def cmd_relocate(args):
    """M2：把库里记录的旧数据根路径批量改到新目录。

    换机器 / 换目录后跑一次。新写入的目录本来就是「相对数据根」的形式，
    这条命令负责把历史遗留的绝对路径一次性收干净（不跑也能用，resolve_path 会兜底）。
    """
    import config
    from core.storage import db as dbm
    from core.storage import backup as backup_mod

    old_root = os.path.abspath(os.path.expanduser(args.from_root)).rstrip("/")
    new_root = os.path.abspath(os.path.expanduser(args.to_root)).rstrip("/")
    if old_root == new_root:
        err("--from 与 --to 相同，无需重定位")
        return
    title("重定位数据路径")
    say("  旧根 %s" % old_root)
    say("  新根 %s" % new_root)

    pat = old_root + "/%"
    rows = dbm.q("SELECT id, remote_dir, local_dir FROM runs "
                 "WHERE remote_dir LIKE ? OR local_dir LIKE ?", (pat, pat))
    if not rows:
        ok("没有以旧根开头的记录，无需改动")
        return

    plan = []
    for r in rows:
        new_vals = {}
        for k in ("remote_dir", "local_dir"):
            v = r[k] or ""
            if v.startswith(old_root + "/"):
                nv = config.to_storage_path(new_root + v[len(old_root):])
                if nv != v:
                    new_vals[k] = nv
        if new_vals:
            plan.append((r["id"], new_vals))
    if not plan:
        ok("记录已是相对路径形态，无需改动")
        return

    say("  将改动 %d 条 run" % len(plan))
    for rid, vals in plan[:5]:
        for k, v in vals.items():
            say("    #%s %s → %s" % (rid, k, v))
    if len(plan) > 5:
        say("    …… 其余 %d 条" % (len(plan) - 5))
    if args.dry_run:
        hint("--dry-run：未写入。去掉它才会真正改库")
        return

    # 改库前留一份文件级快照，改错可原地回滚
    if backup_mod._backend_name() == "sqlite":
        snap = "%s.pre-relocate-%s" % (config.DB_PATH, time.strftime("%Y%m%d-%H%M%S"))
        try:
            backup_mod._snapshot(config.DB_PATH, snap)
            say("  已留快照 %s" % os.path.basename(snap))
        except Exception as e:
            err("快照失败，已中止：%s" % e)
            return

    for rid, vals in plan:
        cols = ", ".join("%s=?" % k for k in vals)
        dbm.ex("UPDATE runs SET %s WHERE id=?" % cols, list(vals.values()) + [rid])
    ok("已更新 %d 条 run" % len(plan))
    hint("重启服务后生效：rekit server restart")


def _pack_passphrase(args, confirm=False):
    """口令来源：--passphrase > REKIT_PACK_PASSWORD > 交互输入。"""
    text = (getattr(args, "passphrase", None) or os.environ.get("REKIT_PACK_PASSWORD") or "").strip()
    if text:
        return text
    import getpass
    try:
        text = getpass.getpass("包口令（至少 8 位）：").strip()
        if confirm:
            again = getpass.getpass("再输一次：").strip()
            if text != again:
                err("两次输入不一致")
                return None
    except Exception:
        err("需要口令：用 --passphrase 或环境变量 REKIT_PACK_PASSWORD")
        return None
    if not text:
        err("口令不能为空")
        return None
    return text


def cmd_pack(args):
    """M3：把整个数据根打成一个可校验的搬迁包。"""
    from core.migrate import pack as pack_mod

    title("打包数据根")
    passphrase = None
    if args.encrypt:
        passphrase = _pack_passphrase(args, confirm=True)
        if not passphrase:
            return
    try:
        res = pack_mod.create_pack(
            out_dir=args.out,
            include_secret=not args.no_secret,
            include_workspace=not args.no_workspace,
            include_recordings=args.with_recordings,
            only_user=args.only_user,
            encrypt=args.encrypt,
            passphrase=passphrase,
            progress=lambda s: say("  %s…" % s),
        )
    except pack_mod.PackError as e:
        err(str(e))
        return

    m = res["manifest"]
    ok("已生成 %s" % res["path"])
    say("  体积 %.1f MB，库结构 v%s" % (res["bytes"] / 1048576.0, m.get("schema_version")))
    sec = m.get("secrets") or {}
    say("  凭据 %d 条（库 %d / 全局配置 %d / 用户配置 %d）"
        % (sec.get("total", 0), sec.get("db", 0), sec.get("global_config", 0), sec.get("user_config", 0)))
    chk = res.get("secrets_check") or pack_mod.check_secrets()
    if chk["failures"]:
        hint("注意：包里就有 %d 条凭据解不开（%s），搬过去同样不可用，建议在新机器重新填写"
             % (len(chk["failures"]), ", ".join(chk["failures"][:3])))
    for arc, st in (m.get("dirs") or {}).items():
        say("  %-12s %d 个文件，%.1f MB" % (arc, st["files"], st["bytes"] / 1048576.0))
    only = m.get("only_user")
    if only:
        say("  只含账号 %s（uid=%s），别人的实验与文件不在包里" % (only["username"], only["id"]))
        hint("单账号包不含全局 config.json：全局 LLM 配置需在新机器重填")
    if res.get("encrypted"):
        say("  已加密：传输或放网盘都安全，口令别和包放一起")
        if res.get("weak_passphrase"):
            hint("口令少于 8 位，建议换更长的")
        hint("新机器：rekit unpack %s --into <空目录>（会提示输入口令）"
             % os.path.basename(res["path"]))
    elif m["options"].get("include_secret"):
        hint("包内含 secret.key，等同于密码本：走加密通道传输，用完即删；"
             "或改用 rekit pack --encrypt")
        hint("新机器：rekit unpack %s --into <空目录>" % os.path.basename(res["path"]))
    else:
        hint("未含 secret.key：新机器上已保存的凭据都需要重新填写")
        hint("新机器：rekit unpack %s --into <空目录>" % os.path.basename(res["path"]))


def cmd_unpack(args):
    """M3：把搬迁包落地到一个数据根（默认要求目标为空）。"""
    import config
    from core.migrate import pack as pack_mod

    title("导入搬迁包")
    target = os.path.abspath(os.path.expanduser(args.into)) if args.into else config.DATA_DIR
    if os.path.abspath(target) == os.path.abspath(config.DATA_DIR) and server_alive():
        err("服务正在运行，直接覆盖当前数据根很危险：先 rekit server stop，或换 --into 到空目录")
        return
    from core.migrate import packcrypt
    passphrase = None
    if os.path.exists(args.file) and packcrypt.is_encrypted(args.file):
        passphrase = _pack_passphrase(args, confirm=False)
        if not passphrase:
            return
    try:
        res = pack_mod.unpack_pack(
            args.file, into=target, dry_run=args.dry_run,
            force=args.force, allow_no_secret=args.allow_no_secret,
            merge=args.merge, user_rename=args.user_rename,
            user_skip=args.user_skip, with_sessions=args.with_sessions,
            passphrase=passphrase, set_default=not args.no_set_default)
    except pack_mod.PackError as e:
        err(str(e))
        return

    m = res["manifest"]
    if res["dry_run"]:
        say("  包内库结构 v%s，来源 %s（%s）" % (m.get("schema_version"), m.get("hostname"), m.get("created_at")))
        if res.get("merge_plan"):
            _print_merge_plan(res["merge_plan"], dry_run=True)
        say("  凭据 %d 条，将落地到 %s" % ((m.get("secrets") or {}).get("total", 0), res["target"]))
        hint("--dry-run：未写入。去掉它才会真正解包")
        return

    if res.get("merge"):
        _print_merge_plan(res["merge"])
        if res.get("backup"):
            say("  并库前已备份原库：%s" % res["backup"])
        if res.get("report_path"):
            say("  uid 映射与跳过明细：%s" % res["report_path"])
        sec = res.get("secrets") or {}
        if sec.get("failures"):
            err("凭据校验失败 %d / %d：%s" % (len(sec["failures"]), sec["total"],
                                          ", ".join(sec["failures"][:5])))
        ok("已并入 %s" % res["target"])
        hint("重启服务后生效：rekit server restart")
        return

    ok("已落地到 %s" % res["target"])
    sec = res.get("secrets") or {}
    if sec.get("total"):
        if sec.get("failures"):
            err("凭据校验失败 %d / %d：%s" % (len(sec["failures"]), sec["total"],
                                          ", ".join(sec["failures"][:5])))
            hint("检查 secret.key 是否随包；或在新机器上重新填写 API Key")
        else:
            ok("凭据校验通过 %d / %d" % (sec["ok"], sec["total"]))
    elif not m["options"].get("include_secret"):
        hint("包内不带密钥，凭据未校验；启动后需要重新填写 API Key")
    if res.get("boot_pointer"):
        say("  默认数据根已指向新目录（写 %s）" % res["boot_pointer"])
    else:
        hint("启动时请显式指定：REKIT_DATA_DIR=%s ./rekit server start" % res["target"])
    hint("启动：./rekit server start")


def _print_merge_plan(plan, dry_run=False):
    """并库预览：每个源账号的去向 + 会写入多少行 + 跳过了什么。"""
    users = plan.get("plan") or []
    totals = plan.get("totals") or {}
    label = {"merge": "并入已有账号", "new": "新建账号", "skip": "跳过"}
    say("  账号处理（共 %d 个）：" % len(users))
    for u in users:
        line = "    %-16s %s" % (u["username"], label.get(u["action"], u["action"]))
        if u["action"] == "new" and u.get("target_name") != u["username"]:
            line += " → %s" % u["target_name"]
        if u.get("reason"):
            line += "（%s）" % u["reason"]
        say(line)
    skipped = [u for u in users if u["action"] == "skip"]
    if skipped:
        hint("同名不同密码的账号已跳过：确认是同一人就用 --user-rename 旧名:新名 再来一次")
    if dry_run:
        say("  预计写入 %d 行数据" % totals.get("rows", 0))
        return
    rows = totals.get("rows", 0)
    say("  已写入 %d 行数据" % rows)
    for t, n in sorted((plan.get("tables") or {}).items()):
        if n:
            say("    %-24s %d 行" % (t, n))
    conflicts = plan.get("conflicts") or []
    if conflicts:
        err("  %d 行因唯一约束冲突被跳过（例：%s）" % (
            len(conflicts), conflicts[0].get("reason")))
        hint("冲突行多半是两实例本就重复的数据（同一 IP 会话、同一成员）；不影响其余数据")


def cmd_key(args):
    """M4 延伸：轮换主密钥，并把库内 / 配置文件里的凭据重加密。"""
    import config
    from core.migrate import keyrot

    title("轮换主密钥")
    data_dir = os.path.abspath(os.path.expanduser(args.data_dir)) if args.data_dir else config.DATA_DIR
    if (not args.dry_run and os.path.abspath(data_dir) == os.path.abspath(config.DATA_DIR)
            and server_alive()):
        err("服务正在运行，轮换会改库和 secret.key：先 rekit server stop")
        return
    try:
        res = keyrot.rotate(new_password=args.to, data_dir=data_dir,
                            dry_run=args.dry_run, force=args.force)
    except keyrot.RotateError as e:
        err(str(e))
        return

    say("  旧密钥来源：%s" % res["old_source"])
    say("  待重加密：库内 %d 条；配置文件 %d 个（%d 条）"
        % (res["db_rows"], res["config_files"], res["config_values"]))
    if res["failures"]:
        err("  %d 条解不开（例：%s）" % (len(res["failures"]), ", ".join(res["failures"][:3])))
    if res["dry_run"]:
        hint("--dry-run：未写入。去掉它才会真正换密钥")
        return

    ok("密钥已轮换")
    if res["backup"]:
        say("  旧 secret.key 备份：%s" % res["backup"])
    say("  新密钥已写入 %s（权限 600）" % os.path.join(data_dir, "secret.key"))
    if not args.to:
        say("  本次生成的新主密钥：%s" % res["new_secret"])
        hint("只显示这一次：抄到密码管理器，或直接保管 secret.key 文件")
    v = res.get("verified") or {}
    if v.get("ok"):
        say("  复检：库内凭据全部可用新密钥解密")
    else:
        err("  复检：仍有 %d 条解不开（例：%s）" % (v.get("failed"), ", ".join(v.get("sample") or [])))
        hint("先别删备份 secret.key，确认这些凭据是什么再处理")
    hint("重启服务后生效；若设了 REKIT_MASTER_PASSWORD，请同步改成新值")


def cmd_secrets(args):
    """M4：校验凭据能否解密（不启动服务）。"""
    import config
    from core.migrate import pack as pack_mod

    title("凭据校验")
    data_dir = os.path.abspath(os.path.expanduser(args.data_dir)) if args.data_dir else config.DATA_DIR
    res = pack_mod.check_secrets(data_dir)
    if res["total"] == 0:
        ok("没有加密凭据，无需校验")
        return
    if res["failures"]:
        err("可解密 %d / %d" % (res["ok"], res["total"]))
        for where in res["failures"][:10]:
            say("    无法解密：%s" % where)
        if len(res["failures"]) > 10:
            say("    …… 其余 %d 条" % (len(res["failures"]) - 10))
        hint("密钥不匹配：确认 secret.key 与库一起搬迁，或用 REKIT_MASTER_PASSWORD 指定原口令")
        return
    ok("全部可解密 %d / %d" % (res["ok"], res["total"]))


def cmd_snapshot(args):
    """M6：迁移快照与备份包的列举、恢复。

    「升级后想退回」是真实需求，但让用户手工 mv 文件太容易出事：
    这里固定先给当前库留一份 before-restore，再覆盖。
    """
    import config
    from core.storage import db, maintenance

    if args.action == "list":
        title("快照与备份")
        info = config.data_root_info()
        say("  数据根 %s（%s）" % (info["data_dir"], info["source"]))
        snaps = maintenance.list_snapshots()
        if snaps:
            say("  迁移前快照（保留最近 %d 份）" % maintenance.KEEP_SNAPSHOTS)
            for s in snaps:
                say("    %-26s v%-3s %8.1f MB  %s"
                    % (s["name"], s["version"], s["bytes"] / 1048576.0,
                       time.strftime("%m-%d %H:%M", time.localtime(s["mtime"]))))
        else:
            say("  迁移前快照：无（还没经历过结构升级）")
        backups = maintenance.list_backups()
        if backups:
            say("  备份包")
            for b in backups[:7]:
                say("    %-26s %s %8.1f MB  %s"
                    % (b["name"], "自动" if b["auto"] else "手工", b["bytes"] / 1048576.0,
                       time.strftime("%m-%d %H:%M", time.localtime(b["mtime"]))))
        else:
            say("  备份包：无（rekit backup 可生成）")
        hint("恢复：rekit snapshot restore <文件名>（服务需先停）")
        return

    target = args.file or ""
    if target in ("latest", ""):
        snaps = maintenance.list_snapshots()
        if not snaps:
            err("没有可恢复的迁移前快照；用 rekit backup 的包走 unpack 恢复")
            return
        target = snaps[0]["path"]
    elif not os.path.isabs(target):
        cand = os.path.join(config.DATA_DIR, target)
        target = cand if os.path.exists(cand) else target
    if not os.path.exists(target):
        err("找不到快照文件：%s" % target)
        return
    if server_alive():
        err("服务正在运行：先 rekit server stop，恢复完再启动（运行中换库会写坏数据）")
        return

    title("恢复快照")
    try:
        res = db.restore_snapshot_file(target)
    except Exception as e:
        err(str(e))
        return
    ok("已恢复到 %s（库结构 v%s）" % (res["db_path"], res["version"]))
    if res.get("before"):
        say("  恢复前的库已留档：%s" % res["before"])
    hint("启动服务确认数据：./rekit server start")


def _data_checks(args):
    """M5：数据与迁移体检（九项）。本地直读，不需要服务在跑。"""
    import json
    from core.migrate import doctor as doctor_mod

    report = doctor_mod.run()
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return report["exit_code"]

    title("数据体检")
    info = report["data_root"]
    say("  数据根 %s（%s）" % (info["data_dir"], info["source"]))
    say()
    for c in report["checks"]:
        if c["status"] == "ok":
            ok("%s：%s" % (c["title"], c["detail"]))
        elif c["status"] == "warn":
            warn("%s：%s" % (c["title"], c["detail"]))
        else:
            err("%s：%s" % (c["title"], c["detail"]))
        for item in c["items"][:5]:
            say("      %s" % item)
        if len(c["items"]) > 5:
            say("      …… 其余 %d 项" % (len(c["items"]) - 5))
    say()
    say("  通过 %d / 警告 %d / 失败 %d" % (report["ok"], report["warn"], report["fail"]))
    if report["fail"]:
        hint("先处理失败项再搬；程序读格式：rekit doctor --json")
    elif report["warn"]:
        hint("警告项多半是搬迁漏文件或旧路径，可先 rekit relocate / assets prune")
    else:
        hint("一切正常：rekit pack 打包带走，rekit unpack 落地")
    return report["exit_code"]


def cmd_reindex(args):
    """M9：重建文档索引、GPU 日聚合与头像标记。"""
    from core.migrate import reindex as reindex_mod

    title("重建派生数据")
    try:
        res = reindex_mod.run(fix_avatars=args.fix_avatars)
    except Exception as e:
        err(str(e))
        return 1
    for step in res["steps"]:
        line = "%s：%s" % (step["title"], step["detail"])
        if step["status"] == "ok":
            ok(line)
        elif step["status"] == "skip":
            say("  - " + line)
        elif step["status"] == "warn":
            warn(line)
        else:
            err(line)
    if res["failed"]:
        hint("失败项多为 FTS5 不可用或表缺失；搜索会自动回退 LIKE，不影响使用")
        return 1
    hint("索引已是最新，无需重启服务")
    return 0


def cmd_assets(args):
    """M8：产物清单核对与孤儿清理。"""
    from core.migrate import assets as assets_mod

    title("文件资产核对")
    res = assets_mod.verify()
    say("  本机 run %d 个，库内产物 %d 条（远端 %d 条不参与核对）"
        % (res["local_runs"], res["artifacts"], res["remote_artifacts"]))

    missing, orphans = res["missing"], res["orphans"]
    if missing:
        err("库有文件无：%d 项" % len(missing))
        for m in missing[:10]:
            say("    run #%-4s %s" % (m["run_id"], m["expected"]))
        if len(missing) > 10:
            say("    …… 其余 %d 项" % (len(missing) - 10))
    else:
        ok("库有文件无：0")

    if orphans:
        total = sum(o["bytes"] for o in orphans)
        say("  文件有库无：%d 项，共 %.1f MB" % (len(orphans), total / 1048576.0))
        for o in orphans[:5]:
            say("    %s（%.1f KB）" % (o["path"], o["bytes"] / 1024.0))
        if len(orphans) > 5:
            say("    …… 其余 %d 项" % (len(orphans) - 5))
    else:
        ok("文件有库无：0")

    if args.action == "prune":
        if not args.orphans:
            hint("prune 只清理「文件有库无」，需显式加 --orphans 确认")
            return
        if not orphans:
            hint("没有可清理的孤儿文件")
            return
        r = assets_mod.prune_orphans(orphans, dry_run=args.dry_run)
        if args.dry_run:
            hint("--dry-run：将删除 %d 项、释放 %.1f MB；去掉 --dry-run 才真删"
                 % (len(r["removed"]), r["bytes"] / 1048576.0))
        else:
            ok("已删除 %d 项，释放 %.1f MB" % (len(r["removed"]), r["bytes"] / 1048576.0))
        return
    if missing:
        hint("搬迁漏文件可用 rekit pack 重打一份，别手工补")
    if orphans:
        hint("预览清理：rekit assets prune --orphans --dry-run")


def cmd_backup(args):
    """E1：把 data/app.db + secret.key 打成一个可校验的 zip。"""
    from core.storage import backup as backup_mod
    title("数据备份")
    try:
        path = backup_mod.create_backup(args.out, include_secret=not args.no_secret)
    except backup_mod.BackupError as e:
        err(str(e))
        return
    size_mb = os.path.getsize(path) / 1048576.0
    ok("已生成 %s（%.1f MB）" % (path, size_mb))
    if args.no_secret:
        warn("未包含 secret.key：恢复后主机密码 / API Key 将无法解密")
    else:
        hint("包里含 secret.key，等同于全部凭据，请按密码本保管")
    hint("恢复：rekit restore %s" % os.path.basename(path))


def cmd_restore(args):
    """E1：停服后从备份包恢复，现有库先改名留档。"""
    from core.storage import backup as backup_mod
    path = os.path.abspath(args.file)
    if not os.path.exists(path):
        err("备份包不存在：%s" % path)
        return
    title("从备份恢复")
    if server_alive():
        err("服务正在运行，恢复会覆盖数据库文件")
        hint("请先停止服务：rekit server stop")
        return
    try:
        manifest = backup_mod.verify_backup(path)
    except backup_mod.BackupError as e:
        err(str(e))
        return
    tables = manifest.get("tables") or {}
    say("  备份时间   %s" % (manifest.get("created_local") or "未知"))
    say("  结构版本   v%s" % manifest.get("schema_version", "?"))
    say("  实验 / 运行 %s / %s" % (tables.get("experiments", "?"),
                                 tables.get("runs", "?")))
    say("  是否含密钥 %s" % ("是" if manifest.get("include_secret") else "否"))
    say()
    if not manifest.get("include_secret"):
        warn("该包没有 secret.key，恢复后加密字段（主机密码 / API Key）将无法解密")
    if not args.yes:
        ans = input("确认覆盖当前数据库？输入 yes 继续：").strip().lower()
        if ans != "yes":
            hint("已取消，未做任何改动")
            return
    try:
        res = backup_mod.restore_backup(path, with_config=args.with_config)
    except backup_mod.BackupError as e:
        err(str(e))
        return
    ok("数据库已恢复：%s" % res["db_path"])
    if res.get("kept_current"):
        say("  原库留档   %s" % res["kept_current"])
    if res.get("secret_restored"):
        say("  密钥已恢复 %s" % res["secret_path"])
    if res.get("config_restored"):
        say("  配置已恢复（--with-config）")
    hint("启动服务：rekit server start（首次启动会自动迁移到最新结构）")


def cmd_login(args):
    """登录并保存令牌到本地 data/cli_token。"""
    import getpass
    ensure_server()
    username = args.username or input("用户名：").strip()
    password = args.password or getpass.getpass("密码：")
    try:
        r = api("POST", "/api/auth/login", body={"username": username, "password": password})
    except CliError as e:
        err(str(e))
        hint("首次使用请先在网页 /login 创建管理员账号")
        return
    _save_token(r["token"])
    ok(f"已登录：{r['user']['username']}（{r['user']['role']}）")
    hint("令牌已保存到 data/cli_token，后续命令无需重复登录")


def cmd_logout(args):
    _clear_token()
    ok("已退出（本地令牌已删除）")


def cmd_whoami(args):
    ensure_server()
    try:
        u = api("GET", "/api/auth/me")
        ok(f"{u['username']}（{u['role']}）· id={u['id']}")
    except CliError as e:
        err(str(e))
        hint("先执行 rekit login")


def cmd_admin_password(args):
    pw = auth.get_initial_admin_password()
    if not pw:
        hint("没有可用的初始密码（可能未生成或已设置 REKIT_ADMIN_PASSWORD）")
        return
    say(pw)
    hint("这是 admin 的初始密码；若已改密则以新密码为准")


def cmd_totp_reset(args):
    """本地重置某账号的两步验证：手机丢失时唯一的恢复路径。

    直接改库、不经过服务，保证账号被 2FA 锁在门外时也能救回来；
    同时踢下该账号的全部登录会话，避免旧 session 继续可用。
    """
    from core.storage import db
    db.init_db()
    row = db.q1("SELECT id, username FROM users WHERE username=?", (args.username,))
    if not row:
        err(f"找不到账号：{args.username}")
        return
    db.save_totp_secret(uid=row["id"], secret="", enabled=False)
    n = db.revoke_other_sessions(uid=row["id"], keep_sid="")
    ok(f"已关闭 {row['username']} 的两步验证，并踢下 {n} 个登录会话")
    hint("请用密码重新登录，再到 /security 重新绑定认证器")


def cmd_token(args):
    """登录状态下生成新令牌，打印出来供环境变量/CI 使用。"""
    ensure_server()
    try:
        r = api("POST", "/api/users/me/token", body={})
        say(r["token"])
        hint("令牌仅显示一次，请妥善保存；生成后旧令牌立即失效")
    except CliError as e:
        err(str(e))


def cmd_config(args):
    ensure_server()
    cfg_path = os.path.join(ROOT, "data", "config.json")

    if args.set_key:
        api("POST", "/api/settings", {"llm": {"api_key": args.set_key}})
        ok("API Key 已写入")
        r = api("POST", "/api/llm/test")
        if r.get("ok"):
            ok(f"连通性验证通过：{r.get('reply', '')[:20]}")
        else:
            warn(f"保存了，但测试失败：{one_line(r.get('error'), 90)}")
        return

    if args.edit:
        # 文件不存在就先落一份完整默认配置，避免编辑器打开空文件
        if not os.path.exists(cfg_path):
            cfg = api("GET", "/api/settings")
            cfg.setdefault("llm", {})["api_key"] = ""
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        editor = os.environ.get("EDITOR") or "vi"
        subprocess.call([editor, cfg_path])
        ok("已保存，重启服务后生效（或直接在网页「设置」页改）")
        return

    cfg = api("GET", "/api/settings")
    llm = cfg.get("llm", {})
    key = llm.get("api_key") or ""
    if not key:
        masked = c("未配置", C.Y)
    elif "*" in key:
        masked = c(key, C.GY) + c("（已配置）", C.G)
    else:
        masked = c("已配置", C.G)

    title("配置")
    say(f"  {c('接口', C.GY)}      {llm.get('base_url', '')}")
    say(f"  {c('模型', C.GY)}      {llm.get('model', '')}")
    say(f"  {c('API Key', C.GY)}   {masked}")
    say(f"  {c('轮询间隔', C.GY)}  {cfg.get('monitor', {}).get('interval_sec')} 秒")
    say(f"  {c('配置文件', C.GY)}  {cfg_path}")
    say()
    hint("完整编辑：rekit config --edit")
    hint("只换 Key：rekit config --set-key sk-xxx")


def cmd_open(args):
    ensure_server()
    url = f"{BASE}/exp/{args.id}" if args.id else BASE
    opener = "open" if sys.platform == "darwin" else ("start" if os.name == "nt" else "xdg-open")
    try:
        subprocess.Popen([opener, url])
        ok(f"已在浏览器打开 {url}")
    except Exception:
        hint(url)


def cmd_auto(args):
    """一条命令：创新点 → 方案 → 代码 → 部署 → 跟随 → 报告。"""
    ensure_server()
    innovation = args.innovation
    if innovation and innovation.startswith("@"):
        innovation = read_idea(innovation)
    if not innovation:
        err("需要创新点：rekit auto -i \"你的想法\" 或 -i @想法.md")
        sys.exit(1)
    if len(innovation) < 10:
        err("创新点太短")
        sys.exit(1)

    t_start = time.time()
    title("① 创建实验")
    r = api("POST", "/api/experiments", {"title": args.title or "自动实验", "innovation": innovation})
    eid = r["id"]
    ok(f"实验 #{eid}")

    title("② 生成方案")
    api("POST", f"/api/experiments/{eid}/plan", {"feedback": ""})
    p = _wait_job(eid, "plan", "生成方案")
    say(f"  {c(p['title'], C.B)}")
    say(f"  {one_line(p.get('core_claim'), 70)}")

    title("③ 编写代码")
    api("POST", f"/api/experiments/{eid}/code", {"feedback": ""})
    code = _wait_job(eid, "code", "编写代码")
    for f in code.get("files", []):
        say(f"  {c('▸', C.CY)} {f['path']}  {c(str(len(f.get('content','').split(chr(10)))) + ' 行', C.GY)}")

    title("④ 部署运行")
    hosts = api("GET", "/api/hosts")
    if not hosts:
        err("没有服务器 → rekit host add")
        sys.exit(1)
    host_id = args.host or hosts[0]["id"]
    host = next((h for h in hosts if h["id"] == host_id), hosts[0])
    say(f"  {c('▸', C.CY)} {host['name']} ({host['username']}@{host['host']})")
    rr = api("POST", f"/api/experiments/{eid}/run", {"host_id": host["id"]})
    run_id = rr["run_id"]
    say(f"  {c('▸', C.CY)} run #{run_id}")
    say()

    title("⑤ 实时监控")
    follow(eid, run_id)

    say()
    rule()
    ok(f"全流程耗时 {fmt_dur(time.time() - t_start)}   实验 #{eid}")
    hint(f"网页查看：{BASE}/exp/{eid}")
    hint(f"导出报告：rekit report {eid} --markdown 报告.md")


# ---------------- 入口 ----------------


def build_parser():
    p = argparse.ArgumentParser(
        prog="rekit",
        description="科研实验助手 —— 从创新点到实验报告",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""常用：
  rekit auto -i 想法.md              一条命令跑完整个实验
  rekit new -t 标题 -i 想法          手动建实验
  rekit run 3 -H 2                   部署并实时跟随日志
  rekit report 3 --markdown 报.md    导出报告
  rekit doctor                       体检服务/大模型/服务器""",
    )
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("login", help="登录并保存令牌（鉴权模式下必做）")
    sp.add_argument("-u", "--username")
    sp.add_argument("-p", "--password")
    sp.set_defaults(fn=cmd_login)

    sub.add_parser("logout", help="退出（删除本地令牌）").set_defaults(fn=cmd_logout)
    sub.add_parser("whoami", help="查看当前登录账号").set_defaults(fn=cmd_whoami)
    sub.add_parser("admin-password", help="查看解密后的 admin 初始密码").set_defaults(fn=cmd_admin_password)
    sub.add_parser("token", help="生成新的命令行令牌").set_defaults(fn=cmd_token)

    sp = sub.add_parser("totp-reset", help="重置某账号的两步验证（手机丢失时用）")
    sp.add_argument("username", help="账号名")
    sp.set_defaults(fn=cmd_totp_reset)

    sp = sub.add_parser("doctor", help="体检：数据与迁移 / 依赖 / 服务 / 大模型 / 服务器")
    sp.add_argument("--fix", action="store_true", help="自动安装缺失的 Python 依赖")
    sp.add_argument("--data", action="store_true", help="只做数据与迁移体检（不需要服务在跑）")
    sp.add_argument("--json", action="store_true", help="数据体检结果输出 JSON")
    sp.set_defaults(fn=cmd_doctor)

    sp = sub.add_parser("envcheck", help="开跑前环境体检：依赖 / 磁盘 / 显存 / 数据路径")
    sp.add_argument("id", type=int, help="实验 id")
    sp.add_argument("--host", type=int, default=None, help="指定主机 id（默认按实验设置）")
    sp.add_argument("--refresh", action="store_true", help="忽略 10 分钟缓存重新体检")
    sp.add_argument("--json", action="store_true", help="输出 JSON")
    sp.set_defaults(fn=cmd_envcheck)

    sp = sub.add_parser("worker", help="独立执行器：只跑 pending 队列（REKIT_ROLE=worker）")
    sp.add_argument("--poll", type=float, default=5.0, help="轮询间隔秒（默认 5）")
    sp.set_defaults(fn=cmd_worker)
    sub.add_parser("list", help="实验列表").set_defaults(fn=cmd_list)

    sp = sub.add_parser("show", help="查看实验详情")
    sp.add_argument("id", type=int)
    sp.set_defaults(fn=cmd_show)

    sp = sub.add_parser("new", help="新建实验")
    sp.add_argument("-t", "--title")
    sp.add_argument("-i", "--innovation", help="创新点，或 @文件路径")
    sp.set_defaults(fn=cmd_new)

    sp = sub.add_parser("plan", aliases=["p"], help="生成实验方案")
    sp.add_argument("id", type=int)
    sp.add_argument("-f", "--feedback", help="修改意见")
    sp.set_defaults(fn=cmd_plan)

    sp = sub.add_parser("code", aliases=["c"], help="生成实验代码")
    sp.add_argument("id", type=int)
    sp.add_argument("-f", "--feedback", help="修改意见")
    sp.set_defaults(fn=cmd_code)

    sp = sub.add_parser("run", aliases=["r"], help="部署并运行实验")
    sp.add_argument("id", type=int)
    sp.add_argument("-H", "--host", type=int, help="主机 id")
    sp.add_argument("--detach", action="store_true", help="提交后立即返回")
    sp.add_argument("--no-metrics", action="store_true", help="不显示指标曲线行")
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("logs", aliases=["l"], help="查看/跟随日志")
    sp.add_argument("id", type=int)
    sp.add_argument("-f", "--follow", action="store_true")
    sp.add_argument("-n", type=int, default=30)
    sp.set_defaults(fn=cmd_logs)

    sp = sub.add_parser("watch", aliases=["w"], help="实时刷新指标曲线")
    sp.add_argument("id", type=int)
    sp.set_defaults(fn=cmd_watch)

    sp = sub.add_parser("report", help="打印/导出实验报告")
    sp.add_argument("id", type=int)
    sp.add_argument("--markdown", metavar="文件")
    sp.set_defaults(fn=cmd_report)

    sp = sub.add_parser("stop", help="停止正在跑的实验")
    sp.add_argument("id", type=int)
    sp.add_argument("-y", "--yes", action="store_true")
    sp.set_defaults(fn=cmd_stop)

    sp = sub.add_parser("auto", help="一条命令：想法 → 报告")
    sp.add_argument("-i", "--innovation", help="创新点，或 @文件路径")
    sp.add_argument("-t", "--title")
    sp.add_argument("-H", "--host", type=int)
    sp.set_defaults(fn=cmd_auto)

    sp = sub.add_parser("host", help="服务器管理")
    hsub = sp.add_subparsers(dest="host_cmd")
    sp.set_defaults(fn=cmd_host_list)

    h = hsub.add_parser("list", help="列出服务器")
    h.set_defaults(fn=cmd_host_list)

    h = hsub.add_parser("add", help="添加服务器")
    h.add_argument("-a", "--address", required=True, help="地址")
    h.add_argument("-u", "--user", required=True, help="用户名")
    h.add_argument("-p", "--port", type=int, default=22)
    h.add_argument("-n", "--name", help="显示名")
    h.add_argument("--password", help="密码（不填会交互输入）")
    h.add_argument("--key", help="私钥路径，用密钥登录")
    h.add_argument("--workdir", help="远程工作目录，默认 ~/research-runs")
    h.add_argument("--python", help="远程 python，如 python3.11")
    h.add_argument("--gpu", action="store_true", help="采集 GPU 状态")
    h.set_defaults(fn=cmd_host_add)

    h = hsub.add_parser("rm", help="删除服务器")
    h.add_argument("id", type=int)
    h.set_defaults(fn=cmd_host_rm)

    h = hsub.add_parser("test", help="测试连接")
    h.add_argument("id", type=int, nargs="?")
    h.set_defaults(fn=cmd_host_test)

    sp = sub.add_parser("server", help="服务管理（start/stop/restart/logs）")
    ssub = sp.add_subparsers(dest="server_cmd")
    sp.set_defaults(fn=cmd_server)
    ssub.add_parser("status", help="查看状态").set_defaults(fn=cmd_server)
    sp_start = ssub.add_parser("start", help="启动")
    sp_start.add_argument("--prod", action="store_true",
                          help="用 gunicorn 多进程启动（需 pip install gunicorn）")
    sp_start.set_defaults(fn=cmd_server)
    ssub.add_parser("stop", help="停止").set_defaults(fn=cmd_server)
    ssub.add_parser("restart", help="重启").set_defaults(fn=cmd_server)
    sl = ssub.add_parser("logs", help="看服务日志")
    sl.add_argument("-n", type=int, default=40)
    sl.add_argument("-f", "--follow", action="store_true")
    sl.set_defaults(fn=cmd_server)

    sp = sub.add_parser("relocate", help="把库里的旧数据根路径改到新目录")
    sp.add_argument("--from", dest="from_root", required=True,
                    help="旧数据根，如 /Users/x/项目/data")
    sp.add_argument("--to", dest="to_root", required=True,
                    help="新数据根，如 /Volumes/SSD/rekit-data")
    sp.add_argument("--dry-run", action="store_true", help="只列将改动的记录，不写库")
    sp.set_defaults(fn=cmd_relocate)

    sp = sub.add_parser("pack", help="把整个数据根打成搬迁包（库 + 密钥 + 文件）")
    sp.add_argument("--out", help="输出目录（默认 <数据根>/backups）")
    sp.add_argument("--no-secret", action="store_true", help="不打包 secret.key（恢复后凭据不可用）")
    sp.add_argument("--no-workspace", action="store_true", help="不含 workspace/ 与 local-runs/（轻量包）")
    sp.add_argument("--with-recordings", action="store_true", help="包含终端录像（默认排除）")
    sp.add_argument("--only-user", dest="only_user", metavar="用户名|uid",
                    help="只导出某个账号的数据（别人的实验/文件不进包）")
    sp.add_argument("--encrypt", action="store_true", help="用口令加密成 .rekitpack.enc")
    sp.add_argument("--passphrase", help="加密口令（默认读 REKIT_PACK_PASSWORD 或交互输入）")
    sp.set_defaults(fn=cmd_pack)

    sp = sub.add_parser("unpack", help="导入搬迁包")
    sp.add_argument("file", help=".rekitpack 文件")
    sp.add_argument("--into", help="落地目录（默认当前数据根；推荐先落地到空目录再切换）")
    sp.add_argument("--force", action="store_true", help="目标非空时覆盖（会先备份现有库）")
    sp.add_argument("--dry-run", action="store_true", help="只校验并列出内容，不写入")
    sp.add_argument("--allow-no-secret", dest="allow_no_secret", action="store_true",
                    help="包内无密钥也硬落地（凭据将全部不可用）")
    sp.add_argument("--merge", action="store_true",
                    help="并库到已有实例（按用户名归并，数据 id 重新分配）")
    sp.add_argument("--user-rename", dest="user_rename", action="append", metavar="旧名:新名",
                    help="同名不同密码时给源账号改名，可重复")
    sp.add_argument("--user-skip", dest="user_skip", action="append", metavar="用户名",
                    help="不导入某个账号，可重复")
    sp.add_argument("--with-sessions", dest="with_sessions", action="store_true",
                    help="同时迁移登录设备（默认不迁，换机后重新登录更安全）")
    sp.add_argument("--passphrase", help="加密包口令（默认读 REKIT_PACK_PASSWORD 或交互输入）")
    sp.add_argument("--no-set-default", dest="no_set_default", action="store_true",
                    help="不把默认数据根切到新目录（临时试跑时用）")
    sp.set_defaults(fn=cmd_unpack)

    sp = sub.add_parser("key", help="主密钥轮换：rekit key rotate")
    sp.add_argument("action", choices=["rotate"], help="rotate：换密钥并重加密")
    sp.add_argument("--to", help="新主密钥（默认随机生成并打印一次）")
    sp.add_argument("--data-dir", dest="data_dir", help="目标数据根（默认当前数据根）")
    sp.add_argument("--dry-run", action="store_true", help="只统计，不改库、不改密钥")
    sp.add_argument("--force", action="store_true", help="有解不开的凭据也继续（不推荐）")
    sp.set_defaults(fn=cmd_key)

    sp = sub.add_parser("secrets", help="校验凭据能否解密（M4）")
    sp.add_argument("--data-dir", dest="data_dir", help="要校验的数据根（默认当前数据根）")
    sp.set_defaults(fn=cmd_secrets)

    sp = sub.add_parser("snapshot", help="迁移快照与备份：list / restore")
    sp.add_argument("action", choices=["list", "restore"], help="list 列表，restore 恢复")
    sp.add_argument("file", nargs="?", help="快照文件名或绝对路径；restore 省略则用最近一份")
    sp.set_defaults(fn=cmd_snapshot)

    sp = sub.add_parser("reindex", help="重建派生数据：搜索索引 / GPU 日聚合 / 头像（M9）")
    sp.add_argument("--fix-avatars", dest="fix_avatars", action="store_true",
                    help="头像文件丢失时清掉库里的标记，回落到默认头像")
    sp.set_defaults(fn=cmd_reindex)

    sp = sub.add_parser("assets", help="产物清单核对与孤儿清理（M8）")
    sp.add_argument("action", choices=["verify", "prune"], help="verify 核对，prune 清理孤儿")
    sp.add_argument("--orphans", action="store_true", help="prune 时确认只删「文件有库无」")
    sp.add_argument("--dry-run", action="store_true", help="只统计不删除")
    sp.set_defaults(fn=cmd_assets)

    sp = sub.add_parser("backup", help="备份数据库与密钥")
    sp.add_argument("--out", help="输出目录，默认 data/backups")
    sp.add_argument("--no-secret", action="store_true",
                    help="不打包 secret.key（恢复后加密字段无法解密）")
    sp.set_defaults(fn=cmd_backup)

    sp = sub.add_parser("restore", help="从备份包恢复（需先停服）")
    sp.add_argument("file", help="备份包路径（rekit-backup-*.zip）")
    sp.add_argument("-y", "--yes", action="store_true", help="跳过确认")
    sp.add_argument("--with-config", action="store_true", help="同时恢复 config.json")
    sp.set_defaults(fn=cmd_restore)

    sp = sub.add_parser("config", help="查看/修改配置")
    sp.add_argument("--edit", action="store_true")
    sp.add_argument("--set-key", metavar="KEY")
    sp.set_defaults(fn=cmd_config)

    sp = sub.add_parser("open", help="在浏览器打开")
    sp.add_argument("id", type=int, nargs="?")
    sp.set_defaults(fn=cmd_open)

    return p


def main(argv=None):
    p = build_parser()
    args = p.parse_args(argv)
    if not getattr(args, "fn", None):
        # 无参数：概览
        ensure_server()
        title("科研实验助手")
        exps = api("GET", "/api/experiments")
        hosts = api("GET", "/api/hosts")
        s = api("GET", "/api/settings")
        configured = bool(s.get("llm", {}).get("api_key")) and "*" not in s["llm"]["api_key"]
        say(f"  服务     {c(BASE, C.GY)}")
        say(f"  大模型   {c('已配置', C.G) if configured else c('未配置', C.Y)}")
        say(f"  服务器   {len(hosts)} 台")
        say(f"  实验     {len(exps)} 个")
        if exps:
            say()
            for e in exps[:5]:
                say(f"  {c('#' + str(e['id']), C.GY).ljust(6)} {status_str(e['status'])}  "
                    f"{one_line(e['title'], 46)}")
        say()
        hint("rekit doctor            体检")
        hint("rekit auto -i 想法.md   一条命令跑完")
        hint("rekit --help            全部命令")
        return 0

    try:
        code = args.fn(args)
        return int(code or 0)
    except CliError as e:
        say()
        err(str(e))
        return 1
    except KeyboardInterrupt:
        say("")
        hint("已中断")
        return 130
    except Exception as e:
        # M6：库比程序新时，任何触碰库的命令都要给出「换程序或恢复快照」，
        # 而不是一句 sqlite3.OperationalError: no such column。
        from core.storage import migrations as _migrations
        if isinstance(e, _migrations.SchemaTooNew):
            say()
            err(str(e))
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main())
