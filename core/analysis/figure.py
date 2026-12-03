"""A4：服务端出图（SVG / PDF）。

matplotlib 是可选依赖：没装就明确报错，不要悄悄退化成 PNG 糊图。
前端交互图仍用 canvas；这里只负责「要贴进论文/报告」的矢量图。
"""
import io


class MissingDependency(RuntimeError):
    pass


def _plt():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        return plt
    except Exception as e:
        raise MissingDependency(
            "导出 SVG/PDF 需要 matplotlib：pip install matplotlib（%s）" % e)


def _draw(plt, data, title="", log=False, width=6.4, height=4.0):
    metrics = (data or {}).get("metrics") or []
    if not metrics:
        raise ValueError("没有可画的指标")
    m = metrics[0]
    fig, ax = plt.subplots(figsize=(width, height))
    for run in m["runs"]:
        pts = run["points"]
        ax.plot([p["x"] for p in pts], [p["y"] for p in pts], lw=1.2,
                label="run %s" % run["run_id"])
    band = m.get("band")
    if band:
        ax.fill_between(band["x"], band["lo"], band["hi"], alpha=0.18, label="±1 std")
    if log:
        ax.set_yscale("log")
    ax.set_xlabel("wall time (s)" if data.get("x") == "wall" else "step")
    ax.set_ylabel(m["name"])
    ax.set_title(title or m["name"])
    ax.grid(alpha=0.25)
    ax.legend(fontsize=7, frameon=False)
    fig.tight_layout()
    return fig


def render(data, fmt="svg", title="", log=False, width=6.4, height=4.0):
    """返回 (bytes, mimetype)；fmt 仅支持 svg / pdf。"""
    fmt = (fmt or "svg").lower()
    if fmt not in ("svg", "pdf"):
        raise ValueError("只支持 svg / pdf")
    plt = _plt()
    fig = _draw(plt, data, title=title, log=log, width=width, height=height)
    buf = io.BytesIO()
    fig.savefig(buf, format=fmt)
    plt.close(fig)
    return buf.getvalue(), ("image/svg+xml" if fmt == "svg" else "application/pdf")
