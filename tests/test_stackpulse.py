import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import stackpulse  # noqa: E402

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "system_df.json").read_text())
INFO = {"ServerVersion": "29.1.0", "Driver": "overlayfs", "Name": "portainer-pve", "NCPU": 4,
        "MemTotal": 3_000_000_000, "DriverStatus": [["driver-type", "io.containerd.snapshotter.v1"]],
        "DockerRootDir": "/var/lib/docker"}
GiB = 1024 ** 3


def stats_sample(t, cpu_share=0.25, mem=200_000_000, ncpu=4, cgroup_v1=False):
    """A /containers/{id}/stats payload whose counters grow linearly with t (seconds)."""
    mem_stats = {"total_inactive_file": 20_000_000} if cgroup_v1 else {"inactive_file": 20_000_000}
    op = (lambda s: s.capitalize()) if cgroup_v1 else (lambda s: s)
    return {
        "cpu_stats": {"cpu_usage": {"total_usage": int(cpu_share * t * 1e9 * ncpu)},
                      "system_cpu_usage": int(t * 1e9 * ncpu) + 10**12, "online_cpus": ncpu},
        "memory_stats": {"usage": mem + 20_000_000, "limit": 4 * GiB, "stats": mem_stats},
        "networks": {"eth0": {"rx_bytes": 1000 * t, "tx_bytes": 100 * t},
                     "eth1": {"rx_bytes": 500 * t, "tx_bytes": 0}},
        "blkio_stats": {"io_service_bytes_recursive": [
            {"op": op("read"), "value": 4000 * t}, {"op": op("write"), "value": 8000 * t},
            {"op": op("total"), "value": 12000 * t}]},
    }


class AggregateTest(unittest.TestCase):
    def setUp(self):
        self.binds = []

        def fake_bind(path):
            self.binds.append(path)
            return 315_700_000

        self.rep = stackpulse.aggregate(FIXTURE, INFO, bind_size=fake_bind)
        self.by_name = {s["name"]: s for s in self.rep["stacks"]}

    def test_stacks_grouped_by_compose_project(self):
        self.assertEqual(set(self.by_name),
                         {"open-webui", "firefly", "homeassistant", "(standalone) portainer"})
        self.assertTrue(self.by_name["(standalone) portainer"]["standalone"])

    def test_firefly_totals(self):
        s = self.by_name["firefly"]
        self.assertEqual(s["image_bytes"], 420_000_000 + 240_000_000)
        self.assertEqual(s["writable_bytes"], 4_400_000 + 2_000)
        self.assertEqual(s["volume_bytes"], 20_000_000 + 150_200_000)
        self.assertEqual(s["running"], 1)
        self.assertEqual(s["total_bytes"], s["image_bytes"] + s["writable_bytes"] + s["volume_bytes"])

    def test_bind_mounts_skip_system_paths_and_sockets(self):
        self.assertEqual(self.binds, ["/opt/homeassistant/config"])
        self.assertEqual(self.by_name["homeassistant"]["bind_bytes"], 315_700_000)

    def test_unused_images_and_untagged_label(self):
        names = [i["name"] for i in self.rep["unused_images"]]
        self.assertEqual(names[0], "lscr.io/linuxserver/webtop:debian-xfce")
        self.assertTrue(names[1].startswith("ghcr.io/hexlions/racktemp@sha256:"))
        self.assertEqual(self.rep["summary"]["reclaimable_images_bytes"], 2_410_000_000)

    def test_orphan_volumes_and_uncomputed_size(self):
        orphans = {v["name"]: v for v in self.rep["orphan_volumes"]}
        self.assertEqual(set(orphans), {"beszel_data", "uncomputed"})
        self.assertEqual(orphans["beszel_data"]["stack"], "beszel")
        self.assertIsNone(orphans["uncomputed"]["size"])

    def test_build_cache_and_docker_info(self):
        self.assertEqual(self.rep["summary"]["reclaimable_build_cache_bytes"], 50_000_000)
        self.assertTrue(self.rep["docker"]["containerd_store"])
        self.assertEqual(self.rep["docker"]["ncpu"], 4)

    def test_without_binds_and_empty_payload(self):
        rep = stackpulse.aggregate(FIXTURE)
        self.assertFalse(rep["bind_sizes"])
        self.assertTrue(all(s["bind_bytes"] == 0 for s in rep["stacks"]))
        empty = stackpulse.aggregate({"Images": None, "Containers": None, "Volumes": None})
        self.assertEqual(empty["stacks"], [])


class StatsMathTest(unittest.TestCase):
    def test_parse_cgroup_v2_and_v1(self):
        for v1 in (False, True):
            raw = stackpulse.parse_stats(stats_sample(10, cgroup_v1=v1))
            self.assertEqual(raw["mem"], 200_000_000)       # usage minus inactive file cache
            self.assertEqual(raw["rx"], 15_000)              # both networks
            self.assertEqual(raw["read"], 40_000)            # "total" is not counted
            self.assertEqual(raw["write"], 80_000)

    def test_rates_between_samples(self):
        a = stackpulse.parse_stats(stats_sample(100))
        b = stackpulse.parse_stats(stats_sample(110))
        r = stackpulse.compute_rates(a, b, 10)
        self.assertAlmostEqual(r["cpu"], 25.0, places=3)    # 25% of the whole host
        self.assertAlmostEqual(r["rx"], 1500)
        self.assertAlmostEqual(r["tx"], 100)
        self.assertAlmostEqual(r["write"], 8000)

    def test_counter_reset_counts_as_zero(self):
        a = stackpulse.parse_stats(stats_sample(500))
        b = stackpulse.parse_stats(stats_sample(5))           # container restarted
        r = stackpulse.compute_rates(a, b, 10)
        self.assertEqual((r["cpu"], r["rx"], r["write"]), (0.0, 0, 0))

    def test_no_live_network_without_networks(self):
        s = stats_sample(10)
        del s["networks"]
        self.assertEqual(stackpulse.parse_stats(s)["rx"], 0)


class FakeDocker(BaseHTTPRequestHandler):
    clock = {"t": 100}

    def do_GET(self):
        path = self.path.split("?")[0]
        t = FakeDocker.clock["t"]
        running = [c for c in FIXTURE["Containers"] if c["State"] == "running"]
        if path == "/system/df":
            payload = FIXTURE
        elif path == "/info":
            payload = INFO
        elif path == "/containers/json":
            payload = running
        elif path.startswith("/containers/") and path.endswith("/stats"):
            cid = path.split("/")[2]
            share = {"c1": 0.10, "c2": 0.05, "c4": 0.02, "c5": 0.01}.get(cid, 0)
            payload = stats_sample(t, cpu_share=share)
        else:
            payload = None
        body = json.dumps(payload or {"message": "nope"}).encode()
        self.send_response(200 if payload is not None else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class UnixHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_UNIX

    def server_bind(self):
        self.socket.bind(self.server_address)
        self.server_name, self.server_port = "fake-docker", 0


class WithFakeDocker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sock = os.path.join(self.tmp.name, "docker.sock")
        self.server = UnixHTTPServer(self.sock, FakeDocker)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.host = f"unix://{self.sock}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()


class DockerClientTest(WithFakeDocker):
    def test_unix_tcp_and_errors(self):
        tcp = HTTPServer(("127.0.0.1", 0), FakeDocker)
        threading.Thread(target=tcp.serve_forever, daemon=True).start()
        try:
            self.assertEqual(len(stackpulse.docker_get("/system/df", host=self.host)["Containers"]), 5)
            info = stackpulse.docker_get("/info", host=f"tcp://127.0.0.1:{tcp.server_port}")
            self.assertEqual(info["ServerVersion"], "29.1.0")
            with self.assertRaises(RuntimeError):
                stackpulse.docker_get("/nope", host=self.host)
            with self.assertRaises(ValueError):
                stackpulse.docker_get("/info", host="ssh://example")
        finally:
            tcp.shutdown()
            tcp.server_close()


class SamplerAndNodeTest(WithFakeDocker):
    def test_sampler_rates_stacks_and_history(self):
        sampler = stackpulse.StatsSampler(host=self.host, interval=15, history_minutes=60)
        FakeDocker.clock["t"] = 100
        self.assertTrue(sampler.sample(now=1000))
        first = sampler.snapshot()
        self.assertIsNone(first["containers"]["open-webui"]["cpu"])   # no rate on the first sample
        self.assertEqual(sampler.history(), {})                        # and no chart point
        FakeDocker.clock["t"] = 115
        self.assertTrue(sampler.sample(now=1015))
        snap = sampler.snapshot()
        self.assertAlmostEqual(snap["containers"]["open-webui"]["cpu"], 10.0, places=2)
        self.assertAlmostEqual(snap["stacks"]["firefly"]["cpu"], 5.0, places=2)   # only the running container
        self.assertEqual(snap["stacks"]["firefly"]["running"], 1)
        self.assertAlmostEqual(snap["totals"]["cpu"], 18.0, places=2)
        self.assertEqual(snap["totals"]["running"], 4)
        hist = sampler.history()
        self.assertEqual(hist["host"]["t"], [1015])
        self.assertIn("open-webui", hist)
        self.assertEqual(sampler.points, 240)

    def test_merge_node_payload(self):
        disk = stackpulse.aggregate(FIXTURE, INFO)
        sampler = stackpulse.StatsSampler(host=self.host, interval=15)
        FakeDocker.clock["t"] = 100
        sampler.sample(now=1000)
        FakeDocker.clock["t"] = 115
        sampler.sample(now=1015)
        node = stackpulse.merge_node("vm100", disk, sampler.snapshot(), sampler.history(),
                                     {"error": None, "updated": 1000})
        self.assertTrue(node["ok"])
        self.assertEqual(node["resources"]["ncpu"], 4)
        stacks = {s["name"]: s for s in node["stacks"]}
        ff = stacks["firefly"]
        self.assertEqual(ff["running"], 1)
        states = {c["name"]: (c["state"], c["live"] is not None) for c in ff["containers"]}
        self.assertEqual(states, {"firefly-app-1": ("running", True), "firefly-db-1": ("exited", False)})
        self.assertEqual(ff["total_bytes"], 834_602_000)
        json.dumps(node)  # must be serialisable

    def test_merge_node_before_any_data(self):
        node = stackpulse.merge_node("x", None, {"error": "boom"}, {}, {"error": None})
        self.assertFalse(node["ok"])
        self.assertEqual(node["stacks"], [])
        self.assertEqual(node["error"], "boom")


class PeersTest(unittest.TestCase):
    def test_parse_peers(self):
        self.assertEqual(stackpulse.parse_peers("vm200=http://10.0.0.2:8095/, http://nas.lan:8095"),
                         [("vm200", "http://10.0.0.2:8095"), ("nas.lan", "http://nas.lan:8095")])
        self.assertEqual(stackpulse.parse_peers(""), [])
        with self.assertRaises(ValueError):
            stackpulse.parse_peers("vm200=10.0.0.2:8095")

    def test_poller_marks_unreachable_peers(self):
        node_payload = {"name": "remote-name", "ok": True, "stacks": []}

        class Peer(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(node_payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Peer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            poller = stackpulse.PeerPoller([("vm200", f"http://127.0.0.1:{srv.server_port}"),
                                            ("down", "http://127.0.0.1:9")])
            poller.poll()
            vm200, down = poller.snapshot()
            self.assertEqual((vm200["name"], vm200["reachable"], vm200["source"]), ("vm200", True, "peer"))
            self.assertFalse(down["reachable"])
            self.assertIn("unreachable", down["error"])
        finally:
            srv.shutdown()
            srv.server_close()


def _fake_instance(addr, port, ping):
    """A minimal StackPulse peer on addr:port answering /api/ping and /api/node (ping=None: not StackPulse)."""

    class Peer(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/ping" and ping is not None:
                body = json.dumps(ping)
            elif self.path == "/api/node" and ping is not None:
                body = json.dumps({"name": ping["name"], "id": ping["id"], "ok": True, "stacks": []})
            else:
                body = "<html>something else</html>"
            body = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer((addr, port), Peer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class FakeLocal:
    def __init__(self, node_id, name, instance="self-instance"):
        self.id, self.name, self.instance, self.ids = node_id, name, instance, {node_id, instance}


class DiscoveryTest(unittest.TestCase):
    def test_parse_networks(self):
        nets = stackpulse.parse_networks("192.168.1.0/24, 10.0.0.5")
        self.assertEqual([str(n) for n in nets], ["192.168.1.0/24", "10.0.0.5/32"])
        self.assertEqual(len(list(stackpulse.network_hosts(nets))), 255)
        self.assertEqual(stackpulse.parse_networks("192.168.1.7/24")[0].with_prefixlen, "192.168.1.0/24")
        self.assertEqual(stackpulse.parse_networks(""), [])
        for bad in ("192.168.1.0/16", "nas.lan", "fd00::/120"):
            with self.assertRaises(ValueError):
                stackpulse.parse_networks(bad)

    def test_finds_instances_skips_self_peers_and_other_services(self):
        probe = socket.socket()
        probe.bind(("127.0.0.2", 0))
        port = probe.getsockname()[1]
        probe.close()
        servers = [
            _fake_instance("127.0.0.2", port, {"app": "stackpulse", "id": "A", "name": "docker"}),
            _fake_instance("127.0.0.3", port, {"app": "stackpulse", "id": "B", "name": "docker"}),
            _fake_instance("127.0.0.4", port, {"app": "stackpulse", "id": "SELF", "name": "hub"}),
            _fake_instance("127.0.0.5", port, {"app": "stackpulse", "id": "C", "name": "nas"}),
            _fake_instance("127.0.0.6", port, None),
        ]
        try:
            poller = stackpulse.PeerPoller([("nas", f"http://127.0.0.5:{port}")])
            poller.poll()  # learns that the static peer "nas" has id C
            disc = stackpulse.Discoverer(stackpulse.parse_networks("127.0.0.0/29"), poller,
                                         FakeLocal("SELF", "hub"), port=port, timeout=1)
            self.assertEqual(sorted(disc.scan()), ["docker", "docker (127.0.0.3)"])
            self.assertEqual(disc.scan(), [])  # nothing new the second time
            poller.poll()
            nodes = {n["name"]: n for n in poller.snapshot()}
            self.assertEqual(list(nodes), ["nas", "docker", "docker (127.0.0.3)"])
            self.assertTrue(all(n["reachable"] for n in nodes.values()))
            self.assertEqual(nodes["docker (127.0.0.3)"]["url"], f"http://127.0.0.3:{port}")

            # the same Docker engine answering from a new address keeps its name
            self.assertIsNone(poller.add_discovered("A|docker", "docker", f"http://127.0.0.7:{port}"))
            self.assertIn(("docker", f"http://127.0.0.7:{port}"), poller.peers)
            self.assertEqual(len(poller.peers), 3)
        finally:
            for srv in servers:
                srv.shutdown()
                srv.server_close()

    def test_vms_cloned_from_one_template_share_the_engine_id(self):
        probe = socket.socket()
        probe.bind(("127.0.0.2", 0))
        port = probe.getsockname()[1]
        probe.close()
        same = "CLONED-ENGINE-ID"
        servers = [
            _fake_instance("127.0.0.2", port, {"app": "stackpulse", "id": same, "instance": "i-hub", "name": "vm100"}),
            _fake_instance("127.0.0.3", port, {"app": "stackpulse", "id": same, "instance": "i-200", "name": "vm200"}),
            _fake_instance("127.0.0.4", port, {"app": "stackpulse", "id": same, "instance": "i-nas", "name": "nas"}),
        ]
        try:
            poller = stackpulse.PeerPoller([])
            disc = stackpulse.Discoverer(stackpulse.parse_networks("127.0.0.0/29"), poller,
                                         FakeLocal(same, "vm100", instance="i-hub"), port=port, timeout=1)
            self.assertEqual(sorted(disc.scan()), ["nas", "vm200"])
        finally:
            for srv in servers:
                srv.shutdown()
                srv.server_close()


class DirSizeTest(unittest.TestCase):
    def test_counts_files_once_and_ignores_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "a.bin").write_bytes(b"x" * 1000)
            Path(d, "sub").mkdir()
            Path(d, "sub", "b.bin").write_bytes(b"y" * 500)
            os.link(Path(d, "a.bin"), Path(d, "sub", "hardlink.bin"))
            os.symlink("/etc", Path(d, "link-to-etc"))
            # like `du -sb`: the symlink counts as its own length, its target is not followed
            self.assertEqual(stackpulse.dir_size(d), 1500 + len("/etc"))

    def test_single_file_and_missing_path(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"z" * 42)
            f.flush()
            self.assertEqual(stackpulse.dir_size(f.name), 42)
        self.assertIsNone(stackpulse.dir_size("/nonexistent/stackpulse-test"))


if __name__ == "__main__":
    unittest.main()
