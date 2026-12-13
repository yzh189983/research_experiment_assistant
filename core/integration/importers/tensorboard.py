"""TensorBoard 事件文件导入（可选依赖）。只读 scalar。

没装 tensorboard 包时 `available()` 返回 False，导入入口给出「先导出 CSV」的指引，
不会让整个页面报错。
"""
import os
import tempfile

from core.integration.importers.base import draft as _draft


def available():
    try:
        import tensorboard  # noqa: F401
        return True
    except Exception:
        return False


def parse(filename, data):
    if not available():
        raise ValueError("未安装 tensorboard 包；先 `pip install tensorboard`，"
                         "或从训练脚本导出 CSV 再导入。")
    from tensorboard.backend.event_processing.event_accumulator import EventAccumulator
    tmpdir = tempfile.mkdtemp(prefix="rekit-tb-")
    path = os.path.join(tmpdir, os.path.basename(filename) or "events.out.tfevents")
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else str(data).encode("utf-8"))
    acc = EventAccumulator(tmpdir, size_guidance={"scalars": 0})
    acc.Reload()
    metrics = []
    for tag in acc.Tags().get("scalars", []):
        for ev in acc.Scalars(tag):
            metrics.append((tag, ev.value, ev.step))
    if not metrics:
        raise ValueError("事件文件里没有 scalar 数据")
    return {"format": "tensorboard", "runs": [
        _draft(filename, metrics=metrics, source="tensorboard", filename=filename)
    ], "warnings": []}
