"""执行后端分派：一次运行落在「SSH 主机」还是「本机」，按 hosts.kind 决定。

上层（部署、监控、巡检、终端信息）只调这里的 `connect()`，
不关心底下是 paramiko 还是本地 subprocess。两个后端暴露同一套接口：
`exec_command(cmd, timeout)` + `open_sftp()` + `close()`。
"""
import os

from core import db
from core.execution import local_runner, ssh_runner


def is_local(host):
    return db.is_local_host(host)


def connect(host, timeout=20):
    """取一个可用的连接（SSH 走缓存池，本机每次新建，成本可忽略）。"""
    if is_local(host):
        return local_runner.connect(host)
    return ssh_runner.get_cached_client(host, timeout=timeout)


def connect_fresh(host, timeout=20, retries=3):
    """不复用缓存的新连接：部署这种一次性长流程用它，避免拿到半死的连接。"""
    if is_local(host):
        return local_runner.connect(host)
    return ssh_runner.connect_with_retry(host, timeout=timeout, retries=retries)


def drop(host):
    if is_local(host):
        return
    ssh_runner.drop_cached_client(host)


def copy_file(sftp, src, dst, emit=None):
    """把本地代码送到执行目录：SSH 走断点续传，本机直接复制。"""
    if getattr(sftp, "is_local", False):
        size = local_runner.copy_file(src, dst)
        if emit:
            emit(f"复制 {os.path.basename(dst)} ({size} B)")
        return
    ssh_runner.upload_file(sftp, src, dst, emit=emit)


def test_connection(host):
    if is_local(host):
        return local_runner.test_connection(host)
    return ssh_runner.test_connection(host)
