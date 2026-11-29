"""Just enough of the Docker Engine API, spoken over its local socket (no extra packages)."""

from __future__ import annotations

import http.client
import json
import os
import socket
import urllib.parse

DOCKER_SOCK = os.environ.get("STAMPEDE_DOCKER_SOCK", "/var/run/docker.sock")


class DockerError(Exception):
    pass


class _UnixConn(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def _call(method: str, path: str, timeout: float = 15.0):
    try:
        conn = _UnixConn(DOCKER_SOCK, timeout)
        conn.request(method, path, headers={"Host": "docker"})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
    except (OSError, http.client.HTTPException) as e:
        raise DockerError(f"can't reach Docker: {e}") from None
    if resp.status >= 400:
        try:
            msg = json.loads(body).get("message", "")
        except ValueError:
            msg = body[:200].decode(errors="replace")
        raise DockerError(msg or f"HTTP {resp.status}")
    if not body:
        return None
    return json.loads(body)


def _q(name: str) -> str:
    return urllib.parse.quote(name, safe="")


def list_containers() -> list[dict]:
    out = []
    for c in _call("GET", "/containers/json?all=1") or []:
        names = [n.lstrip("/") for n in c.get("Names") or []]
        ports = []
        for p in c.get("Ports") or []:
            if p.get("PublicPort"):
                ports.append(f"{p['PublicPort']}→{p['PrivatePort']}/{p.get('Type', 'tcp')}")
        out.append({
            "name": names[0] if names else c.get("Id", "")[:12],
            "id": c.get("Id", "")[:12],
            "image": c.get("Image", ""),
            "state": c.get("State", ""),
            "status": c.get("Status", ""),
            "ports": sorted(set(ports)),
            "created": c.get("Created", 0),
        })
    return sorted(out, key=lambda c: c["name"])


def inspect(name: str) -> dict:
    d = _call("GET", f"/containers/{_q(name)}/json")
    st = d.get("State") or {}
    health = (st.get("Health") or {}).get("Status")
    return {
        "name": d.get("Name", "").lstrip("/"),
        "state": st.get("Status", "unknown"),
        "started_at": st.get("StartedAt"),
        "restart_count": d.get("RestartCount", 0),
        "health": health,
        "image": (d.get("Config") or {}).get("Image", ""),
        "oom_killed": bool(st.get("OOMKilled")),
        "exit_code": st.get("ExitCode"),
    }


def memory_usage(name: str) -> int | None:
    """Bytes of RAM the container uses right now (page cache left out, like `docker stats`).

    Raspberry Pi kernels often ship with the memory cgroup switched off, and then Docker
    reports nothing. In that case the container's processes are added up instead.
    """
    try:
        s = _call("GET", f"/containers/{_q(name)}/stats?stream=false&one-shot=true", timeout=5)
    except DockerError:
        return None
    m = (s or {}).get("memory_stats") or {}
    usage = m.get("usage")
    if usage:
        stats = m.get("stats") or {}
        cache = stats.get("inactive_file", stats.get("total_inactive_file", 0))
        return max(0, usage - cache)
    return _memory_from_processes(name)


def _pss_kb(pid: str) -> int:
    """Proportional memory of one process: shared pages are split between their users,
    so many Apache workers don't get counted many times over."""
    try:
        with open(f"/proc/{pid}/smaps_rollup") as f:
            for line in f:
                if line.startswith("Pss:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def _memory_from_processes(name: str) -> int | None:
    try:
        top = _call("GET", f"/containers/{_q(name)}/top", timeout=5) or {}
    except DockerError:
        return None
    titles = top.get("Titles") or []
    if "PID" not in titles:
        return None
    col = titles.index("PID")
    pids = [row[col] for row in top.get("Processes") or [] if len(row) > col]
    if not pids:
        return None
    return sum(_pss_kb(p) for p in pids) * 1024


def action(name: str, what: str) -> None:
    if what not in ("start", "stop", "restart"):
        raise DockerError(f"unknown action {what}")
    _call("POST", f"/containers/{_q(name)}/{what}", timeout=60)
