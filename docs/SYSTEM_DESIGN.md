# System Design

This document details the runtime control loops, state transitions, MongoDB replica-set coordination rules, and failure-handling mechanisms of `ha-agent`.

---

## 1. Main Control Cycle (`run_cycle`)

Every `PING_INTERVAL` seconds, `main.py` executes `run_cycle()`:

```mermaid
sequenceDiagram
    participant Runner as main.py
    participant VIPMon as VIPMonitor
    participant NodeMon as NodeMonitor
    participant WebSrv as WebServer
    participant PSync as PrimaryClusterSync
    participant PFail as PrimaryFailoverManager
    participant SSync as SecondaryClusterSync

    Runner->>VIPMon: get_role()
    Runner->>NodeMon: check_node(role)
    alt role is PRIMARY
        Runner->>WebSrv: start()
        Runner->>SSync: reset()
        Runner->>PFail: should_defer_recovery()
        PFail-->>Runner: defer_spin
        Note over Runner,PSync: Run PSync.ensure_mongo() when defer_spin is false
        Runner->>PSync: ensure_mongo()
        Runner->>PFail: check_and_failover(primary_status)
    else role is SECONDARY
        Runner->>WebSrv: stop()
        Runner->>PSync: reset()
        Runner->>PFail: reset()
        Runner->>SSync: ensure_synced()
    end
```

---

## 2. Role Workflows

### Primary Role (`PRIMARY`)
1. **Control Plane Availability**: Starts the FastAPI server (`WebServer.start()`), idempotent when already running.
2. **Recovery Deferral Check (`should_defer_recovery`)**:
   - Before spinning up a stopped/missing `mongo` container on `PRIMARY`, `PrimaryFailoverManager` checks whether the local DB is down *while* the peer node and peer MongoDB are healthy (`is_peer_healthy()`).
   - If the peer is healthy, `PrimaryClusterSync.ensure_mongo()` is deferred so `PrimaryFailoverManager` can reach `DB_FAILURE_THRESHOLD` and restart `keepalived` rather than immediately masking the failure by restarting `mongo` locally.
   - If the peer is *not* healthy (e.g., initial cluster bootstrap or peer offline), `PrimaryClusterSync.ensure_mongo()` spins up `mongo` locally.
3. **MongoDB & Replica Set Bootstrap (`PrimaryClusterSync.ensure_mongo`)**:
   - Checks `mongo` container health (`mongo` only, never `arbitor`).
   - Spins up `mongo` via `mongo.yml` if absent or starts it if stopped, then waits without error while `health_status == "starting"`.
   - Once healthy, calls `MongoReplicaSetManager.initiate()` (cached via `_replica_set_ready` after `"initialized"` or `"already_initialized"`).
4. **Arbiter Swap on Role Promotion (`_reconcile_arbitor_on_primary`)**:
   - When a node transitions from `SECONDARY` to `PRIMARY`, its own arbiter (`SELF_NODE_IP:ARBITOR_PORT`) may still be in `rs0` and running locally.
   - Calls `MongoReplicaSetManager.swap_arbiter(self_arbiter, other_arbiter)`:
     - Waits (`"new_arbiter_unreachable"` / `"deferred"`) until the other node's arbiter is TCP-reachable and the remaining voting members satisfy quorum.
     - Removes `self_arbiter` from `rs0` and adds `other_arbiter` (`arbiterOnly: true`).
   - Deletes the local `arbitor` container only after `self_arbiter` is no longer in `rs0`, preserving voting quorum during failover recovery.

### Secondary Role (`SECONDARY`)
1. **Control Plane Shutdown**: Calls `WebServer.stop()` and resets primary state trackers.
2. **Container Provisioning (`SecondaryClusterSync.ensure_synced`)**:
   - Inspects local `mongo` and `arbitor` container health via Docker `inspect`.
   - Spins up or starts any missing/stopped container (`mongo.yml` and `arbitor.yml`).
   - Waits while either container reports `"starting"` or `"unhealthy"`.
3. **Primary Registration**:
   - Once both containers report `"healthy"`, sends `POST {PRIMARY_AGENT_URL}/mongo/replica-set/members` with:
     ```json
     {
       "members": [
         {"host": "<SELF_NODE_IP>:<MONGO_PORT>"},
         {"host": "<SELF_NODE_IP>:<ARBITOR_PORT>", "arbiterOnly": true}
       ]
     }
     ```
   - Marks `_registered = True` on HTTP `200` to avoid repeated calls on every polling tick; resets if either container restarts or the node transitions to `PRIMARY`.

---

## 3. Failover Decision Logic (`PrimaryFailoverManager`)

```mermaid
flowchart TD
    Start["PRIMARY cycle"] --> Starting{"mongo health_status == 'starting'?"}
    Starting -->|Yes| Wait["Reset failure_count; wait"]
    Starting -->|No| Healthy{"Container healthy AND local mongo hello ok=1?"}
    Healthy -->|Yes| Reset["Reset failure_count = 0"]
    Healthy -->|No| Inc["failure_count += 1"]
    Inc --> Thresh{"failure_count >= DB_FAILURE_THRESHOLD?"}
    Thresh -->|No| End1["Wait next tick"]
    Thresh -->|Yes| Cooldown{"Within FAILOVER_COOLDOWN_SECONDS?"}
    Cooldown -->|Yes| End2["Skip restart during cooldown"]
    Cooldown -->|No| Peer{"Peer ping ONLINE AND peer mongo hello ok=1?"}
    Peer -->|No| Skip["Log warning; skip keepalived restart"]
    Peer -->|Yes| Restart["keepalived_manager.restart() -> VIP shifts to Node B"]
```

---

## 4. MongoDB 7.0 Replica-Set Safeguards

Several MongoDB 7.0 operational constraints are handled automatically:

1. **Keyfile Format & Restart Permissions**:
   - MongoDB 7 requires `--keyFile` when `--replSet` and authorization (`MONGO_INITDB_ROOT_*`) are both enabled.
   - Keyfiles only permit base64 characters (`A-Za-z0-9+/=`) and `0400`/`0600` permissions owned by `mongodb`.
   - Both [mongo.yml](../mongo.yml) and [arbitor.yml](../arbitor.yml) remove and recreate `/etc/mongo-keyfile` (avoiding Linux sticky `/tmp` `fs.protected_regular` errors on container restart) with `chown mongodb:mongodb` and `chmod 400`.
2. **PSA Default Write Concern (`code: 103`)**:
   - MongoDB 5+/7 blocks `replSetReconfig` when adding an arbiter changes the implicit default write concern.
   - `MongoReplicaSetManager._ensure_default_write_concern()` checks `getDefaultRWConcern` and, if `defaultWriteConcernSource == "implicit"`, sets `setDefaultRWConcern(defaultWriteConcern={"w": 1})` before reconfiguring so writes continue if one data node goes offline.
3. **Single-Arbiter Enforcement & Two-Step Swap**:
   - MongoDB forbids having two arbiters in `rs0` unless all nodes were started with `allowMultipleArbiters=true`.
   - When adding a new arbiter while an older arbiter exists in `rs0`, both `add_members()` and `swap_arbiter()` perform a two-step reconfig via `_reconfig_with_retry()`: remove old arbiter → add new arbiter.
4. **Fast-Fail TCP Pre-Checks**:
   - PyMongo's `MongoClient` retries server selection for the full `serverSelectionTimeoutMS` even on immediate `ECONNREFUSED`.
   - `is_mongo_uri_reachable()` and `_find_unreachable_members()` use `socket.create_connection` first (skipping names that fail DNS lookup in case Docker-internal hostnames are used) so closed ports fail in milliseconds rather than blocking HTTP requests or wedging `mongod`'s `isSelf` probe.

---

## 5. Logging Strategy

- **Change-Only State Logging**: `VIPMonitor`, `NodeMonitor`, `MongoMonitor`, `PrimaryClusterSync`, and `SecondaryClusterSync` log only on initialization, state changes, or distinct error transitions—eliminating repetitive `INFO` spam on every 2-second poll.
- **Full Timestamps on Every Line**: `RichHandler` is configured with `omit_repeated_times=False` so consecutive logs within the same second always display `YYYY-MM-DD HH:MM:SS`.
- **Live Subprocess Streaming**: `run_logged_command()` streams `docker` and `systemctl` output line-by-line as it runs.
