"""检测执行机器是否有可用 GPU（NVIDIA / nvidia-smi）。

创建实验前先确认目标机器有没有卡，避免方案和代码都按 GPU 写好了、
跑到一半才发现只能 CPU。查询走和部署同一条执行后端：本机直接跑，
SSH 机器用已保存的凭据连上去跑 `nvidia-smi`。

不追求覆盖所有加速卡：NVIDIA 用 nvidia-smi；没有该命令就明确回答
「未检测到 NVIDIA GPU」，而不是猜。
"""
from core.execution import backend, ssh_runner

# 一张卡输出一行：index, name, total MiB, used MiB, util %, driver[, power.draw, power.limit]
# J5：优先带功耗查询；旧驱动不支持 power 字段时自动回退到原查询，不报错。
_POWER_QUERY = (
    "nvidia-smi --query-gpu=index,name,memory.total,memory.used,"
    "utilization.gpu,driver_version,power.draw,power.limit "
    "--format=csv,noheader,nounits 2>/dev/null"
)
_BASE_QUERY = (
    "nvidia-smi --query-gpu=index,name,memory.total,memory.used,"
    "utilization.gpu,driver_version --format=csv,noheader,nounits 2>&1"
)
QUERY = (
    "if command -v nvidia-smi >/dev/null 2>&1; then "
    "(%s || %s); "
    "else echo __NO_GPU__; fi" % (_POWER_QUERY, _BASE_QUERY)
)

NO_GPU = "__NO_GPU__"


class GPUError(Exception):
    pass


def parse(output):
    """解析 nvidia-smi 的 CSV 输出，返回 {"available","count","gpus"}。

    名字里若带逗号会被拆坏，宁可跳过这一行也不要显示错位的显存数。
    """
    text = str(output or "").strip()
    if text == NO_GPU:
        return {"available": False, "count": 0, "gpus": [], "reason": "no_nvidia_smi"}
    gpus = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line == NO_GPU:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        try:
            index = int(parts[0])
            total = float(parts[2])
            used = float(parts[3])
            util = float(parts[4])
        except (TypeError, ValueError):
            continue
        def _opt(i):
            try:
                v = float(parts[i].strip())
                return v if v == v else None
            except (TypeError, ValueError, IndexError):
                return None
        gpus.append({
            "index": index,
            "name": parts[1],
            "memory_total_mb": int(total),
            "memory_used_mb": int(used),
            "memory_free_mb": max(0, int(total - used)),
            "util_percent": int(util),
            "driver": parts[5],
            "power_w": _opt(6) if len(parts) >= 7 else None,
            "power_limit_w": _opt(7) if len(parts) >= 8 else None,
        })
    if not gpus:
        low = text.lower()
        if "permission denied" in low:
            reason = "permission_denied"
        elif ("nvidia-smi has failed" in low or "couldn't communicate" in low
              or "no devices" in low or "no running" in low):
            reason = "driver_error"
        else:
            reason = "query_empty"
        return {"available": False, "count": 0, "gpus": [], "reason": reason,
                "detail": text[:240]}
    return {"available": True, "count": len(gpus), "gpus": gpus, "reason": ""}


def summarize(parsed):
    if parsed.get("available"):
        names = "、".join(
            "%s（%dGB，已用 %dMB）" % (g["name"], max(1, g["memory_total_mb"] // 1024),
                                     g["memory_used_mb"])
            for g in parsed["gpus"])
        return "检测到 %d 张可用 GPU：%s" % (parsed["count"], names)
    reason = parsed.get("reason")
    if reason == "no_nvidia_smi":
        return "未检测到 NVIDIA GPU（目标机器没有 nvidia-smi）"
    if reason == "permission_denied":
        return "目标机器有 nvidia-smi 但没有执行权限（多半是 CPU 实例占位文件，或 GPU 未挂载）"
    if reason == "driver_error":
        return "nvidia-smi 无法与显卡通信（驱动未就绪，或这台机器没有分配 GPU）"
    if reason == "query_empty":
        return "nvidia-smi 存在，但没有查到可用 GPU（驱动未就绪或没有显卡）"
    return "未检测到可用 GPU"


def check(host):
    """连上目标机器跑 nvidia-smi；连不上返回 ok=False。"""
    try:
        client = backend.connect(host, timeout=15)
        rc, out, err = ssh_runner.run(client, QUERY, timeout=25)
    except Exception as e:
        return {"ok": False, "error": str(e)[:300],
                "summary": "连不上目标机器，无法检测 GPU"}
    # stderr 已并进 stdout（2>&1），这里主要看退出码与解析结果
    parsed = parse(out)
    if not parsed.get("detail") and (err or "").strip():
        parsed["detail"] = str(err).strip()[:240]
    return {"ok": True, "available": parsed["available"],
            "count": parsed["count"], "gpus": parsed["gpus"],
            "reason": parsed.get("reason", ""),
            "detail": parsed.get("detail", ""),
            "summary": summarize(parsed)}
