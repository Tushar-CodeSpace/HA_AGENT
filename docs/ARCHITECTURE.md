# Architecture

This document describes the deployment topology, internal package boundaries, and runtime concurrency model of `ha-agent`.

---

## 1. Deployment Topology

`ha-agent` runs identically on both cluster nodes. Keepalived manages the floating Virtual IP (`VIP_ADDRESS`), while `ha-agent` ensures the active `PRIMARY` node runs the API and data node (`mongo`), and the `SECONDARY` node runs both the replica data node (`mongo`) and the tie-breaking `arbitor` so a `PRIMARY` failure still preserves a 2-of-3 voting majority.

```mermaid
flowchart LR
    Client["Client / Load Balancer"] -->|VIP: 192.168.6.10| VIP{"Keepalived VIP"}

    subgraph NodeA["Node A (PRIMARY - e.g. 192.168.6.251)"]
        AgentA["ha-agent (main.py)"]
        APIA["FastAPI / Uvicorn (:8000)"]
        MongoA["Docker: mongo (:27017)"]
        KAA["keepalived (systemd)"]
        AgentA -->|starts/stops| APIA
        AgentA -->|manages| MongoA
        AgentA -->|restarts on DB failover| KAA
    end

    subgraph NodeB["Node B (SECONDARY - e.g. 192.168.6.252)"]
        AgentB["ha-agent (main.py)"]
        MongoB["Docker: mongo (:27017)"]
        ArbB["Docker: arbitor (:27018)"]
        KAB["keepalived (systemd)"]
        AgentB -->|manages| MongoB
        AgentB -->|manages| ArbB
    end

    VIP --> NodeA
    VIP -.->|failover| NodeB
    KAA <-->|VRRP| KAB
    AgentA <-->|ICMP Ping & Peer Mongo :27017| AgentB
    AgentB -->|POST /mongo/replica-set/members| APIA
    MongoA <-->|rs0 replication| MongoB
    MongoA <-->|votes| ArbB
    MongoB <-->|votes| ArbB
```

### Why the Arbiter Lives on `SECONDARY`
In a 3-vote **PSA (Primary–Secondary–Arbiter)** replica set, majority requires **2 of 3 votes**. Placing the arbiter on the `SECONDARY` node guarantees that if the `PRIMARY` host fails or loses connectivity, the surviving `SECONDARY` (`mongo` + `arbitor`) retains 2/3 votes and can immediately elect itself as the new MongoDB primary.

---

## 2. Package & Module Architecture

The codebase is organized under `app/` into four focused layers, orchestrated by [main.py](../main.py):

```mermaid
flowchart TD
    Main["main.py (run_cycle / main)"] --> API["app/api/ (server, dependencies, routes)"]
    Main --> Monitors["app/monitors/ (VIPMonitor, NodeMonitor, MongoMonitor)"]
    Main --> Managers["app/managers/ (ClusterSync, Failover, Container, ReplicaSet, Keepalived)"]
    API --> Managers
    API --> Monitors
    Managers --> Core["app/core/ (config, logger, command_runner)"]
    Monitors --> Core
    API --> Core
```

| Layer | Module | Responsibilities |
| :--- | :--- | :--- |
| **Entrypoint** | [main.py](../main.py) | Wires default monitors/managers and runs the `PING_INTERVAL` control loop (`run_cycle`). |
| **Core** | [app/core/config.py](../app/core/config.py) | Loads typed `Settings` from `BASE_DIR / ".env"` and environment variables. |
| **Core** | [app/core/logger.py](../app/core/logger.py) | Configures `RichHandler` with `omit_repeated_times=False` so every log line includes `YYYY-MM-DD HH:MM:SS`. |
| **Core** | [app/core/command_runner.py](../app/core/command_runner.py) | Executes Docker/systemd CLI commands via `subprocess.Popen`, streaming output lines in real time with a timeout guard. |
| **Monitors** | [app/monitors/vip.py](../app/monitors/vip.py) | Parses `ip -o addr show` output to determine `NodeRole.PRIMARY` vs `NodeRole.SECONDARY`. |
| **Monitors** | [app/monitors/node.py](../app/monitors/node.py) | ICMP `ping` reachability monitor for `OTHER_NODE_IP` with threshold tracking and change-only logging. |
| **Monitors** | [app/monitors/mongo.py](../app/monitors/mongo.py) | Shared `build_mongo_client_kwargs()`, fast TCP pre-check `is_mongo_uri_reachable()`, and `MongoMonitor` (`is_healthy`, `is_primary`). |
| **Managers** | [app/managers/container.py](../app/managers/container.py) | `DockerContainerManager` (`get_health`, `start_container`, `delete_container` with graceful `stop` + `rm`). |
| **Managers** | [app/managers/replica_set.py](../app/managers/replica_set.py) | `MongoReplicaSetManager` (`initiate`, `add_members`, `swap_arbiter`) and Pydantic request schemas. |
| **Managers** | [app/managers/cluster_sync.py](../app/managers/cluster_sync.py) | `PrimaryClusterSync` and `SecondaryClusterSync` state machines sharing `_ContainerSyncBase`. |
| **Managers** | [app/managers/failover.py](../app/managers/failover.py) | `PrimaryFailoverManager` coordinating local DB health, peer DB health, cooldowns, and Keepalived restarts. |
| **Managers** | [app/managers/keepalived.py](../app/managers/keepalived.py) | `KeepalivedManager` running `systemctl restart` (with `sudo -n` when non-root). |
| **API** | [app/api/server.py](../app/api/server.py) | `create_app()` FastAPI factory and `_ThreadedUvicornServer` / `WebServer` lifecycle manager. |
| **API** | [app/api/dependencies.py](../app/api/dependencies.py) | Default service factories, `get_or_init_state()`, and `execute_action()` error mapper. |
| **API** | `app/api/routes/` | Focused routers: [health.py](../app/api/routes/health.py), [mongo.py](../app/api/routes/mongo.py), [arbitor.py](../app/api/routes/arbitor.py), [keepalived.py](../app/api/routes/keepalived.py). |

---

## 3. Concurrency & Threading Model

- **Main Thread (`main.py`)**: Runs the deterministic polling loop (`run_cycle` → `time.sleep(PING_INTERVAL)`). Handles `KeyboardInterrupt` cleanly in `finally:` by stopping the web server and closing MongoDB connection pools.
- **Embedded Web Server Thread (`WebServer`)**: Runs `_ThreadedUvicornServer` inside a daemon thread (`ha-web-server`), overriding `install_signal_handlers()` because Python signal handlers can only be registered on the main thread. Started only on `PRIMARY` and stopped immediately on demotion to `SECONDARY` or agent shutdown.
- **Synchronization**:
  - `VIPMonitor._lock` serializes concurrent role updates between the main polling loop and `GET /health` worker threads.
  - `MongoReplicaSetManager._lock` serializes `add_members()` (incoming `POST /mongo/replica-set/members` requests) and `swap_arbiter()` (background `PrimaryClusterSync` reconciliation) so two `replSetReconfig` calls cannot collide.
