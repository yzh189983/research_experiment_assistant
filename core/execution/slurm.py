"""E6 Slurm 执行后端：把实验提交到集群队列。

设计边界（见第十八版 E6）：
- 不新增 `hosts.kind`：连接仍走 SSH，提交 / 查询 / 取消走命令；
- `scheduler` 是 host 级开关，默认 `none`，关掉即回到 SSH 直跑；
- `runs.pid` 语义变成外部 job id，`runs.external_json` 记 scheduler/job；
- 不同集群 sbatch 参数差异大：只做「配置化模板 + 默认值」，
  `hosts.slurm_json` 可覆盖 partition / time / gres / extra。
"""
import json
import posixpath
import shlex

from core.execution import ssh_runner

_JOB_STATES_ALIVE = {
    "PENDING", "CONFIGURING", "RUNNING", "COMPLETING", "SUSPENDED",
    "RESIZING", "REQUEUED", "REQUEUE_HOLD", "STAGE_OUT",
}
_JOB_STATES_OK = {"COMPLETED"}
_JOB_STATES_FAIL = {
    "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY", "OOM", "NODE_FAIL",
    "PREEMPTED", "BOOT_FAIL", "DEADLINE", "REVOKED", "SPECIAL_EXIT",
}


def is_slurm(host):
    return str((host or {}).get("scheduler") or "").lower() == "slurm"


def config_of(host):
    raw = (host or {}).get("slurm_json") or "{}"
    try:
        cfg = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "partition": str(cfg.get("partition") or "").strip(),
        "time": str(cfg.get("time") or "24:00:00").strip(),
        "gres": str(cfg.get("gres") or "").strip(),
        "extra": str(cfg.get("extra") or "").strip(),
        "sbatch": str(cfg.get("sbatch") or "sbatch").strip() or "sbatch",
    }


def _gpu_count(host):
    try:
        return max(0, int((host or {}).get("gpu") or 0))
    except (TypeError, ValueError):
        return 0


def sbatch_script(host, remote_dir, run_id, experiment_id, entry="main.py"):
    cfg = config_of(host)
    gres = cfg["gres"]
    if not gres and _gpu_count(host):
        gres = "gpu:%d" % _gpu_count(host)
    lines = [
        "#!/usr/bin/env bash",
        "#SBATCH --job-name=rekit-%s-%s" % (experiment_id, run_id),
        "#SBATCH --chdir=%s" % remote_dir,
        "#SBATCH --output=%s" % posixpath.join(remote_dir, "run.log"),
        "#SBATCH --error=%s" % posixpath.join(remote_dir, "run.log"),
        "#SBATCH --time=%s" % cfg["time"],
    ]
    if cfg["partition"]:
        lines.append("#SBATCH --partition=%s" % cfg["partition"])
    if gres:
        lines.append("#SBATCH --gres=%s" % gres)
    if cfg["extra"]:
        lines.append("#SBATCH %s" % cfg["extra"])
    lines += [
        "",
        "set -o pipefail",
        "cd %s" % shlex.quote(remote_dir),
        "echo \"[slurm] job ${SLURM_JOB_ID:-?} on $(hostname) at $(date '+%F %T')\"",
        "bash run.sh",
        "code=$?",
        "echo \"[slurm] exit_code=$code\"",
        "exit $code",
        "",
    ]
    return "\n".join(lines)


def write_job_file(sftp, remote_dir, host, run_id, experiment_id, entry="main.py"):
    path = posixpath.join(remote_dir, "job.sbatch")
    with sftp.open(path, "w") as f:
        f.write(sbatch_script(host, remote_dir, run_id, experiment_id, entry=entry))
    return path


def submit(client, host, remote_dir, run_id, experiment_id, entry="main.py"):
    """写 job.sbatch 并 `sbatch --parsable`，返回 job id。"""
    cfg = config_of(host)
    sftp = client.open_sftp()
    try:
        write_job_file(sftp, remote_dir, host, run_id, experiment_id, entry=entry)
    finally:
        try:
            sftp.close()
        except Exception:
            pass
    cmd = "cd %s && %s --parsable job.sbatch 2>&1" % (
        shlex.quote(remote_dir), shlex.quote(cfg["sbatch"]))
    rc, out, err = ssh_runner.run(client, cmd, timeout=60)
    text = (out or err or "").strip()
    if rc != 0:
        raise RuntimeError("sbatch 提交失败：%s" % text[:300])
    job_id = text.split(";")[0].strip().splitlines()[-1] if text else ""
    if not job_id or " " in job_id or "rror" in job_id:
        raise RuntimeError("sbatch 没有返回可用的 job id：%s" % text[:300])
    return job_id


def _sacct_state(client, job_id):
    cmd = ("sacct -j %s --format=State,ExitCode -n -P 2>/dev/null | head -1"
           % shlex.quote(str(job_id)))
    rc, out, _ = ssh_runner.run(client, cmd, timeout=20)
    text = (out or "").strip()
    if not text:
        return "", ""
    parts = text.split("|")
    state = parts[0].strip()
    exit_code = parts[1].strip() if len(parts) > 1 else ""
    return state, exit_code


def status(client, job_id, job_state=None):
    """查一次作业状态：返回 {state, alive, finished, exit_code}。"""
    job_id = str(job_id or "").strip()
    if not job_id:
        return {"state": "unknown", "alive": True, "finished": False, "exit_code": ""}
    rc, out, _ = ssh_runner.run(
        client, "squeue -h -j %s -o %%T 2>/dev/null" % shlex.quote(job_id),
        timeout=15)
    text = (out or "").strip().splitlines()
    state = (text[0].strip() if text else "") or str(job_state or "")
    if state:
        up = state.upper()
        if up in _JOB_STATES_ALIVE or up.startswith("RUNNING") or up.startswith("PENDING"):
            return {"state": state, "alive": True, "finished": False, "exit_code": ""}
        if up in _JOB_STATES_OK:
            return {"state": state, "alive": False, "finished": True, "exit_code": "0"}
        if up in _JOB_STATES_FAIL or any(up.startswith(x) for x in _JOB_STATES_FAIL):
            return {"state": state, "alive": False, "finished": True,
                    "exit_code": _exit_of(state, "")}
    # squeue 没有记录：查 sacct 要终态与退出码
    sacct_state, sacct_code = _sacct_state(client, job_id)
    up = sacct_state.upper()
    if up:
        if up in _JOB_STATES_OK or up.startswith("COMPLETED"):
            return {"state": sacct_state, "alive": False, "finished": True, "exit_code": "0"}
        if up in _JOB_STATES_FAIL or up in _JOB_STATES_ALIVE or up.startswith("CANCELLED"):
            return {"state": sacct_state, "alive": False, "finished": True,
                    "exit_code": _exit_of(sacct_state, sacct_code)}
    # 刚提交或调度器信息暂不可见：先按存活处理，超时由监控兜底
    return {"state": state or "unknown", "alive": True, "finished": False,
            "exit_code": ""}


def _exit_of(state, exit_code):
    up = str(state or "").upper()
    if up.startswith("COMPLETED"):
        return "0"
    code = str(exit_code or "").split(":")[0].strip()
    if code.isdigit() and int(code) > 0:
        return code
    return "1"


def cancel(client, job_id):
    job_id = str(job_id or "").strip()
    if not job_id:
        return False, "没有可取消的 job id"
    rc, out, err = ssh_runner.run(
        client, "scancel %s 2>&1" % shlex.quote(job_id), timeout=20)
    text = (out or err or "").strip()
    if rc != 0:
        return False, text[:200]
    return True, text[:200] or "已提交取消请求"


def job_id_of(run):
    """从 runs.pid / external_json 取 Slurm job id。"""
    run = run or {}
    pid = str(run.get("pid") or "").strip()
    if pid:
        return pid.split(";")[0]
    try:
        meta = json.loads(run.get("external_json") or "{}")
    except Exception:
        meta = {}
    return str(meta.get("job_id") or "").strip()
