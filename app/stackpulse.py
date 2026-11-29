#!/usr/bin/env python3
# StackPulse - resources and disk usage per Docker Compose stack, across hosts
# Copyright (C) 2026 HexLions
# SPDX-License-Identifier: AGPL-3.0-only
"""Small web service that shows CPU, memory, network, disk I/O and disk space
used by each Docker Compose stack, for one or more Docker hosts.

Every host runs its own StackPulse (local Docker API through a read-only socket
proxy). One instance can list the others in PEERS, or find them on its own by
scanning the subnets in DISCOVER, and show all hosts in one page: peers exchange
only aggregated metadata, never container environments or files.
Standard library only.
"""

import collections
import concurrent.futures
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

__version__ = "0.2.1"


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


LABEL = "com.docker.compose.project"
DOCKER_HOST = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
NODE_NAME = os.environ.get("NODE_NAME", "").strip()
PEERS = os.environ.get("PEERS", "")
REFRESH_INTERVAL = _env_int("REFRESH_INTERVAL", 300)      # disk scan
STATS_INTERVAL = max(_env_int("STATS_INTERVAL", 15), 5)   # live resources
HISTORY_MINUTES = _env_int("HISTORY_MINUTES", 60)
MIN_MANUAL_REFRESH = _env_int("MIN_MANUAL_REFRESH", 30)
STATS_WORKERS = max(_env_int("STATS_WORKERS", 8), 1)
PEER_TIMEOUT = _env_int("PEER_TIMEOUT", 10)
DISCOVER = os.environ.get("DISCOVER", "")
DISCOVER_PORT = _env_int("DISCOVER_PORT", 8095)
DISCOVER_INTERVAL = max(_env_int("DISCOVER_INTERVAL", 300), 30)
DISCOVER_TIMEOUT = max(_env_int("DISCOVER_TIMEOUT", 2), 1)
DISCOVER_MAX_HOSTS = 4096
HOSTFS = os.environ.get("HOSTFS", "/hostfs")
LISTEN = os.environ.get("LISTEN", "0.0.0.0")
PORT = _env_int("PORT", 8080)
API_TIMEOUT = _env_int("DOCKER_API_TIMEOUT", 300)
# Host paths never measured: pseudo filesystems, sockets, single config files.
SKIP_BIND = re.compile(
    r"^/(proc|sys|dev|run|var/run)(/|$)|^/etc/(localtime|timezone|hostname|hosts|resolv\.conf)$|\.sock$"
)
STATIC_DIR = Path(__file__).with_name("static")

log = logging.getLogger("stackpulse")


# --------------------------------------------------------------------------- HTTP clients

class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _get_json(conn, path, what):
    try:
        conn.request("GET", path, headers={"Host": "stackpulse", "Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"{what} {path} returned HTTP {resp.status}: {body[:200]!r}")
        return json.loads(body)
    finally:
        conn.close()


def docker_get(path, host=DOCKER_HOST, timeout=API_TIMEOUT):
    """GET a Docker Engine API path and return decoded JSON."""
    url = urlparse(host)
    if url.scheme == "unix":
        conn = _UnixHTTPConnection(url.path, timeout)
    elif url.scheme in ("tcp", "http"):
        conn = http.client.HTTPConnection(url.hostname, url.port or 2375, timeout=timeout)
    else:
        raise ValueError(f"Unsupported DOCKER_HOST scheme: {host}")
    return _get_json(conn, path, "Docker API")


def http_get_json(base_url, path, timeout=PEER_TIMEOUT):
    """GET JSON from another StackPulse instance."""
    url = urlparse(base_url)
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = cls(url.hostname, url.port, timeout=timeout)
    return _get_json(conn, url.path.rstrip("/") + path, "Peer")


def parse_peers(value):
    """'vm200=http://10.0.0.2:8095, http://nas:8095' -> [(name, url), ...]."""
    peers = []
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, url = item.partition("=")
        if not sep or "://" in name:
            name, url = "", item
        url = url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"PEERS entry must be an http(s) URL: {item!r}")
        peers.append((name.strip() or urlparse(url).hostname, url))
    return peers


def parse_networks(value):
    """'192.168.1.0/24, 10.0.0.5' -> [IPv4Network, ...], at most DISCOVER_MAX_HOSTS addresses."""
    nets = []
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            raise ValueError(f"DISCOVER entry must be an IPv4 address or subnet: {item!r}") from exc
        if net.version != 4:
            raise ValueError(f"DISCOVER supports IPv4 only: {item!r}")
        nets.append(net)
    total = sum(net.num_addresses for net in nets)
    if total > DISCOVER_MAX_HOSTS:
        raise ValueError(f"DISCOVER covers {total} addresses, the limit is {DISCOVER_MAX_HOSTS} (a /20)")
    return nets


def network_hosts(nets):
    """Addresses to probe: usable hosts of each subnet, without duplicates."""
    seen = set()
    for net in nets:
        for ip in (net.hosts() if net.num_addresses > 2 else net):
            if ip not in seen:
                seen.add(ip)
                yield ip


# --------------------------------------------------------------------------- disk sizes

def dir_size(path):
    """Apparent size in bytes of a file or directory tree (like `du -sbx`).

    Stays on one filesystem, does not follow symlinks, counts hard links once.
    Unreadable entries are skipped.
    """
    try:
        root = os.lstat(path)
    except OSError:
        return None
    if not os.path.isdir(path):
        return root.st_size
    total, seen, stack = 0, set(), [path]
    while stack:
        current = stack.pop()
        try:
            entries = os.scandir(current)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_dev != root.st_dev:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                    continue
                if st.st_nlink > 1:
                    key = (st.st_dev, st.st_ino)
                    if key in seen:
                        continue
                    seen.add(key)
                total += st.st_size
    return total


def _image_label(img):
    for tag in img.get("RepoTags") or []:
        if tag and tag != "<none>:<none>":
            return tag
    for digest in img.get("RepoDigests") or []:
        if digest and not digest.startswith("<none>"):
            return digest.split("@")[0] + "@" + digest.split("@")[-1][:19]
    return img.get("Id", "")[:19]


def _volume_size(vol):
    size = ((vol or {}).get("UsageData") or {}).get("Size", -1)
    return size if isinstance(size, int) and size >= 0 else None


def _container_name(container):
    return (container.get("Names") or ["?"])[0].lstrip("/")


def _stack_name(container):
    project = (container.get("Labels") or {}).get(LABEL)
    return project or "(standalone) " + _container_name(container)


def _sum(values):
    return sum(v for v in values if v)


def aggregate(df, info=None, bind_size=None, hostfs_stat=None):
    """Turn a /system/df payload into the per-stack disk report.

    bind_size: callable(host_path) -> bytes|None, or None to skip bind mounts.
    hostfs_stat: os.statvfs_result of the host root, or None.
    """
    images = {i.get("Id"): i for i in df.get("Images") or []}
    volumes = {v.get("Name"): v for v in df.get("Volumes") or []}
    stacks = {}

    for c in df.get("Containers") or []:
        name = _stack_name(c)
        s = stacks.setdefault(name, {
            "name": name, "standalone": name.startswith("(standalone)"),
            "containers": [], "images": {}, "volumes": {}, "binds": {}, "writable": 0,
        })
        writable = max(c.get("SizeRw") or 0, 0)
        s["containers"].append({"name": _container_name(c), "state": c.get("State", "unknown"),
                                "writable": writable})
        s["writable"] += writable

        img = images.get(c.get("ImageID"))
        if img is not None:
            s["images"][img["Id"]] = {"name": _image_label(img), "size": max(img.get("Size") or 0, 0)}
        elif c.get("ImageID"):
            s["images"][c["ImageID"]] = {"name": c.get("Image", c["ImageID"][:19]), "size": None}

        for m in c.get("Mounts") or []:
            kind = m.get("Type")
            if kind == "volume" and m.get("Name"):
                s["volumes"][m["Name"]] = _volume_size(volumes.get(m["Name"]))
            elif kind == "bind" and bind_size is not None:
                src = m.get("Source") or ""
                if src and src != "/" and not SKIP_BIND.search(src) and src not in s["binds"]:
                    s["binds"][src] = bind_size(src)

    rows = []
    for s in stacks.values():
        image_bytes = _sum(i["size"] for i in s["images"].values())
        volume_bytes = _sum(s["volumes"].values())
        bind_bytes = _sum(s["binds"].values())
        rows.append({
            "name": s["name"],
            "standalone": s["standalone"],
            "containers": sorted(s["containers"], key=lambda x: x["name"]),
            "running": sum(1 for x in s["containers"] if x["state"] == "running"),
            "image_bytes": image_bytes,
            "writable_bytes": s["writable"],
            "volume_bytes": volume_bytes,
            "bind_bytes": bind_bytes,
            "total_bytes": image_bytes + s["writable"] + volume_bytes + bind_bytes,
            "images": sorted(s["images"].values(), key=lambda x: -(x["size"] or 0)),
            "volumes": sorted(({"name": k, "size": v} for k, v in s["volumes"].items()),
                              key=lambda x: -(x["size"] or 0)),
            "binds": sorted(({"path": k, "size": v} for k, v in s["binds"].items()),
                            key=lambda x: -(x["size"] or 0)),
        })
    rows.sort(key=lambda r: -r["total_bytes"])

    unused_images = sorted(
        ({"name": _image_label(i), "id": i.get("Id", "")[:19], "size": max(i.get("Size") or 0, 0),
          "created": i.get("Created")}
         for i in images.values() if (i.get("Containers") or 0) == 0),
        key=lambda x: -x["size"])
    orphan_volumes = sorted(
        ({"name": v.get("Name"), "size": _volume_size(v),
          "stack": (v.get("Labels") or {}).get(LABEL)}
         for v in volumes.values() if ((v.get("UsageData") or {}).get("RefCount", 1)) == 0),
        key=lambda x: -(x["size"] or 0))
    build_cache = df.get("BuildCache") or []

    summary = {
        "images_bytes": _sum(max(i.get("Size") or 0, 0) for i in images.values()),
        "images_count": len(images),
        "volumes_bytes": _sum(_volume_size(v) for v in volumes.values()),
        "volumes_count": len(volumes),
        "containers_count": len(df.get("Containers") or []),
        "writable_bytes": _sum(r["writable_bytes"] for r in rows),
        "build_cache_bytes": _sum(b.get("Size") for b in build_cache),
        "reclaimable_images_bytes": _sum(i["size"] for i in unused_images),
        "reclaimable_volumes_bytes": _sum(v["size"] for v in orphan_volumes),
        "reclaimable_build_cache_bytes": _sum(b.get("Size") for b in build_cache if not b.get("InUse")),
        "layers_size": df.get("LayersSize"),
    }

    host = None
    if hostfs_stat is not None:
        size = hostfs_stat.f_blocks * hostfs_stat.f_frsize
        free = hostfs_stat.f_bavail * hostfs_stat.f_frsize
        used = size - hostfs_stat.f_bfree * hostfs_stat.f_frsize
        host = {"size_bytes": size, "used_bytes": used, "free_bytes": free,
                "used_percent": round(100 * used / (used + free), 1) if used + free else None}

    return {
        "generated_at": int(time.time()),
        "host": host,
        "docker": docker_info(info),
        "bind_sizes": bind_size is not None,
        "summary": summary,
        "stacks": rows,
        "unused_images": unused_images,
        "orphan_volumes": orphan_volumes,
    }


def docker_info(info):
    if not info:
        return None
    driver_status = dict(info.get("DriverStatus") or [])
    return {
        "version": info.get("ServerVersion"),
        "storage_driver": info.get("Driver"),
        "containerd_store": str(driver_status.get("driver-type", "")).startswith("io.containerd.snapshotter"),
        "root_dir": info.get("DockerRootDir"),
        "hostname": info.get("Name"),
        "ncpu": info.get("NCPU"),
        "mem_total": info.get("MemTotal"),
        "os": info.get("OperatingSystem"),
    }


# --------------------------------------------------------------------------- live stats

METRICS = ("cpu", "mem", "rx", "tx", "read", "write")


def parse_stats(stats):
    """Raw counters from one /containers/{id}/stats sample (cgroup v1 and v2)."""
    cpu = stats.get("cpu_stats") or {}
    usage = cpu.get("cpu_usage") or {}
    mem = stats.get("memory_stats") or {}
    inner = mem.get("stats") or {}
    cache = inner.get("inactive_file", inner.get("total_inactive_file", 0)) or 0
    read = write = 0
    for e in (stats.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []:
        op = (e.get("op") or "").lower()
        if op == "read":
            read += e.get("value") or 0
        elif op == "write":
            write += e.get("value") or 0
    nets = (stats.get("networks") or {}).values()
    return {
        "cpu_total": usage.get("total_usage") or 0,
        "cpu_system": cpu.get("system_cpu_usage") or 0,
        "mem": max((mem.get("usage") or 0) - cache, 0),
        "mem_limit": mem.get("limit") or 0,
        "rx": sum(n.get("rx_bytes") or 0 for n in nets),
        "tx": sum(n.get("tx_bytes") or 0 for n in nets),
        "read": read,
        "write": write,
    }


def compute_rates(prev, cur, seconds):
    """CPU share of the whole host (%) and per-second rates between two samples.

    Counters that went backwards (container restarted) count as zero.
    """
    def delta(key):
        d = cur[key] - prev[key]
        return d if d > 0 else 0

    sys_delta = cur["cpu_system"] - prev["cpu_system"]
    cpu = 100.0 * delta("cpu_total") / sys_delta if sys_delta > 0 else 0.0
    seconds = seconds if seconds > 0 else 1
    return {
        "cpu": min(cpu, 100.0),
        "rx": delta("rx") / seconds,
        "tx": delta("tx") / seconds,
        "read": delta("read") / seconds,
        "write": delta("write") / seconds,
    }


class StatsSampler:
    """Samples running containers every STATS_INTERVAL and keeps a short history."""

    def __init__(self, host=DOCKER_HOST, interval=STATS_INTERVAL, history_minutes=HISTORY_MINUTES):
        self.host = host
        self.interval = interval
        self.points = max(int(history_minutes * 60 / interval), 2)
        self._prev = {}        # container id -> (time, raw counters)
        self._history = {}     # "host" or stack name -> deque of [t, cpu, mem, rx, tx, read, write]
        self._lock = threading.Lock()
        self.containers = {}   # container name -> live values
        self.stacks = {}       # stack name -> live values
        self.totals = None
        self.updated = 0.0
        self.error = None

    def _stats(self, container):
        try:
            raw = docker_get(f"/containers/{container['Id']}/stats?stream=false&one-shot=true",
                             host=self.host, timeout=30)
            return container, parse_stats(raw)
        except Exception as exc:  # a container may stop between list and stats
            log.debug("stats %s: %s", _container_name(container), exc)
            return container, None

    def sample(self, now=None):
        try:
            running = docker_get("/containers/json", host=self.host, timeout=30)
            with concurrent.futures.ThreadPoolExecutor(min(STATS_WORKERS, max(len(running), 1))) as pool:
                results = list(pool.map(self._stats, running))
        except Exception as exc:
            log.error("Stats sampling failed: %s", exc)
            with self._lock:
                self.error = str(exc)
            return False
        now = now or time.time()
        containers, stacks = {}, {}
        has_rates = False
        seen = set()
        for c, raw in results:
            if raw is None:
                continue
            seen.add(c["Id"])
            prev = self._prev.get(c["Id"])
            self._prev[c["Id"]] = (now, raw)
            rates = compute_rates(prev[1], raw, now - prev[0]) if prev else None
            has_rates = has_rates or rates is not None
            live = {"stack": _stack_name(c), "mem": raw["mem"], "mem_limit": raw["mem_limit"],
                    **(rates or dict.fromkeys(("cpu", "rx", "tx", "read", "write")))}
            containers[_container_name(c)] = live
            agg = stacks.setdefault(live["stack"], {**dict.fromkeys(METRICS, 0.0), "running": 0})
            agg["running"] += 1
            for k in METRICS:
                agg[k] += live[k] or 0
        for cid in set(self._prev) - seen:
            del self._prev[cid]

        totals = {k: _sum(s[k] for s in stacks.values()) for k in METRICS}
        totals["running"] = sum(s["running"] for s in stacks.values())
        with self._lock:
            self.containers, self.stacks, self.totals = containers, stacks, totals
            self.updated, self.error = now, None
            # the very first sample has no rates yet: keep it out of the charts
            if has_rates:
                self._push("host", now, totals)
                for name, s in stacks.items():
                    self._push(name, now, s)
            self._prune(now)
        return True

    def _push(self, key, now, values):
        ring = self._history.setdefault(key, collections.deque(maxlen=self.points))
        ring.append([int(now)] + [round(values[k], 2) if k == "cpu" else int(values[k]) for k in METRICS])

    def _prune(self, now):
        horizon = now - self.points * self.interval
        for key in [k for k, ring in self._history.items() if ring and ring[-1][0] < horizon]:
            del self._history[key]

    def history(self):
        with self._lock:
            return {key: {"t": [p[0] for p in ring],
                          **{m: [p[i + 1] for p in ring] for i, m in enumerate(METRICS)}}
                    for key, ring in self._history.items()}

    def snapshot(self):
        with self._lock:
            return {"containers": dict(self.containers), "stacks": dict(self.stacks),
                    "totals": self.totals, "updated": int(self.updated) or None, "error": self.error}

    def loop(self):
        while True:
            started = time.monotonic()
            self.sample()
            time.sleep(max(self.interval - (time.monotonic() - started), 1))


# --------------------------------------------------------------------------- local node

class DiskScanner:
    """Builds the disk report in the background and keeps the last good result."""

    def __init__(self, host=DOCKER_HOST, hostfs=HOSTFS):
        self.host = host
        self._lock = threading.Lock()
        self._refreshing = threading.Lock()
        self.report = None
        self.info = None
        self.error = None
        self.updated = 0.0
        self.duration = None
        self.hostfs = hostfs if os.path.isdir(hostfs) and os.listdir(hostfs) else None
        log.info("Bind-mount sizes %s (HOSTFS=%s)", "enabled" if self.hostfs else "disabled", hostfs)

    def _bind_size(self, src):
        return dir_size(os.path.join(self.hostfs, src.lstrip("/")))

    def refresh(self):
        if not self._refreshing.acquire(blocking=False):
            return False  # another scan is already running
        started = time.monotonic()
        try:
            try:
                info = docker_get("/info", host=self.host, timeout=30)
            except Exception as exc:  # /info is optional (the proxy may deny it)
                log.warning("Docker /info unavailable: %s", exc)
                info = None
            df = docker_get("/system/df", host=self.host)
            report = aggregate(
                df, info,
                bind_size=self._bind_size if self.hostfs else None,
                hostfs_stat=os.statvfs(self.hostfs) if self.hostfs else None,
            )
            with self._lock:
                self.report, self.info, self.error = report, info, None
                self.updated = time.time()
                self.duration = round(time.monotonic() - started, 2)
            log.info("Disk scan done in %.1fs (%d stacks)", self.duration, len(report["stacks"]))
            return True
        except Exception as exc:
            log.error("Disk scan failed: %s", exc)
            with self._lock:
                self.error = str(exc)
            return False
        finally:
            self._refreshing.release()

    @property
    def refreshing(self):
        return self._refreshing.locked()

    def loop(self):
        while True:
            self.refresh()
            time.sleep(REFRESH_INTERVAL)


def merge_node(name, disk, stats, history, disk_meta, stats_interval=STATS_INTERVAL):
    """Combine the disk report and live stats into the payload of one host."""
    report = disk or {}
    live_stacks = stats.get("stacks") or {}
    live_containers = stats.get("containers") or {}
    rows = {}
    for row in report.get("stacks") or []:
        rows[row["name"]] = dict(row)
    for sname, live in live_stacks.items():
        if sname not in rows:  # started after the last disk scan
            rows[sname] = {"name": sname, "standalone": sname.startswith("(standalone)"),
                           "containers": [], "running": live["running"], "total_bytes": None,
                           "image_bytes": None, "writable_bytes": None, "volume_bytes": None,
                           "bind_bytes": None, "images": [], "volumes": [], "binds": []}
    for row in rows.values():
        live = live_stacks.get(row["name"])
        row["live"] = {k: live[k] for k in METRICS} if live else None
        row["running"] = live["running"] if live else 0
        names = {c["name"] for c in row["containers"]}
        containers = []
        for c in row["containers"]:
            lc = live_containers.get(c["name"])
            containers.append({**c, "state": "running" if lc else c["state"], "live": lc})
        for cname, lc in live_containers.items():
            if lc["stack"] == row["name"] and cname not in names:
                containers.append({"name": cname, "state": "running", "writable": None, "live": lc})
        row["containers"] = sorted(containers, key=lambda x: x["name"])

    docker = report.get("docker") or {}
    totals = stats.get("totals")
    resources = None
    if totals:
        resources = {**{k: totals[k] for k in METRICS}, "running": totals["running"],
                     "ncpu": docker.get("ncpu"), "mem_total": docker.get("mem_total")}
    errors = [e for e in (disk_meta.get("error"), stats.get("error")) if e]
    return {
        "name": name,
        "version": __version__,
        "ok": not errors and (disk is not None or totals is not None),
        "error": "; ".join(errors) or None,
        "disk_updated": disk_meta.get("updated"),
        "disk_scan_seconds": disk_meta.get("duration"),
        "disk_refreshing": disk_meta.get("refreshing", False),
        "stats_updated": stats.get("updated"),
        "stats_interval": stats_interval,
        "docker": report.get("docker"),
        "host": report.get("host"),
        "resources": resources,
        "bind_sizes": report.get("bind_sizes", False),
        "summary": report.get("summary"),
        "stacks": sorted(rows.values(), key=lambda r: -((r["live"] or {}).get("mem") or 0)),
        "unused_images": report.get("unused_images") or [],
        "orphan_volumes": report.get("orphan_volumes") or [],
        "history": history,
    }


class LocalNode:
    def __init__(self):
        self.disk = DiskScanner()
        self.stats = StatsSampler()
        # Unique per process. The Docker engine ID is not enough to recognise ourselves:
        # VMs cloned from one template share it.
        self.instance = uuid.uuid4().hex

    @property
    def name(self):
        if NODE_NAME:
            return NODE_NAME
        info = self.disk.info or {}
        return info.get("Name") or "local"

    @property
    def id(self):
        """Docker engine ID: stable across restarts. The instance id if /info is denied."""
        return (self.disk.info or {}).get("ID") or self.instance

    @property
    def ids(self):
        """Every id this process may have answered with (before and after /info)."""
        return {self.id, self.instance}

    def start(self):
        threading.Thread(target=self.disk.loop, daemon=True, name="disk").start()
        threading.Thread(target=self.stats.loop, daemon=True, name="stats").start()

    def ping(self):
        return {"app": "stackpulse", "version": __version__, "id": self.id, "instance": self.instance,
                "name": self.name}

    def payload(self):
        meta = {"error": self.disk.error, "updated": int(self.disk.updated) or None,
                "duration": self.disk.duration, "refreshing": self.disk.refreshing}
        return {**merge_node(self.name, self.disk.report, self.stats.snapshot(), self.stats.history(), meta),
                "id": self.id, "instance": self.instance}


# --------------------------------------------------------------------------- peers

class PeerPoller:
    """Fetches /api/node from other StackPulse instances: the PEERS list plus discovered ones."""

    def __init__(self, peers, interval=STATS_INTERVAL):
        self.static = list(peers)
        self.discovered = {}   # "engine id|name" -> (name, url)
        self.interval = interval
        self._lock = threading.Lock()
        self.nodes = {name: self._placeholder(name, url) for name, url in peers}

    @staticmethod
    def _placeholder(name, url):
        return {"name": name, "url": url, "source": "peer", "reachable": None, "error": "not contacted yet"}

    @property
    def peers(self):
        with self._lock:
            return self.static + sorted(self.discovered.values())

    def add_discovered(self, node_id, name, url, reserved=(), instance=None):
        """Adds (or moves) a discovered instance. Returns its name, or None if already listed.

        node_id identifies the host across restarts (Docker engine ID plus host name, since
        cloned VMs share the engine ID); instance identifies the running process.
        """
        host = urlparse(url).hostname
        with self._lock:
            static_urls = {u for _, u in self.static}
            static_instances = {self.nodes.get(n, {}).get("instance") for n, _ in self.static} - {None}
            if url in static_urls or (instance and instance in static_instances):
                return None  # already in PEERS
            for other_id, (_, other_url) in list(self.discovered.items()):
                if other_url == url and other_id != node_id:
                    # same address, new id: the instance restarted, or its /info became available
                    self.discovered[node_id] = self.discovered.pop(other_id)
                    return None
            if node_id in self.discovered:
                old_name, old_url = self.discovered[node_id]
                if old_url != url:  # same Docker engine, new address (DHCP, restart)
                    log.info("Discovered host %s moved from %s to %s", old_name, old_url, url)
                    self.discovered[node_id] = (old_name, url)
                    self.nodes[old_name] = {**self.nodes.get(old_name, {}), "url": url}
                return None
            taken = set(reserved) | {n for n, _ in self.static} | {n for n, _ in self.discovered.values()}
            name = name or host
            if name in taken:
                name = f"{name} ({host})"
            self.discovered[node_id] = (name, url)
            self.nodes[name] = self._placeholder(name, url)
        log.info("Discovered StackPulse host %s at %s", name, url)
        return name

    def _fetch(self, peer):
        name, url = peer
        try:
            node = http_get_json(url, "/api/node")
            node.update({"name": name, "url": url, "source": "peer", "reachable": True,
                         "fetched_at": int(time.time())})
            with self._lock:
                if self.nodes.get(name, {}).get("reachable") is False:
                    log.info("Peer %s (%s) reachable again", name, url)
        except Exception as exc:
            with self._lock:
                old = self.nodes.get(name, {})
            if old.get("reachable") is not False:  # log state changes only
                log.warning("Peer %s (%s) unreachable: %s", name, url, exc)
            node = {**old, "name": name, "url": url, "source": "peer", "reachable": False,
                    "ok": False, "error": f"unreachable: {exc}"}
        with self._lock:
            self.nodes[name] = node

    def poll(self):
        peers = self.peers
        if not peers:
            return
        with concurrent.futures.ThreadPoolExecutor(min(len(peers), 8)) as pool:
            list(pool.map(self._fetch, peers))

    def snapshot(self):
        peers = self.peers
        with self._lock:
            return [self.nodes[name] for name, _ in peers if name in self.nodes]

    def loop(self):
        while True:
            self.poll()
            time.sleep(self.interval)


class Discoverer:
    """Finds other StackPulse instances by probing DISCOVER_PORT on every address of DISCOVER.

    A plain TCP scan: no broadcast or multicast, so it works from a container on a bridge network.
    """

    def __init__(self, nets, poller, local, port=DISCOVER_PORT, interval=DISCOVER_INTERVAL,
                 timeout=DISCOVER_TIMEOUT, workers=64):
        self.nets = nets
        self.poller = poller
        self.local = local       # LocalNode: its id and name are never added as peers
        self.port = port
        self.interval = interval
        self.timeout = timeout
        self.workers = workers

    def _probe(self, ip):
        url = f"http://{ip}:{self.port}"
        try:
            ping = http_get_json(url, "/api/ping", timeout=self.timeout)
        except Exception:
            return None
        if isinstance(ping, dict) and ping.get("app") == "stackpulse" and ping.get("id"):
            return ping, url
        return None

    def scan(self):
        """Probes every address once. Returns the names of hosts added by this scan."""
        started = time.monotonic()
        ips = list(network_hosts(self.nets))
        with concurrent.futures.ThreadPoolExecutor(min(self.workers, max(len(ips), 1))) as pool:
            found = [r for r in pool.map(self._probe, ips) if r]
        added = []
        for ping, url in found:
            instance = ping.get("instance")
            if instance == self.local.instance or (not instance and ping["id"] in self.local.ids):
                continue  # ourselves, reached through the host address (0.2.0 peers send no instance)
            name = str(ping.get("name") or "").strip()
            added_name = self.poller.add_discovered(f"{ping['id']}|{name}", name, url,
                                                    reserved={self.local.name}, instance=instance)
            if added_name:
                added.append(added_name)
        log.debug("Discovery: %d addresses, %d instances, %d new, %.1fs",
                  len(ips), len(found), len(added), time.monotonic() - started)
        return added

    def loop(self):
        while True:
            try:
                self.scan()
            except Exception as exc:
                log.error("Discovery failed: %s", exc)
            time.sleep(self.interval)


# --------------------------------------------------------------------------- HTTP server

def make_handler(node, poller):
    index = (STATIC_DIR / "index.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        server_version = f"StackPulse/{__version__}"

        def _send(self, status, body, ctype):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status, obj):
            self._send(status, json.dumps(obj, separators=(",", ":")).encode(), "application/json")

        def _maybe_refresh(self, query):
            if "refresh" in parse_qs(query) and time.time() - node.disk.updated >= MIN_MANUAL_REFRESH:
                threading.Thread(target=node.disk.refresh, daemon=True).start()

        def do_GET(self):
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                self._send(200, index, "text/html; charset=utf-8")
            elif url.path == "/api/node":
                self._maybe_refresh(url.query)
                self._json(200, {**node.payload(), "source": "local", "reachable": True})
            elif url.path == "/api/overview":
                self._maybe_refresh(url.query)
                local = {**node.payload(), "source": "local", "reachable": True}
                self._json(200, {"version": __version__, "generated_at": int(time.time()),
                                 "stats_interval": STATS_INTERVAL,
                                 "nodes": [local] + poller.snapshot()})
            elif url.path == "/api/ping":  # lightweight identity, used by discovery
                self._json(200, node.ping())
            elif url.path == "/healthz":
                payload = node.payload()
                self._json(200 if payload["ok"] else 503, {"ok": payload["ok"], "error": payload["error"]})
            else:
                self._json(404, {"error": "not found"})

        do_HEAD = do_GET

        def log_message(self, fmt, *args):
            log.debug("%s - %s", self.address_string(), fmt % args)

    return Handler


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(message)s")
    peers = parse_peers(PEERS)
    nets = parse_networks(DISCOVER)
    node = LocalNode()
    node.start()
    poller = PeerPoller(peers)
    if peers:
        log.info("Peers: %s", ", ".join(f"{n}={u}" for n, u in peers))
    if nets:
        log.info("Discovery on port %d every %ds: %s", DISCOVER_PORT, DISCOVER_INTERVAL,
                 ", ".join(map(str, nets)))
        threading.Thread(target=Discoverer(nets, poller, node).loop, daemon=True, name="discovery").start()
    if peers or nets:
        threading.Thread(target=poller.loop, daemon=True, name="peers").start()
    server = ThreadingHTTPServer((LISTEN, PORT), make_handler(node, poller))
    log.info("StackPulse %s listening on %s:%d (Docker: %s)", __version__, LISTEN, PORT, DOCKER_HOST)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
