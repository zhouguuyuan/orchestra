"""Optional local Linux admission manages participating task/sub owner lifetimes, not a resource sandbox."""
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
    # Disabled mode imports no fcntl-dependent Linux service module and leaves other native platforms unchanged.
    from .service import default_home as service_home
    return service_home()


class ResourceDenied(Exception):
    def __init__(self, code, message, evidence):
        super().__init__(message)
        self.code = code
        self.evidence = evidence


def measure_resources():
    """Missing resource measurements remain unknown; no authentication/account/external-service queries."""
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
        raise ValueError('Resource lock must be a current-user regular file')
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
        raise ResourceDenied('resource_unavailable', 'Local resource admission currently requires Linux; task not started', evidence)
    root = default_home() / 'admission'
    gate = lease = None
    lease_path = None
    try:
        if any(path.is_symlink() for path in (root, *root.parents)):
            raise ValueError('Resource state paths must not contain symbolic links')
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = root.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Resource state directory must be current-user-owned and not writable by other users')
        gate = _open(root / 'gate.lock')
        if not _lock(gate):
            raise ResourceDenied('resource_busy', 'Another admission check is active; no queue or task start', evidence)
        evidence.update(measure_resources())
        for field, limit, code, comparison in (
            ('available_memory_mb', policy.min_available_memory_mb, 'memory_pressure', lambda x, y: x < y),
            ('load_per_cpu', policy.max_load_per_cpu, 'load_pressure', lambda x, y: x > y),
        ):
            if limit is not None:
                value = evidence[field]
                if value is None:
                    raise ResourceDenied('resource_unavailable', 'Required resource metrics cannot be measured; task not started', evidence)
                if comparison(value, limit):
                    raise ResourceDenied(code, 'Local resources violate execution policy; release resources or explicitly adjust policy, task not started', evidence)
        limits = [policy.max_concurrent_tasks] if policy.max_concurrent_tasks is not None else []
        active = 0
        records = list(root.glob('*.lease'))
        if len(records) > 512:
            raise ValueError('Resource registration exceeds one-check budget; inspect owned state')
        for path in records:
            if not re.fullmatch(r'[0-9a-f]{32}\.lease', path.name):
                raise ValueError('Resource directory contains unknown registration; no deletion or takeover')
            fd = _open(path)
            try:
                if _lock(fd):
                    path.unlink(missing_ok=True)  # Reclaim only unlocked records within this module’s namespace.
                    continue
                data = json.loads(os.read(fd, 1025))
                limit = data['max_concurrent_tasks']
                if limit is not None and (type(limit) is not int or not 1 <= limit <= 64):
                    raise ValueError('Invalid active resource-registration limits')
                if limit is not None:
                    limits.append(limit)
                active += 1
            finally:
                os.close(fd)
        effective = min(limits) if limits else None
        evidence.update(active_tasks_before=active, effective_max_concurrent_tasks=effective)
        if effective is not None and active >= effective:
            raise ResourceDenied('concurrency_limit', 'Participating local tasks reached concurrency limit; no queue, start or replay', evidence)
        lease_path = root / (uuid.uuid4().hex + '.lease')
        lease = _open(lease_path)
        if not _lock(lease):
            raise ValueError('Cannot retain this resource registration')
        os.write(lease, json.dumps({'max_concurrent_tasks': policy.max_concurrent_tasks}).encode())
        evidence['status'] = 'admitted'
        result = (lease, lease_path, evidence)
        lease = lease_path = None
        return result
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ResourceDenied('resource_unavailable', 'Resource admission unavailable:' + str(exc), evidence) from exc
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
    """Only admission-phase denials mean not executed; propagate post-callback errors without replay."""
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
