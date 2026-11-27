# System Behavior & Failure Scenarios

This document explains how `ha-agent`, Keepalived, and the MongoDB 7 **Primary–Secondary–Arbiter (PSA)** cluster behave during startup, normal operation, failures, VIP failover, and recovery.

---

## 1. Steady-State Behavior Matrix

| Component / Behavior | `PRIMARY` Node (Holds VIP) | `SECONDARY` Node (No VIP) |
| :--- | :--- | :--- |
| **Role Detection (`VIPMonitor`)** | `VIP_ADDRESS` found via `ip -o addr show` → `NodeRole.PRIMARY` | `VIP_ADDRESS` absent → `NodeRole.SECONDARY` |
| **Embedded HTTP API (`WebServer`)** | Running on `WEB_SERVER_HOST:WEB_SERVER_PORT` (`:8000`) | Stopped |
| **Local Containers** | Runs **`mongo`** (`:27017`) only (`arbitor` removed once swapped) | Runs both **`mongo`** (`:27017`) and **`arbitor`** (`:27018`) |
| **Replica-Set Coordination** | Initializes `rs0` (`_id: 0`), accepts `/mongo/replica-set/members`, swaps arbiter to peer | Waits until both containers are `healthy`, then registers once via `POST /mongo/replica-set/members` |
| **Peer Ping Threshold Reached** | Logs warning & **skips** ping failover (`NodeMonitor` keeps primary active) | Logs `CRITICAL PING FAILURE THRESHOLD REACHED` (`Keepalived` handles VRRP VIP takeover) |

---

## 2. Failover & Recovery State Flow

```mermaid
stateDiagram-v2
    [*] --> NodeA_Primary: Keepalived assigns VIP (prio 150)

    NodeA_Primary --> WaitThreshold: Local DB unhealthy AND Peer DB healthy
    WaitThreshold --> NodeA_Primary: Local DB recovers before threshold
    WaitThreshold --> ShiftVIP: failure_count >= DB_FAILURE_THRESHOLD
    ShiftVIP --> NodeB_Primary: restart keepalived + nopreempt keeps VIP on Node B

    NodeB_Primary --> ArbiterSwap: Node A restarts as SECONDARY with arbitor
    ArbiterSwap --> NodeB_Primary: Swap RS arbiter to Node A & remove Node B arbitor container

    NodeB_Primary --> WaitThresholdB: Node B DB unhealthy AND Node A healthy
    WaitThresholdB --> NodeA_Primary: Node B restarts keepalived -> VIP returns to Node A
```

---

## 3. Scenario-by-Scenario Walkthrough

### Scenario A: Cold Cluster Bootstrap
1. Keepalived starts on both hosts with `state BACKUP` and `nopreempt`. Because Node A has higher priority (`150` vs `100`), Node A acquires `192.168.6.10` and becomes `PRIMARY`.
2. **On Node A (`PRIMARY`)**:
   - Starts the embedded FastAPI server (`:8000`).
   - Since Node B is not yet healthy, `should_defer_recovery()` is `False` → `PrimaryClusterSync.ensure_mongo()` starts `mongo` via [mongo.yml](../mongo.yml).
   - While Docker healthcheck is `starting`, `PrimaryFailoverManager` resets `failure_count = 0` and waits.
   - Once `mongo` becomes `healthy`, Node A calls `MongoReplicaSetManager.initiate()` to initialize single-node `rs0` (`Node A:27017`).
3. **On Node B (`SECONDARY`)**:
   - Stops any embedded web server.
   - `SecondaryClusterSync.ensure_synced()` starts both `mongo` ([mongo.yml](../mongo.yml)) and `arbitor` ([arbitor.yml](../arbitor.yml)).
   - If Node B finishes health checks before Node A finishes `replSetInitiate`, Node A rejects registration with HTTP `400` (`"Replica set is not initialized yet..."`) and Node B automatically retries on the next `PING_INTERVAL` cycle.
   - Once `rs0` is initialized, Node A sets `defaultWriteConcern={w: 1}` (when `defaultWriteConcernSource == "implicit"`) and adds `Node B:27017` and `Node B:27018` (`arbiterOnly: true`).
4. Both nodes log steady state once and stop emitting repetitive `INFO` logs until something changes.

---

### Scenario B: `PRIMARY` MongoDB Fails While `SECONDARY` Is Healthy
Assume Node A holds the VIP, and `mongo` on Node A crashes, stops, or fails health/MongoDB `hello` checks while Node B responds to both ping and MongoDB checks (`is_peer_healthy() == True`):

1. **Deferral instead of masking the outage**:
   - `PrimaryFailoverManager.should_defer_recovery()` returns `True`.
   - `PrimaryClusterSync.ensure_mongo()` is **intentionally skipped** so Node A does not silently restart a broken database and delay VIP failover.
2. **Failure threshold countdown**:
   - On each `PING_INTERVAL` tick, `PrimaryFailoverManager.check_and_failover()` increments `failure_count` (`1/N`, `2/N`, ..., `DB_FAILURE_THRESHOLD`).
3. **VIP failover via Keepalived**:
   - When `failure_count >= DB_FAILURE_THRESHOLD` (and at least `FAILOVER_COOLDOWN_SECONDS` have passed since the last Keepalived restart), Node A logs `CRITICAL` and runs `systemctl restart keepalived`.
   - Keepalived drops `192.168.6.10` from Node A, and Node B immediately acquires the VIP.
4. **Role reversal & `nopreempt` stability**:
   - **Node B (`SECONDARY -> PRIMARY`)**: Stops `SecondaryClusterSync`, starts FastAPI (`:8000`), and runs `PrimaryClusterSync.ensure_mongo()`. Because `Node B:27017` + `Node B:27018` form 2 of 3 replica-set votes, MongoDB elects `Node B:27017` as writable primary.
   - **Node A (`PRIMARY -> SECONDARY`)**: Stops FastAPI (`:8000`), starts `mongo` + `arbitor` locally (`SecondaryClusterSync`), and calls `POST /mongo/replica-set/members` on Node B.
   - Because Keepalived uses `state BACKUP` + `nopreempt`, Node B **retains** the VIP even after Node A recovers.
5. **Automatic Arbiter Swap**:
   - While Node A is still booting `Node A:27018`, `swap_arbiter()` returns `"new_arbiter_unreachable"` and leaves `Node B:27018` intact so voting quorum is never lost.
   - As soon as `Node A:27018` is TCP-reachable and remaining voting members satisfy quorum (`healthy_remaining >= required_quorum`), Node B performs a two-step reconfig:
     1. Removes `Node B:27018` from `rs0`.
     2. Adds `Node A:27018` (`arbiterOnly: true`) to `rs0`.
   - Only after `Node B:27018` is out of `rs0` does Node B delete its local `arbitor` container (preserving the `arbitor_data` volume).

---

### Scenario C: `PRIMARY` MongoDB Fails While `SECONDARY` Is Also Down
Assume `mongo` on Node A fails **and** Node B is unreachable (`is_online == False`) or Node B's MongoDB is unhealthy (`is_peer_healthy() == False`):

1. `should_defer_recovery()` returns `False`, so Node A does **not** shift the VIP to an unhealthy peer.
2. Instead, `PrimaryClusterSync.ensure_mongo()` immediately attempts to start/recreate Node A's local `mongo` container (`mongo_data` volume preserved).
3. `PrimaryFailoverManager` logs `"Primary DB is unhealthy, but peer node/DB is not healthy; skipping keepalived restart"` once (`_skip_logged = True`) and withholds Keepalived restarts until either local DB recovers or the peer becomes healthy.

---

### Scenario D: `PRIMARY` Host Crashes, Reboots, or Loses Network
1. Keepalived on Node B stops receiving VRRP advertisements from Node A and promotes Node B (`192.168.6.10`).
2. `VIPMonitor` on Node B transitions `SECONDARY -> PRIMARY`, starts the FastAPI server (`:8000`), and runs `PrimaryClusterSync`.
3. `Node B:27017` + `Node B:27018` retain 2 of 3 replica-set votes and elect `Node B:27017` as MongoDB primary without manual intervention.
4. `swap_arbiter()` waits (`"new_arbiter_unreachable"` / `"deferred"`) until Node A boots back up as `SECONDARY` and brings `Node A:27018` online; then Node B swaps the arbiter to Node A and removes its own `arbitor` container.
5. With `nopreempt`, Node A remains `SECONDARY` when it rejoins—avoiding an unexpected second VIP migration.

---

### Scenario E: `SECONDARY` Host Crashes, Reboots, or Loses Network
1. `PRIMARY` (`Node A`) notices failed pings (`Node [OTHER_NODE_IP] is OFFLINE(k/N)`) and reaches `PING FAILURE THRESHOLD REACHED`.
2. `NodeMonitor.check_node(NodeRole.PRIMARY)` logs `"Node is PRIMARY; secondary node is offline, skipping failover"` and takes no disruptive action.
3. Node A continues serving clients via VIP `192.168.6.10` with `Node A:27017` as primary (writes continue cleanly because `defaultWriteConcern` is `{w: 1}`).
4. When Node B comes back online, its `SecondaryClusterSync` ensures `mongo` and `arbitor` are running and re-registers them with Node A (`"already_configured"` if still listed in `rs0`).

---

### Scenario F: Container Restart or Manual Deletion (`DELETE /mongo`, `DELETE /arbitor`)
- Calling `DELETE /mongo` or `DELETE /arbitor` runs `docker stop` + `docker rm` **without `-v`**, preserving `mongo_data` and `arbitor_data`.
- `_ContainerSyncBase._ensure_container_running()` detects `not health.running`, resets cached registration / replica-set flags (`_on_container_restarted()`), starts the stopped container or runs `docker compose up -d` if deleted, and waits for Docker health checks before resuming normal coordination.

---

## 4. Quick Event Summary

| Event | Who Acts | Primary Result | Secondary Result | VIP Shifts? |
| :--- | :--- | :--- | :--- | :--- |
| **Initial startup** | Keepalived + both agents | Starts API + `mongo` + `rs0` | Starts `mongo` + `arbitor`, registers | Assigned to priority `150` host |
| **Primary DB dies (Peer healthy)** | `PrimaryFailoverManager` | Defers restart, restarts `keepalived` after threshold | Acquires VIP, becomes new `PRIMARY`, swaps arbiter once old primary rejoins | **Yes** (stays shifted via `nopreempt`) |
| **Primary DB dies (Peer down)** | `PrimaryClusterSync` | Recovers local `mongo`; skips `keepalived` restart | N/A (offline/unhealthy) | **No** |
| **Primary host dies** | Keepalived on Secondary | Offline until rebooted (rejoins as `SECONDARY`) | Acquires VIP, elects DB primary via local arbiter, later swaps arbiter | **Yes** |
| **Secondary host dies** | `NodeMonitor` on Primary | Logs warning, keeps serving with `w: 1` | Offline until rebooted; re-syncs containers on return | **No** |
