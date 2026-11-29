# StackPulse

[![CI](https://github.com/HexLions/stackpulse/actions/workflows/ci.yml/badge.svg)](https://github.com/HexLions/stackpulse/actions/workflows/ci.yml)
[![License: AGPL v3](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Image](https://img.shields.io/badge/ghcr.io-hexlions%2Fstackpulse-2f6fb5?logo=docker&logoColor=white)](https://github.com/HexLions/stackpulse/pkgs/container/stackpulse)
![Python](https://img.shields.io/badge/python-3.13-3776ab?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)

**What is each Docker Compose stack doing, on every host?** StackPulse shows CPU, memory, network,
disk I/O and disk space **per stack** (not per container), with the last hour of history,
for all your Docker hosts in one page. Portainer stacks work out of the box.

![StackPulse screenshot](docs/screenshot.png)

## ✨ Features

- 📊 **Live resources per stack**: CPU (share of the host), memory (without page cache, like `docker stats`), network and disk I/O rates, summed over the stack's containers.
- 📈 **Last hour of history**: sparklines for every host and stack, kept in memory. No database.
- 🖥️ **Multiple hosts, one page**: every host runs its own StackPulse; one instance finds the others on your LAN (`DISCOVER`) or lists them in `PEERS`.
- 💽 **Disk space per stack**: images, container writable layers, named volumes and (optionally) bind mounts.
- 🧹 **Cleanup candidates**: unused images, orphan volumes and build cache, with the reclaimable total.
- 🔍 **Drill down**: click a stack to see each container, image, volume and bind mount.
- 🔒 **Read-only by design**: Docker is reached through a socket proxy on an internal network; peers exchange only aggregated metadata.
- 🪶 **Tiny**: one Python file, standard library only, small Alpine image. Light and dark theme, works on a phone.
- 🔌 **JSON API** for dashboards and scripts.

## 🚀 Quick start

### One host

In Portainer: **Stacks → Add stack → Web editor**, paste [`compose.yaml`](compose.yaml) and deploy.
Open `http://<docker-host>:8095`.

Live values appear after the second sample (15 s); disk sizes after the first disk scan, which can take a minute
because Docker computes the size of every volume.

With plain Docker Compose:

```bash
curl -fsSLO https://raw.githubusercontent.com/HexLions/stackpulse/main/compose.yaml
docker compose up -d
```

### Several hosts

1. Deploy the same `compose.yaml` on **every** Docker host. Nothing to configure on them.
2. On the host whose page you want to use as overview, set `DISCOVER` to your LAN:

   ```yaml
   environment:
     DISCOVER: 192.168.1.0/24
   ```

3. Open the overview host: within a few seconds every other StackPulse gets a card at the top;
   click one to see its stacks. Hosts added later are found by the next scan (every 5 minutes).

The overview probes port `8095` on every address of `DISCOVER` and keeps the instances that answer
`/api/ping` as StackPulse. It is a plain TCP scan, so it works from a normal bridge network: no
`network_mode: host`, broadcast or mDNS. It skips itself and the instances already in `PEERS`.
A host is recognised by its Docker engine ID and name, so it keeps its card if its address changes;
VMs cloned from one template (same engine ID) are told apart by their name.
Cards are named after `NODE_NAME` or the Docker host name; two hosts with the same name get the address appended.

To list hosts explicitly instead (other subnets, other ports, fixed names), use `PEERS`; the two can be combined:

```yaml
environment:
  NODE_NAME: vm100
  PEERS: vm200=http://192.168.1.50:8095,nas=http://192.168.1.150:8095
```

Each instance collects its own data, so a host keeps working on its own if the overview is down,
and an unreachable peer is shown as offline instead of breaking the page. Discovered hosts stay in the
page while the overview runs; restart it to forget a host you removed. Discovery needs StackPulse 0.2.0
or later on every host.

## ⚙️ Configuration

Environment variables of the `stackpulse` service:

| Variable | Default | Description |
|---|---|---|
| `DOCKER_HOST` | `unix:///var/run/docker.sock` | Docker API endpoint. `tcp://socket-proxy:2375` in the provided compose file. |
| `NODE_NAME` | Docker host name | Name of this host in the page. |
| `DISCOVER` | *(empty)* | IPv4 subnets or addresses to scan for other StackPulse instances, comma separated (`192.168.1.0/24`). At most 4096 addresses. |
| `DISCOVER_PORT` | `8095` | Port probed by discovery: the port StackPulse is published on. |
| `DISCOVER_INTERVAL` | `300` | Seconds between discovery scans (minimum 30). |
| `DISCOVER_TIMEOUT` | `2` | Seconds to wait for each probed address. |
| `PEERS` | *(empty)* | Other StackPulse instances, `name=http://host:port`, comma separated. The name is optional. |
| `STATS_INTERVAL` | `15` | Seconds between live samples (minimum 5). |
| `HISTORY_MINUTES` | `60` | Minutes of history kept in memory. |
| `REFRESH_INTERVAL` | `300` | Seconds between disk scans. |
| `MIN_MANUAL_REFRESH` | `30` | Minimum seconds between disk scans started with **Rescan disk**. |
| `HOSTFS` | `/hostfs` | Where the host root is mounted. If it exists and is not empty, bind-mount sizes and host disk usage are enabled. |
| `STATS_WORKERS` | `8` | Parallel requests when sampling container stats. |
| `PEER_TIMEOUT` | `10` | Seconds before a peer is considered unreachable. |
| `PORT` / `LISTEN` | `8080` / `0.0.0.0` | Where the web server listens inside the container. |
| `DOCKER_API_TIMEOUT` | `300` | Timeout in seconds for Docker API calls. |
| `LOG_LEVEL` | `INFO` | `DEBUG` also logs every HTTP request. |

### Bind-mount sizes (optional)

Docker reports the size of named volumes, not of bind mounts (`/opt/app/data:/data`). To measure them,
uncomment in `compose.yaml`:

```yaml
    user: "0:0"
    volumes:
      - /:/hostfs:ro
```

The host root is mounted **read-only**; StackPulse runs as root because many data folders are readable only by root.
`/proc`, `/sys`, `/dev`, `/run`, single config files and sockets are skipped, and the walk never leaves the filesystem
it starts on. Large trees add time to each disk scan.

## 🔒 Security

- The socket proxy allows only `GET` on `/containers`, `/system` and `/info`, and sits on an `internal` network:
  only StackPulse can reach it. Do **not** publish the proxy port: `/containers` also exposes container
  environments (often with passwords) and files.
- StackPulse itself exposes only names, sizes and usage figures: no environment variables, no files, no actions.
  It has no authentication; keep it on your LAN or behind a reverse proxy with auth.
- Discovery only reads: it sends `GET /api/ping` to each address of `DISCOVER` and adds whatever answers as
  StackPulse. Any device on that network could therefore show up as a host card, so scan only networks you trust.
- Mounting the Docker socket directly (`DOCKER_HOST=unix:///var/run/docker.sock`) works but is not recommended:
  `:ro` on the socket does not make the Docker API read-only.

## 📏 How values are computed

| Value | Source |
|---|---|
| **CPU** | Container CPU time delta over host CPU time delta between two samples: percentage of the **whole host** (100% = all cores busy). |
| **Memory** | `usage − inactive_file` from the container cgroup (cgroup v1 and v2), as in `docker stats`. |
| **Network** | Sum of `rx_bytes` / `tx_bytes` of the container's networks, per second. Containers with `network_mode: host` have no own counters and show 0. |
| **Disk I/O** | Read / write bytes from the cgroup block I/O stats, per second. |
| **Disk size** | Images used by the stack (counted once per stack), container writable layers, named volumes, bind mounts. |

Good to know:

- An image shared by several stacks is counted in each of them, so disk totals can add up to more than the real usage.
- With the **containerd image store** (default on new Docker installs) each image is also kept compressed on disk;
  StackPulse detects it and says so.
- A counter that goes backwards (container restarted) counts as zero for that interval.
- Containers outside a Compose project appear as `(standalone) <name>`.

## 🔌 API

| Endpoint | Description |
|---|---|
| `GET /` | Web page. |
| `GET /api/overview` | This host plus all peers. `?refresh=1` starts a disk scan of this host. |
| `GET /api/node` | This host only (what peers fetch). |
| `GET /api/ping` | Name, version and Docker engine ID of this host (what discovery probes). |
| `GET /healthz` | `200` when the last samples and disk scan succeeded, `503` otherwise. |

Example: the three stacks using the most memory.

```bash
curl -s http://docker-host:8095/api/node | jq -r '.stacks[:3][] | "\(.name)\t\(.live.mem)"'
```

## 🛠️ Development

No dependencies: Python 3.13 is enough.

```bash
git clone https://github.com/HexLions/stackpulse && cd stackpulse
python -m unittest discover -s tests -v

# Run against your local Docker
DOCKER_HOST=unix:///var/run/docker.sock PORT=8095 python app/stackpulse.py
```

Pushes to `main` publish `ghcr.io/hexlions/stackpulse:latest`; tags `vX.Y.Z` publish versioned images
for `linux/amd64` and `linux/arm64`.

## 📄 License

[GNU Affero General Public License v3.0](LICENSE) © HexLions
