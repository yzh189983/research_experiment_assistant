"""LLM 调用层 —— 任意 OpenAI 兼容接口（智谱 / DeepSeek / Qwen / OpenAI）。

可靠性：指数退避重试（429/5xx/超时）、多模型 fallback、流式输出、
连续失败熔断、JSON 解析失败自修复一次。
"""
import json
import random
import re
import threading
import time

import requests

import config
from core import crypto
from core.ai import presets
from core.infra import textfix

_local = threading.local()
_circuit = {"fails": 0, "open_until": 0.0}
_circuit_lock = threading.Lock()


def last_usage():
    """返回当前线程最近一次 LLM 调用的 token 用量，供成本账本记录。"""
    return getattr(_local, "last_usage", None)


def last_finish_reason():
    """最近一次调用的 finish_reason：length 表示输出撞到 max_tokens 上限，被截断。"""
    return getattr(_local, "last_finish_reason", "") or ""


def last_reasoning_chars():
    """最近一次调用里思考链（reasoning_content）的字符数。

    推理模型的思考也计入 max_tokens，思考很长而正文为空时，
    真正的原因是「预算被思考吃光」，而不是方案信息太少。
    """
    return int(getattr(_local, "last_reasoning_chars", 0) or 0)




class LLMError(Exception):
    pass


def _cfg():
    return config.load_config()["llm"]


def is_configured():
    c = _cfg()
    if c.get("api_key"):
        return True
    # 本机 / 内网的 OpenAI 兼容服务（Ollama、vLLM）通常不校验 Key，不应被判为「未配置」
    return bool(c.get("model") and presets.is_local_endpoint(c.get("base_url")))


def _circuit_check():
    """熔断：连续失败达到阈值时短暂拒绝调用，避免烧 token。"""
    with _circuit_lock:
        if _circuit["open_until"] > time.time():
            left = int(_circuit["open_until"] - time.time())
            raise LLMError(f"LLM 连续失败过多，已熔断保护，{left} 秒后重试")


def _circuit_fail():
    cfg = _cfg()
    threshold = int(cfg.get("circuit_break_after") or 0)
    with _circuit_lock:
        if not threshold:
            return
        _circuit["fails"] += 1
        if _circuit["fails"] >= threshold:
            _circuit["open_until"] = time.time() + 60
            _circuit["fails"] = 0


def _circuit_ok():
    with _circuit_lock:
        _circuit["fails"] = 0
        _circuit["open_until"] = 0.0


def circuit_status():
    with _circuit_lock:
        left = max(0, int(_circuit["open_until"] - time.time()))
        return {"open": left > 0, "retry_after_sec": left, "consecutive_fails": _circuit["fails"]}


def reset_circuit():
    with _circuit_lock:
        _circuit["fails"] = 0
        _circuit["open_until"] = 0.0


def _record_usage(data, r, model):
    usage = data.get("usage") or {}
    _local.last_usage = {
        "model": data.get("model") or model or "",
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or
                            (int(usage.get("prompt_tokens") or 0) +
                             int(usage.get("completion_tokens") or 0))),
        "request_id": r.headers.get("x-request-id") or data.get("id") or "",
    }


def _friendly_err(msg):
    """把内部错误码翻成人话，避免界面上直接出现 server_502 这种字样。"""
    s = str(msg or "")
    if s.startswith("server_"):
        return f"上游返回 {s[7:]}：请检查地址是否正确，或反向代理 / 系统代理是否拦住了请求"
    if s == "timeout":
        return "请求超时：检查防火墙或安全组是否放行该端口"
    if s == "connect_error":
        return ("连接失败：确认模型服务已启动、地址与端口可达；"
                "跨机器访问本地模型时，Ollama 需 OLLAMA_HOST=0.0.0.0，vLLM 需 --host 0.0.0.0")
    if s == "rate_limit":
        return "上游限流（429）：稍后再试，或降低并发"
    return s


def _post_once(url, headers, payload, timeout, stream=False):
    """单次 POST；返回 (response, error_str)。429/5xx/超时 视为可重试。"""
    # 本机 / 内网地址不走系统代理：否则会被代理拦成 502，本地模型永远连不上
    proxies = {"http": None, "https": None} if presets.is_local_endpoint(url) else None
    try:
        r = requests.post(url, headers=headers, json=payload,
                          timeout=timeout, stream=stream, proxies=proxies)
    except requests.Timeout:
        return None, "timeout"
    except requests.ConnectionError:
        # 连接被拒 / 端口不通，统一归一化，避免把 urllib3 的长文案直接怼给用户
        return None, "connect_error"
    except requests.RequestException as e:
        # DNS / 证书等，消息通常不长，原样返回
        return None, crypto.redact(str(e))
    if r.status_code == 429:
        return r, "rate_limit"
    if r.status_code >= 500:
        return r, f"server_{r.status_code}"
    if r.status_code >= 400:
        return r, None  # 4xx（非 429）不可重试，交给调用方解析错误
    return r, None


def _retry_delay(attempt, base):
    return base * (2 ** attempt) + random.uniform(0, 0.3)


def _models(c):
    models = [c.get("model")]
    for m in (c.get("fallback_models") or []):
        if m and m not in models:
            models.append(m)
    return models


def chat_models():
    """可切换的模型清单：设置页勾选的 enabled_models，主模型永远在列表里。"""
    c = _cfg()
    out = []
    for m in (c.get("enabled_models") or []):
        m = str(m or "").strip()
        if m and m not in out:
            out.append(m)
    main = str(c.get("model") or "").strip()
    if main and main not in out:
        out.insert(0, main)
    return {"models": out, "default": main or (out[0] if out else "")}


def pick_model(model=None):
    """把前端传来的模型名收敛到白名单里：不认识的名字一律回主模型，避免手改请求打到任意模型。"""
    info = chat_models()
    want = str(model or "").strip()[:120]
    if want and want in info["models"]:
        return want
    return info["default"]


def _models_url(base_url):
    """把用户填的接口地址收拾成 …/models 这一层。"""
    url = str(base_url or "").strip().rstrip("/")
    for tail in ("/chat/completions", "/completions"):
        if url.endswith(tail):
            url = url[: -len(tail)].rstrip("/")
            break
    return url + "/models"


def list_models(base_url=None, api_key=None, timeout=15):
    """列出该地址下可用的模型（OpenAI 兼容 GET /models）。

    设置页「填网址 + Key → 拉取模型列表」用它，返回
    {"models": [{"id", "owned_by"}], "url"}；失败抛 LLMError，消息写清下一步查什么。
    """
    c = _cfg()
    url = _models_url(base_url or c.get("base_url"))
    key = str(api_key or c.get("api_key") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise LLMError("接口地址要以 http:// 或 https:// 开头，例如 https://open.bigmodel.cn/api/paas/v4")
    headers = {"Authorization": "Bearer " + key} if key else {}
    proxies = {"http": None, "https": None} if presets.is_local_endpoint(url) else None
    try:
        r = requests.get(url, headers=headers, timeout=timeout, proxies=proxies)
    except requests.Timeout:
        raise LLMError("请求超时：确认该地址可达、端口放行，或稍后再试")
    except requests.ConnectionError:
        raise LLMError("连接失败：确认模型服务已启动、地址与端口可达")
    except requests.RequestException as e:
        raise LLMError(crypto.redact(str(e)))
    if r.status_code in (401, 403):
        raise LLMError("Key 无效或没有列模型的权限（HTTP %d）" % r.status_code)
    if r.status_code == 404:
        raise LLMError("该地址没有 /models 接口（404）：确认只填到 /v1 这一层，别带 /chat/completions")
    if r.status_code >= 400:
        raise LLMError("上游返回 HTTP %d：%s" % (r.status_code, crypto.redact((r.text or "")[:120])))
    try:
        data = r.json()
    except ValueError:
        raise LLMError("返回的不是 JSON：确认填的是 OpenAI 兼容接口地址，而不是网页地址")
    rows = data.get("data") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        rows = (data.get("models") if isinstance(data, dict) else None) or []
    out, seen = [], set()
    for row in rows:
        if isinstance(row, str):
            mid, owner = row, ""
        elif isinstance(row, dict):
            mid = row.get("id") or row.get("name") or row.get("model") or ""
            owner = row.get("owned_by") or row.get("organization") or ""
        else:
            continue
        mid = str(mid).strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        out.append({"id": mid, "owned_by": str(owner)[:60]})
    out.sort(key=lambda x: x["id"].lower())
    return {"models": out, "url": url}


def chat(messages, system=None, json_mode=False, temperature=None, max_tokens=8000,
         stream=False, on_delta=None, cfg_override=None, fast=False):
    """调用 LLM。支持重试/fallback/流式。

    cfg_override 可临时覆盖 llm 配置（如卡卡专用模型），不改动用户设置。
    stream=True 时逐块把 delta 交给 on_delta(text) 回调，返回完整文本。
    fast=True 用于「测试连通性」这类交互场景：只试主模型、不重试、超时压到 20 秒。
    """
    c = _cfg()
    if cfg_override:
        c = dict(c, **{k: v for k, v in cfg_override.items() if v not in (None, "")})
    if not c.get("api_key") and not presets.is_local_endpoint(c.get("base_url")):
        raise LLMError("还没有配置 LLM API Key。请到「设置」选择厂商并填写 Key；"
                       "本地模型请把接口地址填成本机地址，例如 http://127.0.0.1:11434/v1。")
    if stream and on_delta is None:
        stream = False  # 无回调时退回非流式

    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.extend(messages)

    base_payload = {
        "messages": msgs,
        "temperature": c.get("temperature", 0.35) if temperature is None else temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        base_payload["response_format"] = {"type": "json_object"}

    url = c["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if c.get("api_key"):
        # 本地模型通常不鉴权，空 Bearer 反而会被部分服务拒绝
        headers["Authorization"] = f"Bearer {c['api_key']}"
    timeout = c.get("timeout", 240)
    max_retries = int(c.get("max_retries", 3) or 0)
    base_delay = float(c.get("retry_base_sec", 1.0) or 1.0)
    use_stream = bool(stream or c.get("stream"))
    if fast:
        max_retries = 0
        timeout = min(timeout, 20)
        use_stream = False

    last_err = "未知错误"
    models = [c.get("model")] if fast else _models(c)
    for model in models:
        _circuit_check()
        for attempt in range(max_retries + 1):
            payload = dict(base_payload, model=model, stream=use_stream)
            # 提交前按上游能力自我修剪：不支持 response_format 就去掉；
            # 输出上限比请求值小（glm 系常见 4k）就降一档重试，别拿 400 直接判失败
            r, err = _post_once(url, headers, payload, timeout, stream=use_stream)
            for _ in range(2):
                if r is None or r.status_code not in (400, 422):
                    break
                body = (r.text or "").lower()
                if "response_format" in body and "response_format" in payload:
                    payload.pop("response_format", None)
                else:
                    mt = int(payload.get("max_tokens") or 0)
                    smaller = max(4096, mt // 4)
                    if mt <= 4096 or smaller >= mt or not any(
                            k in body for k in ("max_tokens", "maximum", "too large", "超出", "最大")):
                        break
                    payload["max_tokens"] = smaller
                r, err = _post_once(url, headers, payload, timeout, stream=use_stream)

            if err:  # 可重试错误
                last_err = err
                if attempt < max_retries:
                    time.sleep(_retry_delay(attempt, base_delay))
                    continue
                break  # 该模型重试耗尽，换下一个

            if r is None:
                last_err = "无响应"
                break

            if r.status_code >= 400:
                last_err = crypto.redact(f"LLM 返回 {r.status_code}: {(r.text or '')[:300]}")
                break  # 4xx 换模型无意义但可试下一个

            try:
                if use_stream:
                    full, usage, req_id, finish = _parse_stream(r, on_delta, model)
                    reasoning_len = 0
                else:
                    data = r.json()
                    choice = (data.get("choices") or [{}])[0]
                    msg = choice.get("message") or {}
                    # 部分推理模型只给 reasoning_content，content 为空；缺字段时不要 KeyError
                    full = msg.get("content") or ""
                    reasoning_len = len(msg.get("reasoning_content") or msg.get("reasoning") or "")
                    usage = data.get("usage") or {}
                    req_id = r.headers.get("x-request-id") or data.get("id") or ""
                    finish = choice.get("finish_reason") or ""
                _local.last_finish_reason = finish or ""
                _local.last_reasoning_chars = reasoning_len
                _local.last_usage = {
                    "model": model,
                    "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(usage.get("completion_tokens") or 0),
                    "total_tokens": int(usage.get("total_tokens") or
                                        (int(usage.get("prompt_tokens") or 0) +
                                         int(usage.get("completion_tokens") or 0))),
                    "request_id": req_id or "",
                }
                _circuit_ok()
                return textfix.fix_str(full)
            except Exception as e:
                last_err = crypto.redact(f"无法解析 LLM 响应：{e}")
                break

        _circuit_fail()
        # 主模型失败，尝试下一个 fallback
    raise LLMError(_friendly_err(last_err))


def _parse_stream(resp, on_delta, model):
    """解析 SSE 流式响应，逐块回调 delta，返回完整文本。"""
    full = []
    usage = {}
    req_id = resp.headers.get("x-request-id") or ""
    finish = ""
    # 多数 OpenAI 兼容服务的 text/event-stream 不带 charset；requests 会按
    # ISO-8859-1 解码，中文直接变 mojibake。这里强制按 UTF-8 读。
    try:
        resp.encoding = "utf-8"
    except Exception:
        pass
    for line in resp.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            break
        try:
            chunk = json.loads(raw)
        except Exception:
            continue
        if chunk.get("usage"):
            usage = chunk["usage"]
        try:
            choice = chunk["choices"][0]
        except (KeyError, IndexError):
            continue
        if choice.get("finish_reason"):
            finish = choice["finish_reason"]
        delta = (choice.get("delta") or {}).get("content") or ""
        if delta:
            full.append(delta)
            if on_delta:
                on_delta(delta)
    return textfix.fix_str("".join(full)), usage, req_id, finish


def extract_json(text):
    """从可能带 ``` 包裹或前后废话的文本里抠出 JSON 对象。"""
    if not text:
        raise LLMError("LLM 返回为空")
    t = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    # 找到第一个 { 到最后一个 } 的平衡片段
    start = t.find("{")
    if start == -1:
        raise LLMError(f"响应中没有 JSON：{text[:300]}")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(t)):
        ch = t[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(t[start:i + 1])
                except Exception as e:
                    raise LLMError(f"JSON 解析失败：{e}")
    raise LLMError("JSON 结构不完整")


def chat_json(messages, system=None, **kw):
    """调用 LLM 并解析 JSON；解析失败时把错误+原始输出回喂模型自修一次。"""
    raw = chat(messages, system=system, json_mode=True, **kw)
    try:
        return extract_json(raw)
    except LLMError as first_err:
        repair_msgs = list(messages) + [
            {"role": "assistant", "content": raw[:4000]},
            {"role": "user", "content":
             ("上一次响应不是合法 JSON，解析错误：%s\n"
              "请只输出修正后的合法 JSON 对象，不要解释、不要代码块。" % str(first_err)[:300])},
        ]
        try:
            fixed = chat(repair_msgs, system=system, json_mode=True, **kw)
            return extract_json(fixed)
        except Exception:
            raise first_err
