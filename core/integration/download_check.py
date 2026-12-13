"""检测执行机器能否下载 HuggingFace 数据集 / 模型，并给出镜像或魔搭建议。

背景
----
生成实验代码时默认会写 ``datasets.load_dataset`` / ``huggingface_hub``，但很多
国内 GPU 机器访问不了 huggingface.co，运行到一半才失败。创建实验时先在目标
机器上探一次网络，用户就能提前选 HF 镜像（hf-mirror.com）或魔搭 ModelScope。

探测方式
--------
在目标机器上用它的 Python 发一个带超时的 HTTPS 请求，分别探三个站点。
不依赖 curl / wget，也不需要目标机器预装第三方库：

    python3 - <<'PY' ... PY

任一站点返回 <500 即认为「可下载」；超时 / DNS / TLS 失败都记为不可用。
"""
import json
import shlex

from core.execution import backend, ssh_runner

# 来源标识与展示文案：接口、run.sh 环境变量、生成代码提示共用同一套。
SOURCES = ("", "hf", "hf-mirror", "modelscope")
SOURCE_LABELS = {
    "": "自动（按代码默认）",
    "hf": "HuggingFace",
    "hf-mirror": "HF 镜像（hf-mirror.com）",
    "modelscope": "魔搭 ModelScope",
}
ENDPOINTS = (
    ("hf", "https://huggingface.co"),
    ("hf_mirror", "https://hf-mirror.com"),
    ("modelscope", "https://modelscope.cn"),
)

PROBE = r'''
import json, ssl, time, urllib.request
out = {}
for name, url in __ENDPOINTS__:
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "rekit-download-check"})
        with urllib.request.urlopen(req, timeout=__TIMEOUT__,
                                    context=ssl._create_unverified_context()) as r:
            out[name] = {"ok": int(r.status) < 500, "status": int(r.status),
                         "ms": int((time.time() - t0) * 1000)}
    except Exception as e:
        out[name] = {"ok": False, "status": 0,
                     "ms": int((time.time() - t0) * 1000),
                     "error": str(e)[:160]}
print("__REKIT_JSON__" + json.dumps(out, ensure_ascii=False))
'''


def normalize_source(v):
    """把前端/旧数据里的各种写法收敛成 SOURCES 里的值。"""
    s = str(v or "").strip().lower().replace("_", "-")
    if s in ("", "auto", "default"):
        return ""
    if s in ("hf", "huggingface", "hugging-face"):
        return "hf"
    if s in ("hf-mirror", "hfmirror", "mirror", "hfmirror-com"):
        return "hf-mirror"
    if s in ("modelscope", "model-scope", "ms", "modelscope-cn"):
        return "modelscope"
    return ""


def _probe_cmd(python_bin, timeout=6):
    py = shlex.quote(str(python_bin or "python3"))
    body = PROBE.replace("__ENDPOINTS__", repr(ENDPOINTS)).replace("__TIMEOUT__", str(int(timeout)))
    return "%s - <<'PY'\n%s\nPY" % (py, body)


def parse_probe_output(text):
    """从命令输出里取出探测 JSON；没有则返回 None。"""
    for line in reversed(str(text or "").splitlines()):
        idx = line.find("__REKIT_JSON__")
        if idx < 0:
            continue
        try:
            data = json.loads(line[idx + len("__REKIT_JSON__"):])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    return None


def recommend(results):
    """按探测结果给默认来源：本地 HF 能连就不动，否则镜像优先、再退魔搭。"""
    results = results or {}
    if (results.get("hf") or {}).get("ok"):
        return ""
    if (results.get("hf_mirror") or {}).get("ok"):
        return "hf-mirror"
    if (results.get("modelscope") or {}).get("ok"):
        return "modelscope"
    return ""


def summarize(results):
    """人话总结，直接放到创建面板提示里。"""
    results = results or {}
    name = {"hf": "HuggingFace", "hf_mirror": "HF 镜像", "modelscope": "魔搭"}
    parts = []
    for key in ("hf", "hf_mirror", "modelscope"):
        r = results.get(key) or {}
        parts.append("%s %s" % (name[key], "可连" if r.get("ok") else "不可达"))
    rec = recommend(results)
    if rec:
        tail = "建议改用「%s」下载。" % SOURCE_LABELS.get(rec, rec)
    elif not (results.get("hf") or {}).get("ok"):
        tail = "三个站点都不可达；生成代码时会退回合成数据兜底。"
    else:
        tail = "可以直接用 HuggingFace 下载。"
    return "；".join(parts) + "。" + tail


def check(host, timeout=6):
    """在目标机器上探测下载能力。

    返回 {"ok": True, "results": {...}, "recommended": "...", "summary": "..."}；
    连不上机器本身时 ok=False，error 是可读原因。
    """
    try:
        client = backend.connect(host, timeout=15)
        rc, out, err = ssh_runner.run(client, _probe_cmd(host.get("python_bin"), timeout),
                                      timeout=max(20, int(timeout) * 3 + 10))
    except Exception as e:
        return {"ok": False, "error": str(e)[:300], "results": {}, "recommended": "",
                "summary": "连不上目标机器，无法检测下载能力。"}
    results = parse_probe_output(out)
    if not results:
        return {"ok": False,
                "error": (str(err or "") or "目标机器的 Python 没有返回探测结果")[:300],
                "results": {}, "recommended": "",
                "summary": "检测命令没有返回结果，可稍后重试或手动选择下载来源。"}
    return {"ok": True, "results": results, "recommended": recommend(results),
            "summary": summarize(results)}
