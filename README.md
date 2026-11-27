# HA Agent

High-availability orchestration agent for a two-node Linux cluster running **Keepalived** (VIP failover) and **MongoDB 7** in a **Primary–Secondary–Arbiter (PSA)** Docker Compose topology.

Each node runs the same agent (`main.py`). Based on whether the configured Virtual IP (`VIP_ADDRESS`) is currently assigned to the local host, the agent dynamically assumes the **`PRIMARY`** or **`SECONDARY`** role and coordinates the embedded HTTP API, local MongoDB/Arbiter containers, replica-set membership, and automated VIP failover.

---

## Documentation Index

| Document | Description |
| :--- | :--- |
| [Architecture](docs/ARCHITECTURE.md) | Cluster topology, package layout, module responsibilities, and concurrency model |
| [System Design](docs/SYSTEM_DESIGN.md) | Control loop flows, PSA replica-set lifecycle, arbiter swap, and failover state machines |
| [System Behavior](docs/SYSTEM_BEHAVIOR.md) | End-to-end cluster behavior across startup, DB failures, host crashes, VIP failover, and recovery |
| [API Contracts](docs/API_CONTRACTS.md) | REST endpoint specs, request/response schemas, status codes, and `curl` examples |
| [Deployment Guide](docs/DEPLOYMENT.md) | End-to-end cluster provisioning, Keepalived setup, PM2 persistence, and rolling upgrades |
| [Operations & Runbook](docs/OPERATIONS.md) | Node setup, PM2 deployment, Compose details, permissions, and troubleshooting |

---

## Key Capabilities

- **VIP-Driven Role Detection**: Polls local network interfaces (`ip -o addr show`) every `PING_INTERVAL` seconds to determine `PRIMARY` vs `SECONDARY` role.
- **Primary Orchestration**:
  - Starts the embedded FastAPI + Uvicorn control plane on `WEB_SERVER_HOST:WEB_SERVER_PORT`.
  - Ensures local `mongo` container is running and healthy, and initializes the single-node replica set (`rs0`) automatically.
  - Replaces its own arbiter with the peer's arbiter in `rs0` (and deletes any leftover local `arbitor` container) once quorum is healthy.
  - Restarts `keepalived` (`DB_FAILURE_THRESHOLD` + `FAILOVER_COOLDOWN_SECONDS`) to shift the VIP if the local DB becomes unhealthy while the peer node and peer DB are healthy.
- **Secondary Orchestration**:
  - Stops the embedded web server when demoted to `SECONDARY`.
  - Ensures both `mongo` (`27017`) and `arbitor` (`27018`) containers are running and healthy.
  - Automatically registers its `mongo` and `arbitor` with the primary agent via `POST /mongo/replica-set/members`.
- **Safe Container & Volume Handling**: Deleting `mongo` or `arbitor` gracefully stops and removes only the container (`docker stop` + `docker rm` without `-v`), preserving named data volumes.

---

## Quickstart

### 1. Prerequisites
- Python `>= 3.12` and [`uv`](https://docs.astral.sh/uv/)
- Docker Engine + Docker Compose v2 (`docker compose`)
- `iproute2` (`ip` command), `iputils-ping` (`ping`), and `keepalived` (`systemd`) on HA nodes
- Node.js + PM2 (optional, for process management via [ecosystem.config.js](ecosystem.config.js))

### 2. Install & Configure
```bash
uv sync
cp .env.example .env
# Edit .env for this node (VIP_ADDRESS, SELF_NODE_IP, OTHER_NODE_IP, MONGO_PASSWORD, etc.)
```

### 3. Run
Directly with `uv`:
```bash
uv run main.py
```

Or with PM2:
```bash
pm2 start ecosystem.config.js
pm2 logs ha-agent
```

### 4. Run Unit Tests
```bash
.venv/bin/python -m unittest discover -s tests -v
```

---

## Project Layout

```text
ha_agent/
├── main.py                        # Entrypoint and polling loop (run_cycle, main)
├── app/
│   ├── core/
│   │   ├── config.py              # Pydantic Settings loaded from .env
│   │   ├── logger.py              # Rich logger with per-line timestamps
│   │   └── command_runner.py      # Streaming subprocess runner with timeout
│   ├── monitors/
│   │   ├── vip.py                 # NodeRole & VIPMonitor (ip addr show)
│   │   ├── node.py                # NodeMonitor (ICMP ping reachability)
│   │   └── mongo.py               # MongoMonitor & fast TCP pre-check helpers
│   ├── managers/
│   │   ├── container.py           # DockerContainerManager (start, stop/rm, health)
│   │   ├── replica_set.py         # MongoReplicaSetManager (initiate, add, swap)
│   │   ├── cluster_sync.py        # PrimaryClusterSync & SecondaryClusterSync
│   │   ├── failover.py            # PrimaryFailoverManager (keepalived failover)
│   │   └── keepalived.py          # KeepalivedManager (systemctl restart)
│   └── api/
│       ├── dependencies.py        # Default factories, state lookup, HTTP error mapper
│       ├── server.py              # FastAPI app factory & threaded Uvicorn WebServer
│       └── routes/                # health.py, mongo.py, arbitor.py, keepalived.py
├── tests/                         # Unit tests (test_api, test_managers, test_monitors, test_logger)
├── docs/                          # Architecture, System Design, API Contracts, Operations
├── mongo.yml                      # MongoDB 7 Compose definition (port 27017)
├── arbitor.yml                    # MongoDB 7 Arbiter Compose definition (port 27018)
├── ecosystem.config.js            # PM2 process definition
├── .env.example                   # Environment configuration template
└── pyproject.toml                 # Project metadata & dependencies
```

---

## Configuration Summary

All configuration is managed via [app/core/config.py](app/core/config.py) and `.env`:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `VIP_ADDRESS` | `""` | Cluster Virtual IP monitored locally to determine `PRIMARY` vs `SECONDARY` |
| `SELF_NODE_IP` | `""` | Local node IP advertised to MongoDB replica-set members |
| `OTHER_NODE_IP` | `""` | Peer node IP/hostname used for ping, peer DB check, and registration |
| `ARBITOR_NODE_IP` | `""` | Optional 3rd host IP for arbitor (defaults to `OTHER_NODE_IP`) |
| `PING_INTERVAL` | `5` | Main polling loop interval in seconds |
| `PING_FAILURE_THRESHOLD` | `3` | Consecutive failed pings before peer is considered down |
| `DB_FAILURE_THRESHOLD` | `3` | Consecutive unhealthy local DB ticks on `PRIMARY` before failover |
| `FAILOVER_COOLDOWN_SECONDS` | `30` | Minimum interval between `keepalived` restarts |
| `WEB_SERVER_HOST` | `"0.0.0.0"` | Bind host for embedded FastAPI server |
| `WEB_SERVER_PORT` | `8000` | Port for embedded FastAPI server |
| `PRIMARY_AGENT_URL` | `""` | Override primary agent URL (defaults to `http://{OTHER_NODE_IP or VIP_ADDRESS}:{WEB_SERVER_PORT}`) |
| `MONGO_URI` | `"mongodb://localhost:27017"` | Local MongoDB URI for health and replica-set commands |
| `MONGO_TIMEOUT_MS` | `1000` | TCP/PyMongo timeout in ms for health checks |
| `MONGO_USERNAME` | `"nido"` | MongoDB admin username for replica-set commands |
| `MONGO_PASSWORD` | `"nido@123"` | MongoDB admin password for replica-set commands |
| `MONGO_AUTH_SOURCE` | `"admin"` | MongoDB authentication database |
| `MONGO_REPLICA_SET_NAME` | `"rs0"` | MongoDB replica set name |
| `MONGO_PORT` | `27017` | Host port exposed by `mongo` container |
| `ARBITOR_PORT` | `27018` | Host port exposed by `arbitor` container |
| `MONGO_CONTAINER_NAME` | `"mongo"` | Docker container name for MongoDB data node |
| `MONGO_COMPOSE_FILE` | `"mongo.yml"` | Compose file path for `mongo` (relative to project root) |
| `ARBITOR_CONTAINER_NAME` | `"arbitor"` | Docker container name for MongoDB arbiter |
| `ARBITOR_COMPOSE_FILE` | `"arbitor.yml"` | Compose file path for `arbitor` (relative to project root) |
| `KEEPALIVED_SERVICE_NAME` | `"keepalived"` | systemd unit name for Keepalived |
| `KEEPALIVED_USE_SUDO` | `None` | `true`/`false` to force/disable `sudo -n`; auto-detected via `geteuid()` if unset |

---

## Contacts & Ownership

| Role | Contact / Location | Notes |
| :--- | :--- | :--- |
| **Maintainer / Infrastructure Team** | `<team-owner@example.com>` | Update with internal team email or Slack channel |
| **Test Lab — Node A (Primary)** | `192.168.6.251` (`nido-NUC13ANHi5`) | Default primary in lab configuration |
| **Test Lab — Node B (Secondary)** | `192.168.6.252` (`nido-minipc`) | Default secondary + arbiter host in lab configuration |
| **Cluster VIP** | `192.168.6.10` | Managed by Keepalived VRRP |
