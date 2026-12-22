"""内置实验模板：创新点 + 方案 + 代码 + 判据。

以前内置模板只有一句 innovation，选了模板新建实验后 02/03/06 三块全是空的，
看起来像"模板没生效"。这里把方案、代码骨架、预注册判据一并给出，
创建实验时由 app.py 写入 plan_json / code_json / criteria_json。
"""

import re

README = """# {title}

## 运行

```bash
{entry}
```

依赖：numpy（模板代码只用标准库 + numpy，无需 GPU）。
数据默认使用本地合成数据，把 `DATA_DIR` 指向真实数据集即可替换。
"""


def _code(entry, files):
    return {"entry": entry, "language": "python", "files": files}


CLASSIFIER_PLAN = {
    "core_claim": "在同一数据划分、同一随机种子下，改进方法应稳定优于基线分类器，"
                  "保证指标差异来自方法本身而不是训练预算。",
    "novelty": "把基线、改进方法、消融放在同一条流水线里跑，控制变量后再比指标。",
    "hypothesis": [
        "改进方法在 val/acc 上较逻辑回归基线提升 ≥ 2pp",
        "提升在 5 个随机种子下稳定（标准差 < 0.01）",
    ],
    "datasets": [{"name": "VQA-RAD 2.0", "note": "沿用官方训练/验证划分，不重新切分"}],
    "metrics": [
        {"name": "val/acc", "higher_better": True, "desc": "验证集准确率，主指标"},
        {"name": "train/loss", "higher_better": False, "desc": "训练损失，用来看收敛"},
    ],
    "baselines": ["逻辑回归基线", "两层 MLP 基线"],
    "ablations": ["去掉特征标准化", "去掉类别加权"],
    "variables": {
        "independent": "模型结构 / 特征处理方式",
        "dependent": "val/acc",
        "controlled": "数据划分、随机种子、训练轮数、学习率",
    },
    "implementation": {
        "framework": "numpy（CPU 即可）",
        "steps": [
            "加载并标准化特征，固定随机种子划分训练/验证",
            "训练逻辑回归基线，记录每个 epoch 的 train/loss 与 val/acc",
            "训练改进模型，其余配置完全一致",
            "对 5 个种子重复实验，汇总均值与标准差",
        ],
        "estimated_runtime": "约 10 分钟（CPU 可跑）",
    },
    "success_criteria": "val/acc ≥ 0.70，且较逻辑回归基线提升 ≥ 2pp",
    "failure_criteria": "val/acc < 0.66，或提升不足 1pp",
    "risks": ["合成数据上容易过拟合，需在真实数据上复核", "种子数太少会让标准差失真"],
}

CLASSIFIER_CRITERIA = {
    "success": [{"metric": "val/acc", "op": ">=", "threshold": 0.70, "use": "best"}],
    "failure": [{"metric": "val/acc", "op": "<", "threshold": 0.66, "use": "last"}],
}

CLASSIFIER_TRAIN = '''"""逻辑回归基线：只用 numpy，CPU 可跑。"""
import numpy as np

SEED = 42
EPOCHS = 200
LR = 0.1


def make_data(n=2000, d=20, seed=SEED):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, d))
    w = rng.normal(size=d)
    y = (X @ w > 0).astype(float)
    return X, y


def standardize(X):
    return (X - X.mean(0)) / (X.std(0) + 1e-8)


def split(X, y, ratio=0.8):
    n = int(len(X) * ratio)
    return X[:n], y[:n], X[n:], y[n:]


def sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def train(X, y, epochs=EPOCHS, lr=LR):
    w, b = np.zeros(X.shape[1]), 0.0
    for _ in range(epochs):
        p = sigmoid(X @ w + b)
        g = p - y
        w -= lr * (X.T @ g) / len(X)
        b -= lr * g.mean()
    return w, b


def accuracy(X, y, w, b):
    return float(((sigmoid(X @ w + b) > 0.5) == y).mean())


def main():
    X, y = make_data()
    X = standardize(X)
    Xtr, ytr, Xva, yva = split(X, y)
    w, b = train(Xtr, ytr)
    print(f"val/acc={accuracy(Xva, yva, w, b):.4f}")


if __name__ == "__main__":
    main()
'''

LORA_PLAN = {
    "core_claim": "在参数量固定的前提下，LoRA 微调能以远低于全参微调的开销取得接近的效果，"
                  "并且 rank 存在一个性价比拐点。",
    "novelty": "同时记录 rank、可训练参数量与指标，用「每万参数带来的指标增益」比较不同 rank。",
    "hypothesis": [
        "rank=8 的 val/acc 与全参微调差距 < 1pp",
        "rank 继续增大后指标增益边际递减",
    ],
    "datasets": [{"name": "VQA-RAD 2.0", "note": "取 10% 作为验证集"}],
    "metrics": [
        {"name": "val/acc", "higher_better": True, "desc": "验证集准确率"},
        {"name": "train/loss", "higher_better": False, "desc": "训练损失"},
    ],
    "baselines": ["全参微调", "冻结主干只训分类头"],
    "ablations": ["rank=4 / 8 / 16 / 32 四档对比"],
    "variables": {
        "independent": "LoRA rank",
        "dependent": "val/acc 与可训练参数量",
        "controlled": "学习率、batch size、训练步数、随机种子",
    },
    "implementation": {
        "framework": "PyTorch + peft",
        "steps": [
            "加载预训练主干，冻结全部原始参数",
            "按 rank 注入 LoRA 适配层，只训练适配层与分类头",
            "固定步数训练，记录 train/loss 与 val/acc",
            "对每档 rank 重复 3 个种子，统计指标与参数量",
        ],
        "estimated_runtime": "单卡约 1.5 小时（4 档 rank）",
    },
    "success_criteria": "rank=8 时 val/acc 与全参微调差距 < 1pp",
    "failure_criteria": "所有 rank 均低于冻结基线，或增益全部来自训练步数增加",
    "risks": ["小数据上 LoRA 收敛慢，步数不足会误判为无效"],
}

LORA_CRITERIA = {
    "success": [{"metric": "val/acc", "op": ">=", "threshold": 0.68, "use": "best"}],
    "failure": [{"metric": "val/acc", "op": "<", "threshold": 0.62, "use": "last"}],
}

LORA_TRAIN = '''"""LoRA 微调骨架：按 rank 注入适配层，只训练适配层与分类头。"""
import argparse

import torch
import torch.nn as nn

from peft import LoraConfig, get_peft_model


def build_backbone():
    # 演示用的小主干；真实实验替换成对应预训练模型
    return nn.Sequential(nn.Linear(768, 256), nn.ReLU(), nn.Linear(256, 128))


def attach_lora(backbone, rank):
    cfg = LoraConfig(r=rank, lora_alpha=rank * 2, lora_dropout=0.05,
                     target_modules=["0"], task_type="FEATURE_EXTRACTION")
    return get_peft_model(backbone, cfg)


def count_trainable(model):
    return sum(p.numel() for p in model.parameters() if p.requires_grad)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rank", type=int, default=8)
    ap.add_argument("--steps", type=int, default=500)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    torch.manual_seed(args.seed)
    model = attach_lora(build_backbone(), args.rank)
    head = nn.Linear(128, 2)
    opt = torch.optim.AdamW(list(model.parameters()) + list(head.parameters()), lr=args.lr)

    print(f"rank={args.rank} trainable_params={count_trainable(model)}")
    for step in range(1, args.steps + 1):
        x = torch.randn(16, 768)
        y = torch.randint(0, 2, (16,))
        loss = nn.functional.cross_entropy(head(model(x)), y)
        opt.zero_grad()
        loss.backward()
        opt.step()
        if step % 100 == 0:
            print(f"step={step} train/loss={loss.item():.4f}")


if __name__ == "__main__":
    main()
'''

GRID_PLAN = {
    "core_claim": "关键超参数的影响不是单调的，用小网格搜索能定位拐点，并验证所选配置在邻近取值上稳定。",
    "novelty": "记录每个组合的完整指标与耗时，不只报最优值，同时给出稳定性区间。",
    "hypothesis": [
        "学习率与 batch size 存在交互作用，最优组合不在边界上",
        "最优配置在邻近参数上指标下降 < 1pp（说明不是偶然点）",
    ],
    "datasets": [{"name": "VQA-RAD 2.0", "note": "固定划分，所有组合共用"}],
    "metrics": [
        {"name": "val/acc", "higher_better": True, "desc": "验证集准确率"},
        {"name": "train/loss", "higher_better": False, "desc": "训练损失"},
    ],
    "baselines": ["默认超参（lr=1e-3, batch=32）"],
    "ablations": ["逐维扫描 lr 与 batch"],
    "variables": {
        "independent": "学习率 lr、batch size",
        "dependent": "val/acc",
        "controlled": "随机种子、训练步数、数据划分",
    },
    "implementation": {
        "framework": "numpy（CPU 即可）",
        "steps": [
            "生成 3×3 网格：lr ∈ {1e-3, 5e-4, 1e-4} × batch ∈ {8, 16, 32}",
            "每个组合用同一随机种子训练并记录 val/acc 与耗时",
            "输出网格表，标注最优配置与相邻取值",
            "对最优配置重复 3 个种子确认稳定性",
        ],
        "estimated_runtime": "约 20 分钟（CPU 可跑）",
    },
    "success_criteria": "最优组合 val/acc 较默认配置提升 ≥ 1.5pp，且邻域波动 < 1pp",
    "failure_criteria": "最优组合就是边界值，或邻域波动 > 3pp",
    "risks": ["网格太粗会错过拐点", "只跑一个种子容易把噪声当信号"],
}

GRID_CRITERIA = {
    "success": [{"metric": "val/acc", "op": ">=", "threshold": 0.72, "use": "best"}],
    "failure": [{"metric": "val/acc", "op": "<", "threshold": 0.67, "use": "last"}],
}

GRID_TRAIN = '''"""超参网格：3x3 网格找拐点，输出完整表格。"""
import itertools

import numpy as np

LRS = [1e-3, 5e-4, 1e-4]
BATCHES = [8, 16, 32]
EPOCHS = 60


def make_data(n=1200, d=12, seed=7):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, d))
    w = rng.normal(size=d)
    y = (X @ w > 0).astype(float)
    return X, y


def sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def run(Xtr, ytr, Xva, yva, lr, bs):
    w, b = np.zeros(Xtr.shape[1]), 0.0
    for _ in range(EPOCHS):
        idx = np.random.default_rng(1).permutation(len(Xtr))
        for i in range(0, len(Xtr), bs):
            j = idx[i:i + bs]
            p = sigmoid(Xtr[j] @ w + b)
            g = p - ytr[j]
            w -= lr * (Xtr[j].T @ g) / len(j)
            b -= lr * g.mean()
    return float(((sigmoid(Xva @ w + b) > 0.5) == yva).mean())


def main():
    X, y = make_data()
    n = int(len(X) * 0.8)
    Xtr, ytr, Xva, yva = X[:n], y[:n], X[n:], y[n:]
    best = (0.0, None)
    print("lr\\tbatch\\tval/acc")
    for lr, bs in itertools.product(LRS, BATCHES):
        acc = run(Xtr, ytr, Xva, yva, lr, bs)
        print(f"{lr}\\t{bs}\\t{acc:.4f}")
        if acc > best[0]:
            best = (acc, (lr, bs))
    print(f"best={best[1]} val/acc={best[0]:.4f}")


if __name__ == "__main__":
    main()
'''

ABLATION_PLAN = {
    "core_claim": "逐项移除核心模块后指标应出现可解释的下降，从而证明每个模块都有贡献，"
                  "而不是整体效果来自某个隐藏变量。",
    "novelty": "消融按「单模块移除」逐项进行，其余配置完全冻结，并同时报告移除后的训练开销变化。",
    "hypothesis": [
        "移除任一模块都会让 val/acc 下降 ≥ 1pp",
        "移除核心模块的降幅明显大于移除辅助模块",
    ],
    "datasets": [{"name": "VQA-RAD 2.0", "note": "固定划分，各消融组共用"}],
    "metrics": [
        {"name": "val/acc", "higher_better": True, "desc": "验证集准确率"},
        {"name": "train/loss", "higher_better": False, "desc": "训练损失"},
    ],
    "baselines": ["完整模型"],
    "ablations": ["w/o 特征标准化", "w/o 类别加权", "w/o 两模块同时移除"],
    "variables": {
        "independent": "被移除的模块",
        "dependent": "val/acc 变化量",
        "controlled": "随机种子、训练轮数、学习率、数据划分",
    },
    "implementation": {
        "framework": "numpy（CPU 即可）",
        "steps": [
            "先训练完整模型作为基线并固定随机种子",
            "每次只关闭一个模块，其余代码路径不变",
            "记录每组的 val/acc 与相对基线变化",
            "对每组重复 3 个种子，确认降幅稳定",
        ],
        "estimated_runtime": "约 15 分钟（CPU 可跑）",
    },
    "success_criteria": "每个模块单独移除后 val/acc 下降 ≥ 1pp，且降幅方向与预期一致",
    "failure_criteria": "某个模块移除后指标无变化或反而上升（说明该模块无贡献）",
    "risks": ["模块之间强耦合时，单模块消融会低估贡献"],
}

ABLATION_CRITERIA = {
    "success": [{"metric": "val/acc", "op": ">=", "threshold": 0.70, "use": "best"}],
    "failure": [{"metric": "val/acc", "op": "<", "threshold": 0.65, "use": "last"}],
}

ABLATION_TRAIN = '''"""消融实验：一次 run 只跑一个变体，开关从 REKIT_PARAM_* / params.json 读取。"""
import json
import os

import numpy as np


def _param(name, default):
    """参数优先取 REKIT_PARAM_<NAME> 环境变量，其次 params.json（都不传保持默认）。"""
    env = os.environ.get("REKIT_PARAM_" + name.upper())
    if env is not None and str(env).strip() != "":
        return env
    try:
        with open("params.json", "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
    except Exception:
        data = {}
    for key in (name, name.upper(), name.lower()):
        if key in data and str(data[key]).strip() != "":
            return data[key]
    return default


def _bool(value, default=True):
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y", "t"):
        return True
    if text in ("0", "false", "no", "off", "n", "f"):
        return False
    return default


USE_STANDARDIZE = _bool(_param("USE_STANDARDIZE", True))
USE_CLASS_WEIGHT = _bool(_param("USE_CLASS_WEIGHT", True))
SEED = int(float(_param("SEED", 42)))
EPOCHS = int(float(_param("EPOCHS", 120)))
LR = float(_param("LR", 0.1))


def make_data(n=1600, d=16, seed=SEED):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, d))
    w = rng.normal(size=d)
    y = (X @ w > 0).astype(float)
    return X, y


def sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def fit(Xtr, ytr, Xva, yva):
    if USE_STANDARDIZE:
        mu, sd = Xtr.mean(0), Xtr.std(0) + 1e-8
        Xtr, Xva = (Xtr - mu) / sd, (Xva - mu) / sd
    w, b = np.zeros(Xtr.shape[1]), 0.0
    for _ in range(EPOCHS):
        p = sigmoid(Xtr @ w + b)
        g = p - ytr
        if USE_CLASS_WEIGHT:
            npos = max(ytr.sum(), 1)
            nneg = max(len(ytr) - npos, 1)
            wgt = np.where(ytr > 0.5, len(ytr) / (2 * npos), len(ytr) / (2 * nneg))
            g = g * wgt
        w -= LR * (Xtr.T @ g) / len(Xtr)
        b -= LR * g.mean()
    return float(((sigmoid(Xva @ w + b) > 0.5) == yva).mean())


def main():
    X, y = make_data()
    n = int(len(X) * 0.8)
    Xtr, ytr, Xva, yva = X[:n], y[:n], X[n:], y[n:]
    acc = fit(Xtr, ytr, Xva, yva)
    label = ("standardize=%s class_weight=%s seed=%s"
             % (USE_STANDARDIZE, USE_CLASS_WEIGHT, SEED))
    print(f"{label}\tval/acc={acc:.4f}")
    # 监控端按 @@METRIC 协议解析指标；一次 run 只报这一个变体的结果
    print(f"@@METRIC name=val/acc value={acc:.4f} step=0")


if __name__ == "__main__":
    main()
'''


BUILTIN_TEMPLATES = [
    {
        "id": "classifier",
        "name": "训练分类器",
        "innovation": "在小规模数据集上训练一个分类器，比较基线方法与改进方法的准确率，"
                      "并给出可复现的指标曲线。",
        "plan": CLASSIFIER_PLAN,
        "criteria": CLASSIFIER_CRITERIA,
        "code": _code("python3 train.py", [
            {"path": "train.py", "content": CLASSIFIER_TRAIN},
            {"path": "README.md", "content": README.format(
                title="训练分类器", entry="python3 train.py")},
        ]),
    },
    {
        "id": "lora",
        "name": "LoRA 微调",
        "innovation": "对一个小模型做 LoRA 微调，比较不同 rank 下的效果与训练开销，"
                      "验证参数高效微调的有效性。",
        "plan": LORA_PLAN,
        "criteria": LORA_CRITERIA,
        "code": _code("python3 lora_finetune.py --rank 8", [
            {"path": "lora_finetune.py", "content": LORA_TRAIN},
            {"path": "README.md", "content": README.format(
                title="LoRA 微调", entry="python3 lora_finetune.py --rank 8")},
        ]),
    },
    {
        "id": "grid",
        "name": "超参网格",
        "innovation": "对关键超参数做小型网格搜索，记录每组参数的核心指标，"
                      "选出最优配置并说明稳定性。",
        "plan": GRID_PLAN,
        "criteria": GRID_CRITERIA,
        "code": _code("python3 grid_search.py", [
            {"path": "grid_search.py", "content": GRID_TRAIN},
            {"path": "README.md", "content": README.format(
                title="超参网格", entry="python3 grid_search.py")},
        ]),
    },
    {
        "id": "ablation",
        "name": "消融实验",
        "innovation": "围绕核心方法做消融实验，逐项移除关键模块并比较指标变化，"
                      "验证每个模块的贡献。",
        "plan": ABLATION_PLAN,
        "criteria": ABLATION_CRITERIA,
        "code": _code("python3 ablation.py", [
            {"path": "ablation.py", "content": ABLATION_TRAIN},
            {"path": "README.md", "content": README.format(
                title="消融实验", entry="python3 ablation.py") + (
                "\n## 消融批次参数\n\n本模板的 `ablation.py` 读取 "
                "`REKIT_PARAM_USE_STANDARDIZE` / `REKIT_PARAM_USE_CLASS_WEIGHT` / "
                "`REKIT_PARAM_SEED` 等参数（也支持 `params.json`），一次 run 只跑一个变体。\n"
                "在实验页「批量运行」的消融面板里配置 `base` 与 `variants` 即可："
                "每个变体独立 run、独立证据与成本。\n")},
        ]),
    },
]


def builtin_by_id(tid):
    return next((t for t in BUILTIN_TEMPLATES if t["id"] == tid), None)


def public_view():
    """给前端下拉用的轻量投影：不带代码正文，只说明是否含方案/代码/判据。"""
    return [{"id": t["id"], "name": t["name"], "innovation": t["innovation"],
             "custom": False, "has_content": bool(t.get("plan"))}
            for t in BUILTIN_TEMPLATES]


# ---- F21：模板参数化（{{lr}} / {{seed}} / {{dataset}} ...） ----
# 约定：占位符只认 {{name}}，name 限字母数字下划线与点、短横线；
# 渲染时没给值的占位符原样保留，让用户一眼看出漏填，而不是悄悄变成空字符串。

_PH_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.\-]{0,39})\s*\}\}")


def _walk(obj):
    """深度遍历 dict / list / str，产出字符串节点。"""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            for s in _walk(v):
                yield s
    elif isinstance(obj, list):
        for v in obj:
            for s in _walk(v):
                yield s


def find_placeholders(obj):
    """列出模板内容里出现的占位符（去重、按首次出现排序）。"""
    seen = []
    for text in _walk(obj):
        for m in _PH_RE.finditer(text):
            if m.group(1) not in seen:
                seen.append(m.group(1))
    return seen


def render_text(text, params):
    """把 {{key}} 换成 params[key]；没给值的保持原样。"""
    if not isinstance(text, str) or not text:
        return text
    p = params or {}

    def _sub(m):
        key = m.group(1)
        if key not in p:
            return m.group(0)
        val = p.get(key)
        if val is None:
            return ""
        return str(val)[:2000]

    return _PH_RE.sub(_sub, text)


def render_obj(obj, params):
    """渲染任意模板 payload（str / list / dict 递归）。"""
    if isinstance(obj, str):
        return render_text(obj, params)
    if isinstance(obj, list):
        return [render_obj(v, params) for v in obj]
    if isinstance(obj, dict):
        return {k: render_obj(v, params) for k, v in obj.items()}
    return obj


def clean_params(raw, limit=20):
    """只接受扁平标量参数：{key: "1e-4"}；其余丢弃，避免把结构塞进模板。"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in list(raw.items())[:limit]:
        key = str(k or "").strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.\-]{0,39}", key):
            continue
        if isinstance(v, bool):
            out[key] = "true" if v else "false"
        elif isinstance(v, (int, float, str)):
            out[key] = str(v)[:200]
        # 列表/字典等复杂值直接忽略
    return out
