"""可选 Linux 本机准入：只管理参与 task/sub 的所有者生命周期，不是资源沙箱。"""
from __future__ import annotations

import errno
import json
import os
import re
import stat
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path


def default_home():
    # 未启用时不导入依赖 fcntl 的 Linux 服务模块，不改变其他平台原生入口。
    from .service import default_home as service_home
    return service_home()


class ResourceDenied(Exception):
    def __init__(self, code, message, evidence):
        super().__init__(message)
        self.code = code
        self.evidence = evidence


def measure_resources():
    """缺失测量保持未知；不查询认证、账号或外部服务。"""
    memory = None
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            match = re.fullmatch(r'MemAvailable:\s+(\d+) kB', line)
            if match:
                memory = int(match[1]) / 1024
                break
    except OSError:
        pass
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = None
    cpus = os.cpu_count()
    return {'measured_at': time.time(), 'available_memory_mb': memory,
            'load_per_cpu': load / cpus if load is not None and cpus else None}


def _open(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        os.close(fd)
        raise ValueError('资源锁必须是当前用户的普通文件')
    return fd


def _lock(fd):
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    return True


def _acquire(policy):
    evidence = {'status': 'checking', 'limits': policy.resource_limits()}
    if not sys.platform.startswith('linux'):
        raise ResourceDenied('resource_unavailable', '本机资源准入目前只支持 Linux；未启动任务', evidence)
    root = default_home() / 'admission'
    gate = lease = None
    lease_path = None
    try:
        if any(path.is_symlink() for path in (root, *root.parents)):
            raise ValueError('资源状态路径不能包含符号链接')
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = root.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('资源状态目录须归当前用户所有且不可被其他用户写入')
        gate = _open(root / 'gate.lock')
        if not _lock(gate):
            raise ResourceDenied('resource_busy', '另一个准入检查正在进行；未排队或启动任务', evidence)
        evidence.update(measure_resources())
        for field, limit, code, comparison in (
            ('available_memory_mb', policy.min_available_memory_mb, 'memory_pressure', lambda x, y: x < y),
            ('load_per_cpu', policy.max_load_per_cpu, 'load_pressure', lambda x, y: x > y),
        ):
            if limit is not None:
                value = evidence[field]
                if value is None:
                    raise ResourceDenied('resource_unavailable', '无法测量已要求的资源指标；未启动任务', evidence)
                if comparison(value, limit):
                    raise ResourceDenied(code, '本机资源未满足执行策略；请释放资源或明确调整策略，未启动任务', evidence)
        limits = [policy.max_concurrent_tasks] if policy.max_concurrent_tasks is not None else []
        active = 0
        records = list(root.glob('*.lease'))
        if len(records) > 512:
            raise ValueError('资源登记超过单次检查预算；请检查自有状态目录')
        for path in records:
            if not re.fullmatch(r'[0-9a-f]{32}\.lease', path.name):
                raise ValueError('资源目录包含未知登记；不会删除或接管')
            fd = _open(path)
            try:
                if _lock(fd):
                    path.unlink(missing_ok=True)  # 仅回收本模块命名空间内已不持锁的登记。
                    continue
                data = json.loads(os.read(fd, 1025))
                limit = data['max_concurrent_tasks']
                if limit is not None and (type(limit) is not int or not 1 <= limit <= 64):
                    raise ValueError('活动资源登记限制无效')
                if limit is not None:
                    limits.append(limit)
                active += 1
            finally:
                os.close(fd)
        effective = min(limits) if limits else None
        evidence.update(active_tasks_before=active, effective_max_concurrent_tasks=effective)
        if effective is not None and active >= effective:
            raise ResourceDenied('concurrency_limit', '参与准入的本机任务已达并发上限；未排队、启动或重放', evidence)
        lease_path = root / (uuid.uuid4().hex + '.lease')
        lease = _open(lease_path)
        if not _lock(lease):
            raise ValueError('无法持有本次资源登记')
        os.write(lease, json.dumps({'max_concurrent_tasks': policy.max_concurrent_tasks}).encode())
        evidence['status'] = 'admitted'
        result = (lease, lease_path, evidence)
        lease = lease_path = None
        return result
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ResourceDenied('resource_unavailable', '资源准入不可用：' + str(exc), evidence) from exc
    finally:
        if lease is not None:
            os.close(lease)
        if lease_path is not None:
            lease_path.unlink(missing_ok=True)
        if gate is not None:
            os.close(gate)


@contextmanager
def resource_admission(policy):
    if not policy.resources_enabled:
        yield None
        return
    fd, path, evidence = _acquire(policy)
    try:
        yield evidence
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)


def run_admitted(policy, execute):
    """只将申请阶段的拒绝标为未执行；回调开始后的异常原样传播，不重放。"""
    stack = ExitStack()
    try:
        admission = stack.enter_context(resource_admission(policy))
    except ResourceDenied as exc:
        error = {'code': exc.code, 'message': str(exc)}
        return ({'status': 'error', 'executed': False, 'error': error,
                 'resource_admission': {**exc.evidence, 'status': 'denied'}}, 2, '')
    with stack:
        result, code, diagnostic = execute()
        if admission is not None:
            result = {**result, 'resource_admission': admission}
        return result, code, diagnostic
