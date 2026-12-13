"""M1/M2：数据根可配置与路径换算。

默认根与环境变量优先级要在子进程里验证——config 的常量是模块加载时算好的。
"""
import os
import subprocess
import sys

import config


def _run(code, env_extra=None):
    env = dict(os.environ)
    env.pop("REKIT_DATA_DIR", None)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=config.BASE_DIR)


def test_default_root_is_repo_data():
    out = _run("import config; print(config.DATA_DIR); print(config.DATA_ROOT_SOURCE)")
    lines = out.stdout.strip().splitlines()
    assert lines[0] == os.path.join(config.BASE_DIR, "data")
    assert lines[1] == "默认目录"


def test_env_root_wins(tmp_path):
    root = str(tmp_path / "rk-data")
    out = _run("import config; print(config.DATA_DIR)", {"REKIT_DATA_DIR": root})
    assert out.stdout.strip() == root


def test_env_root_affects_derived_paths(tmp_path):
    root = str(tmp_path / "rk-data")
    code = ("import config; print(config.DB_PATH); print(config.WORKSPACE_DIR); "
            "print(config.SECRET_KEY_FILE)")
    out = _run(code, {"REKIT_DATA_DIR": root})
    db_path, ws, key = out.stdout.strip().splitlines()
    assert db_path == os.path.join(root, "app.db")
    assert ws == os.path.join(root, "workspace")
    assert key == os.path.join(root, "secret.key")


def test_to_storage_path_relativizes_only_data_root():
    assert config.to_storage_path(os.path.join(config.DATA_DIR, "local-runs", "u1", "e1")) == "local-runs/u1/e1"
    # 远端主机路径不在数据根下，必须原样保留
    assert config.to_storage_path("/root/rk/exp_1") == "/root/rk/exp_1"
    assert config.to_storage_path("") == ""


def test_resolve_path_handles_legacy_absolute():
    old = "/Users/someone/old-project/data/local-runs/u1/e1"
    assert config.resolve_path(old) == os.path.join(config.DATA_DIR, "local-runs", "u1", "e1")
    assert config.resolve_path("local-runs/u1/e1") == os.path.join(config.DATA_DIR, "local-runs", "u1", "e1")
    assert config.resolve_path("/root/rk/exp_1") == "/root/rk/exp_1"
    assert config.resolve_path("") == ""
