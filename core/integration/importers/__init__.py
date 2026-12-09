"""E2 外部实验导入适配器。

统一入口 `parse(source, filename, data)` 返回：
    {"format": "...", "runs": [draft...], "warnings": [...]}

draft 结构（由 `importers._draft` 保证字段齐全）：
    external_id / params / dataset / env / metrics / summary /
    started_at / finished_at / external_json

适配器只做解析，不写库；去重与落库在 web/capabilities.py。
"""
from core.integration.importers.csv_import import parse as parse_csv
from core.integration.importers.json_manifest import parse as parse_json
from core.integration.importers import tensorboard

SOURCES = {
    "csv": {
        "label": "CSV / JSON 清单",
        "hint": "长表 run_id,step,metric,value 或宽表每列一个指标；JSON 清单可带参数 / 数据 / 环境。",
        "available": True,
    },
    "tensorboard": {
        "label": "TensorBoard 事件文件",
        "hint": "上传 events.out.tfevents.*，只读取 scalar。",
        "available": tensorboard.available(),
    },
    "wandb": {
        "label": "W&B（可选依赖）",
        "hint": "安装 wandb 并配置 API key 后可导入；连不上时退回手动导出 CSV。",
        "available": False,
    },
    "mlflow": {
        "label": "MLflow（可选依赖）",
        "hint": "安装 mlflow 并配置 tracking URI 后可导入；连不上时退回手动导出 CSV。",
        "available": False,
    },
}


def parse(source, filename, data=b"", text=None, mapping=None):
    src = str(source or "").strip().lower()
    name = str(filename or "import.csv")
    if src in ("", "auto"):
        src = "tensorboard" if "tfevents" in name else ("json" if name.endswith(".json") else "csv")
    if src == "json":
        result = parse_json(name, data, text=text)
    elif src == "csv":
        result = parse_csv(name, data, text=text, mapping=mapping)
    elif src == "tensorboard":
        result = tensorboard.parse(name, data)
    elif src in ("wandb", "mlflow"):
        result = {"format": src, "runs": [], "warnings": [
            "%s 适配器需要安装可选依赖并配置凭据；当前不可用，请先从 %s 导出 CSV 再导入。"
            % (src, src)]}
    else:
        raise ValueError("不支持的导入来源：%s" % src)
    if not result.get("runs"):
        raise ValueError("；".join(result.get("warnings") or ["没有解析到可导入的 run"]))
    return result


def sources():
    out = []
    for key, item in SOURCES.items():
        out.append(dict(item, key=key))
    return out


