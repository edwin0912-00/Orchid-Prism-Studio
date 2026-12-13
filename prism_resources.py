"""Read-only, exact-process resource samples for local Prism sessions."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import math
import os
import re
import subprocess
import time


_PS_ROW = re.compile(
    r'^\s*(\d+)\s+(\d+)\s+([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d{1,2}\s+'
    r'\d{2}:\d{2}:\d{2}\s+\d{4})\s+([0-9]+(?:\.[0-9]+)?)\s+(\d+)\s*$'
)


def parse_ps(output: str, *, max_rows: int = 4096) -> list[dict]:
    if type(output) is not str or type(max_rows) is not int or not 1 <= max_rows <= 8192:
        raise ValueError('invalid process snapshot')
    lines = output.splitlines()
    if len(lines) > max_rows or len(output) > 1024 * 1024:
        raise ValueError('process snapshot is too large')
    result = []
    for line in lines:
        match = _PS_ROW.fullmatch(line)
        if not match:
            continue
        try:
            started = datetime.strptime(match[3], '%a %b %d %H:%M:%S %Y').timestamp()
            cpu = float(match[4])
            pid, ppid, rss = int(match[1]), int(match[2]), int(match[5])
        except (OverflowError, ValueError):
            continue
        if pid <= 0 or ppid < 0 or not math.isfinite(cpu) or cpu < 0 or rss < 0:
            continue
        result.append({'pid': pid, 'ppid': ppid, 'started_at': int(started),
                       'cpu_percent': cpu, 'rss_kib': rss})
    return result


def read_ps() -> list[dict]:
    result = subprocess.run(
        ['ps', '-axo', 'pid=,ppid=,lstart=,%cpu=,rss='],
        capture_output=True, text=True, timeout=5, check=True,
        env={**os.environ, 'LC_ALL': 'C'})
    return parse_ps(result.stdout)


def sample_resources(handles: list[dict], ps_rows: list[dict], observed_at=None) -> dict[str, dict]:
    at = time.time() if observed_at is None else observed_at
    if type(at) not in (float, int) or not math.isfinite(at) or at <= 0:
        raise ValueError('invalid resource observation time')
    by_pid = {row['pid']: row for row in ps_rows if type(row.get('pid')) is int}
    children = defaultdict(list)
    for row in ps_rows:
        if type(row.get('ppid')) is int:
            children[row['ppid']].append(row)
    identities = defaultdict(int)
    for handle in handles:
        identity = handle.get('process_start_identity')
        if isinstance(identity, dict):
            identities[(identity.get('pid'), identity.get('started_at'))] += 1
    result = {}
    for handle in handles:
        session = handle.get('native_session_id')
        if type(session) is not str or not session:
            continue
        key = handle.get('session_key') or session
        if type(key) is not str or not key:
            continue
        item = {'scope': 'unknown', 'cpu_percent': None, 'rss_bytes': None,
                'observed_at': float(at)}
        runtime = handle.get('runtime')
        identity = handle.get('process_start_identity')
        if runtime == 'codex':
            item['scope'] = 'shared_process'
            item['reason'] = 'Codex App Server may serve multiple sessions'
        elif not isinstance(identity, dict):
            item['reason'] = 'exact process identity is unavailable'
        else:
            pid, started = identity.get('pid'), identity.get('started_at')
            if (type(pid) is not int or pid <= 0 or type(started) not in (int, float)
                    or not math.isfinite(started) or started <= 0):
                item['reason'] = 'exact process identity is invalid'
            elif identities[(pid, started)] != 1:
                item['scope'] = 'shared_process'
                item['reason'] = 'one process identity is linked to multiple sessions'
            else:
                root = by_pid.get(pid)
                expected = int(started / 1000) if started > 10**11 else int(started)
                if root is None or int(root['started_at']) != expected:
                    item['reason'] = 'PID or process start no longer matches'
                else:
                    seen = {pid}
                    pending = [pid]
                    while pending:
                        parent = pending.pop()
                        for child in children.get(parent, ()):
                            if child['pid'] not in seen:
                                seen.add(child['pid'])
                                pending.append(child['pid'])
                    members = [by_pid[number] for number in seen if number in by_pid]
                    item = {'scope': 'exact_process',
                            'cpu_percent': round(sum(row['cpu_percent'] for row in members), 1),
                            'rss_bytes': sum(row['rss_kib'] for row in members) * 1024,
                            'observed_at': float(at), 'process_count': len(members)}
        result[key] = item
    return result
