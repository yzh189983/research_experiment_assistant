"""实验方案 → 可执行代码文件集。

生成约束（很重要，决定实验能不能无人值守跑完）：
1. 必须有 main.py 入口，且完全无交互（不 input()、不等确认）。
2. 所有指标必须用 `@@METRIC name=value step=n` 单行上报，监控端靠它画曲线。
3. 必须自动检测 GPU，没有就用 CPU；默认小规模，可用环境变量放大。
4. 数据拿不到时必须降级到合成数据继续跑完，不能直接崩。
5. 异常要打印完整 traceback 并以非零码退出，方便判失败。
6. 支持 REKIT_SMOKE=1 的试跑契约：1–2 步、小 batch、输出到 smoke/、结束打印 @@SMOKE_OK。
"""
import json
import re
import time

import config
from core import llm
from core.infra import textfix

SYSTEM = """你是资深科研工程师（ML/CV/NLP 方向），负责把实验方案写成可以直接在远程服务器上
无人值守跑完的 Python 代码。你的代码必须一次跑通，宁可规模小也不要跑不动。只输出 JSON。"""

PROMPT = """请把下面这份实验方案实现成**一个**可执行的 Python 脚本。

<实验方案>
{plan}
</实验方案>

<目标机器>
- 操作系统：Linux
- Python：{python_bin}（会创建 venv 安装 requirements.txt）
- GPU：{gpu_hint}
- 网络与下载：{download}
- 时间预算：{runtime_hint}
</目标机器>

{baseline}

规模纪律（违反任何一条都会导致输出装不下、代码写不完）：
1. 只需要两个文件：main.py 与 requirements.txt。不要 README、报告、图表脚本、测试文件，也不要拆成多模块。
2. 方案里的所有 baseline / ablation 变体，全部写成 main.py 里同一个配置循环：换超参跑几遍，
   指标名加后缀区分（如 accuracy_word_tfidf_nb / accuracy_char_ngram_nb），不要为每个变体复制一份代码。
3. main.py 控制在 400 行以内，优先用 sklearn Pipeline、pandas 的现成 API；不画图、不写 markdown 报告，
   最后只 print 一张「结果汇总」表。
4. 数据优先读本地路径；读不到就现场生成合成数据（np.random / 内置小样本），打印 warning 后继续跑完，
   绝对不允许因为数据问题直接崩掉；支持环境变量 SCALE=full 时放大规模。
5. 每算出一个指标立刻 print("@@METRIC name=<指标名> value=<数值> step=<整数>", flush=True)，
   指标名与方案 metrics.name 一致；关键阶段打印 [stage] xxx 便于监控。
6. 从环境变量 SEED 读随机种子并打印 [env] seed=...；主流程用 try/except 包住，异常打印 traceback 后 sys.exit(1)。
7. 必须支持试跑契约：读环境变量 REKIT_SMOKE，等于 1 时把训练 / 评估步数截到 1–2 步、
   batch size 取小值（如 2）、数据只取一个 batch，跳过 wandb / HF 上传 / 长耗时评估等外部副作用，
   输出目录切到 smoke/（可用 REKIT_SMOKE_OUTPUT，默认 smoke），不覆盖正式产物；
   正常结束先 print("@@SMOKE_OK", flush=True) 再退出 0，失败时非零退出并保留可读错误。
   环境变量不存在时行为与原来完全一致。
8. 不要输出解释、不要输出思考过程、不要分步说明，只输出最终 JSON。

输出 JSON：
{{
  "files": [
    {{"path": "main.py", "content": "完整代码，JSON 里换行用 \\n 转义"}},
    {{"path": "requirements.txt", "content": "每行一个依赖，尽量少而稳"}}
  ],
  "entry": "main.py",
  "run_cmd": "python main.py",
  "requirements": "主要依赖简述",
  "notes": "2-4 句：实现了哪些变体、数据兜底方式、与方案的偏差"
}}"""

CONTINUE_MSG = ("你上一条回复在输出 JSON 中途被长度上限截断。请从截断处**接着**输出剩余部分："
                "不要重复已经输出的内容，不要从头重写，不要解释，不要加代码块标记，直接继续。")

MAX_TURNS = 3


def _max_tokens():
    """代码生成的单次输出上限。推理模型的思考链也占预算，默认值要给足。"""
    try:
        n = int((config.load_config().get("llm") or {}).get("code_max_tokens") or 0)
    except Exception:
        n = 0
    return n if n > 0 else 32000


def _empty_hint():
    if llm.last_finish_reason() == "length" and llm.last_reasoning_chars() > 2000:
        return ("模型的输出预算被思考过程吃光了：这次调用把上限全花在 reasoning 上，正文一个字符都没输出。"
                "这不是方案信息不足。请到「设置 → 模型」把「代码生成输出上限」调大，"
                "或换成不带思考链的模型后再试。")
    return "模型返回了空内容：先在设置里测试连通性，确认模型服务可用后重试。"


class _CodeProgress:
    """把流式输出里的 ``"path": "xxx.py"`` 认出来，节流报告「正在写哪个脚本」。

    LLM 是在一个 JSON 里连续写多个文件，没有真正的「文件级进度」；但流式输出
    里一旦出现 ``"path": "main.py"``，就说明正在写这个文件。用它给用户一个
    真实的「正在写什么 py」提示，比按时间猜阶段可信。
    """

    FILE_RE = re.compile(r'"path"\s*:\s*"([^"]{1,120})"')

    def __init__(self, emit, interval=2.0):
        self.emit = emit
        self.interval = interval
        self.tail = ""
        self.chars = 0
        self.files = []
        self.current = ""
        self.last_at = 0.0

    def feed(self, delta):
        if not self.emit:
            return
        delta = delta or ""
        self.chars += len(delta)
        self.tail = (self.tail + delta)[-800:]
        for m in self.FILE_RE.finditer(self.tail):
            path = m.group(1).strip()
            if path and path not in self.files:
                self.files.append(path)
            if path:
                self.current = path
        now = time.time()
        if now - self.last_at >= self.interval:
            self.last_at = now
            self.emit(self._message())

    def _message(self):
        if self.files:
            names = "、".join(self.files[-3:])
            return "正在编写 %s（已输出 %s 字）" % (names, format(self.chars, ","))
        return "模型正在设计代码结构（已输出 %s 字）…" % format(self.chars, ",")

    def done(self, code):
        if not self.emit:
            return
        files = [f.get("path") for f in (code or {}).get("files") or []]
        self.emit("代码已写完：%s，正在校验…" % ("、".join(files) or "main.py"))


DOWNLOAD_PROMPTS = {
    "hf": "目标机器可以访问 HuggingFace，可正常用 datasets / huggingface_hub 下载公开数据与模型。",
    "hf-mirror": ("目标机器连不上 huggingface.co，但可以访问 https://hf-mirror.com 镜像。"
                  "下载 HuggingFace 数据集/模型前，先 os.environ.setdefault("
                  "'HF_ENDPOINT', 'https://hf-mirror.com')，且必须放在 import datasets / "
                  "huggingface_hub 之前；其余 API 不变。"),
    "modelscope": ("目标机器连不上 huggingface.co，改用魔搭 ModelScope 下载：模型用 "
                   "from modelscope import snapshot_download，数据集用 "
                   "from modelscope.msdatasets import MsDataset；把 modelscope 写进 "
                   "requirements.txt，下载失败必须退回合成数据继续跑完。"),
}


def _download_hint(source):
    return DOWNLOAD_PROMPTS.get(str(source or "").strip().lower(),
                                "可能无法访问外网下载大模型权重；公开小数据集通常可下载。")


def generate_code(plan, python_bin="python3", gpu=False, feedback=None, baseline="",
                  download_source="", on_progress=None):
    metrics = ", ".join(m["name"] for m in plan.get("metrics", []))
    runtime_hint = (plan.get("implementation") or {}).get("estimated_runtime") or "15 分钟"
    bl = ""
    if (baseline or "").strip():
        bl = ("研究者提供了 baseline 代码，请在它的基础上改造，不要从零重写：\n"
              "- 保留原有的数据加载、训练/评估循环与指标上报方式，改动尽量局部；\n"
              "- files 里要给出被改动文件的**完整内容**（不是 diff），路径与 baseline 一致；\n"
              "- notes 里说明改了哪几个文件、新增了什么、为什么能验证创新点。\n"
              f"<baseline_code>\n{baseline.strip()}\n</baseline_code>")
    prompt = PROMPT.format(
        plan=json.dumps(plan, ensure_ascii=False, indent=2),
        python_bin=python_bin,
        gpu_hint="有（优先用 GPU，但要能退回 CPU）" if gpu else "无 / 未知（必须能在 CPU 上跑完）",
        download=_download_hint(download_source),
        runtime_hint=runtime_hint,
        baseline=bl,
    ) + f"\n\n需要上报的指标名：{metrics}。"
    if feedback:
        prompt += f"\n\n研究者的修改意见（必须采纳）：\n{feedback}"

    max_tokens = _max_tokens()
    messages = [{"role": "user", "content": prompt}]
    raw = ""
    tracker = _CodeProgress(on_progress) if on_progress else None
    for _ in range(MAX_TURNS):
        if tracker:
            got = llm.chat(messages, system=SYSTEM, temperature=0.2, max_tokens=max_tokens,
                           stream=True, on_delta=tracker.feed)
            if not (got or "").strip():
                # 少数 OpenAI 兼容服务不实现 SSE：退回一次性返回，别让一次正常生成变成失败
                tracker.emit("该模型不支持流式进度，改为一次性返回…")
                got = llm.chat(messages, system=SYSTEM, temperature=0.2,
                               max_tokens=max_tokens)
        else:
            got = llm.chat(messages, system=SYSTEM, temperature=0.2, max_tokens=max_tokens)
        if not (got or "").strip():
            raise llm.LLMError(_empty_hint())
        raw += got
        data = _parse_lenient(raw)
        if data is not None:
            code = _normalize(data, plan)
            if tracker:
                tracker.done(code)
            return code
        # 只有「撞上限被截断」才值得续写；模型自己吐了个坏 JSON 就别硬续
        if llm.last_finish_reason() != "length":
            break
        # 截断在转义符中间时先删掉半截反斜杠，避免拼接后转义错乱
        if raw.endswith("\\"):
            raw = raw[:-1]
        if tracker:
            tracker.emit("输出被长度上限截断，正在续写剩余脚本…")
        messages = messages[:1] + [
            {"role": "assistant", "content": raw},
            {"role": "user", "content": CONTINUE_MSG},
        ]

    raise llm.LLMError("代码输出连续被长度上限截断，仍不完整。"
                       "可以把设置里的「代码生成输出上限」调大，或先在方案里减少消融 / 基线数量再试。")


def _parse_lenient(text):
    """先按标准 JSON 抠；失败时抢救「被截断、但文件对象已经写完整」的情况。

    推理模型撞到输出上限时，main.py 往往已经写完了，只是尾部 notes 字段断在半截。
    这时把完整的文件对象捞出来就能直接用，不必整轮重来。
    """
    try:
        data = llm.extract_json(text)
        if isinstance(data, dict) and data.get("files"):
            return data
    except llm.LLMError:
        pass
    files = _complete_files(text)
    if files and any((f.get("path") or "") == "main.py" for f in files):
        return {"files": files, "entry": "main.py", "run_cmd": "python main.py"}
    return None


def _complete_files(text):
    """从半截 JSON 里摘出所有「字符串已闭合、能单独解析」的文件对象。"""
    i = text.find('"files"')
    if i < 0:
        return []
    j = text.find("[", i)
    if j < 0:
        return []
    objs, depth, in_str, esc, start = [], 0, False, False, None
    for k in range(j + 1, len(text)):
        ch = text[k]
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
            if depth == 0:
                start = k
            depth += 1
        elif ch == "}":
            if depth == 0:
                continue
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    obj = json.loads(text[start:k + 1])
                except Exception:
                    return []
                if (isinstance(obj, dict) and (obj.get("path") or "").strip()
                        and (obj.get("content") or "").strip()):
                    objs.append(obj)
                start = None
    return objs


def _normalize(data, plan):
    data = textfix.fix_tree(data or {})
    files = []
    for f in (data.get("files") or []):
        if not isinstance(f, dict):
            continue
        path = (f.get("path") or "").strip().lstrip("/")
        content = f.get("content") or ""
        if not path or ".." in path:
            continue
        files.append({"path": path, "content": content if content.endswith("\n") else content + "\n"})

    if not any(f["path"] == "main.py" for f in files):
        raise llm.LLMError("生成的代码缺少 main.py 入口")

    # 兜底补 requirements.txt
    if not any(f["path"] == "requirements.txt" for f in files):
        files.append({"path": "requirements.txt", "content": "torch\nnumpy\n"})

    # 兜底补 run.sh（由 ssh_runner 生成，这里只保证路径约定）
    return {
        "files": files,
        "entry": data.get("entry") or "main.py",
        "run_cmd": data.get("run_cmd") or "python main.py",
        "requirements": data.get("requirements", ""),
        "notes": data.get("notes", ""),
    }


def fallback_code(plan):
    """LLM 不可用时的演示兜底：一个能跑、会输出指标的占位实验。"""
    metrics = [m["name"] for m in plan.get("metrics", [])] or ["loss"]
    m0 = metrics[0]
    code = f'''"""自动生成的占位实验（LLM 未配置时的降级方案）
指标：{", ".join(metrics)}
"""
import os, sys, random, math, traceback

SMOKE = os.environ.get("REKIT_SMOKE") == "1"
random.seed(42)
STEPS = 2 if SMOKE else int(os.environ.get("STEPS", 30))
SCALE = os.environ.get("SCALE", "small")
OUTPUT_DIR = os.environ.get("REKIT_SMOKE_OUTPUT", "smoke") if SMOKE else "outputs"


def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    print("[stage] 初始化", flush=True)
    print(f"[init] scale={{SCALE}} steps={{STEPS}} smoke={{SMOKE}}", flush=True)

    print("[stage] 训练", flush=True)
    best = 0.0
    for step in range(1, STEPS + 1):
        cur = 1.0 / math.sqrt(step) + random.uniform(-0.02, 0.02)
        cur = max(cur, 0.0)
        print(f"@@METRIC name={m0} value={{cur:.6f}} step={{step}}", flush=True)
        if cur > best:
            best = cur
        if step % 10 == 0:
            print(f"[progress] step {{step}}/{{STEPS}}", flush=True)

    print("[stage] 汇总", flush=True)
    print(f"[result] best_{m0}={{best:.6f}}", flush=True)
    print("=== 结果汇总 ===", flush=True)
    print(f"best_{m0}: {{best:.6f}}", flush=True)
    if SMOKE:
        print("@@SMOKE_OK", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
'''
    return {
        "files": [
            {"path": "main.py", "content": code},
            {"path": "requirements.txt", "content": "# 无第三方依赖\n"},
        ],
        "entry": "main.py",
        "run_cmd": "python main.py",
        "requirements": "无",
        "notes": "LLM 未配置，这是占位实验代码，仅用于验证「跑通 → 监控 → 总结」链路。",
        "fallback": True,
    }
