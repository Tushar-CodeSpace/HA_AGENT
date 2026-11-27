# Deployment Guide

This guide walks through deploying `ha-agent` from scratch across a two-node Linux cluster (`PRIMARY` + `SECONDARY` with floating VIP and MongoDB 7 PSA replica set).

---

## 1. Prerequisites & Network Ports

Both cluster nodes must share a Layer-2 subnet capable of Keepalived VRRP failover and direct TCP/ICMP connectivity.

### Host Software Requirements
- **OS**: Linux with `systemd`
- **Python**: `>= 3.12` and [`uv`](https://docs.astral.sh/uv/)
- **Containers**: Docker Engine + Docker Compose v2 (`docker compose`)
- **System Networking**: `iproute2` (`ip`), `iputils-ping` (`ping`), `keepalived`
- **Process Manager**: Node.js + PM2 (used by [ecosystem.config.js](../ecosystem.config.js))

### Firewall / Port Matrix

| Protocol / Port | Variable / Source | Direction | Purpose |
| :--- | :--- | :--- | :--- |
| **VRRP (IP proto 112)** | Keepalived | Node A ↔ Node B | Virtual IP (`VIP_ADDRESS`) election & heartbeats |
| **ICMP Echo** | `NodeMonitor` | Node A ↔ Node B | Peer reachability monitoring |
| **`8000/tcp`** | `WEB_SERVER_PORT` | Secondary / Admin → Primary | Embedded FastAPI API & secondary registration |
| **`27017/tcp`** | `MONGO_PORT` | Node A ↔ Node B (+ Clients) | MongoDB 7 data member traffic & health probes |
| **`27018/tcp`** | `ARBITOR_PORT` | Primary ↔ Secondary | MongoDB 7 arbiter voting traffic |

---

## 2. Host Preparation & Keepalived Setup

`keepalived` runs as a host `systemd` service and owns the Virtual IP (`VIP_ADDRESS`). `ha-agent` does **not** write `/etc/keepalived/keepalived.conf`; configure Keepalived on each host before starting the agent.

### `/etc/keepalived/keepalived.conf`

Both nodes intentionally use `state BACKUP` with `nopreempt` so a recovering or restarted node does not forcibly reclaim the VIP until needed. Adjust `router_id`, `interface`, `priority`, and `auth_pass` per host:

**Node A (`nido-NUC13ANHi5` — e.g. `192.168.6.251`, interface `enp87s0`, higher priority `150`)**
```text
global_defs {
    router_id SERVER_250
}

vrrp_instance VI_1 {
    state BACKUP
    interface enp87s0
    virtual_router_id 51
    priority 150
    nopreempt
    advert_int 1
    authentication {
        auth_type PASS
        auth_pass 12345
    }
    virtual_ipaddress {
        192.168.6.10/24
    }
}
```

**Node B (`nido-minipc` — e.g. `192.168.6.252`, interface `enp3s0`, priority `100`)**
```text
global_defs {
    router_id SERVER_251
}

vrrp_instance VI_1 {
    state BACKUP
    interface enp3s0
    virtual_router_id 51
    priority 100
    nopreempt
    advert_int 1
    authentication {
        auth_type PASS
        auth_pass 12345
    }
    virtual_ipaddress {
        192.168.6.10/24
    }
}
```

Enable and start Keepalived on both nodes:
```bash
sudo systemctl enable --now keepalived
ip -o addr show | grep 192.168.6.10
```

### Permissions
- If running PM2 as `root` (`sudo pm2 ...`), `ha-agent` auto-detects `geteuid() == 0` and executes `docker` and `systemctl restart keepalived` directly.
- If running PM2 as a non-root user:
  1. Add the user to the `docker` group (`sudo usermod -aG docker <user>`).
  2. Allow passwordless restart for `keepalived` via `sudo visudo`:
     ```text
     <user> ALL=(root) NOPASSWD: /usr/bin/systemctl restart keepalived
     ```

---

## 3. Application Deployment (Both Nodes)

Run the following steps on **both** Node A and Node B:

### 3.1 Clone & Install Dependencies
```bash
git clone <your-repo-url> /data/ha_test_lab/ha_agent
cd /data/ha_test_lab/ha_agent

uv sync
```

### 3.2 Pre-Pull the MongoDB Image
Pre-pulling `mongo:7` avoids startup delays during initial replica-set convergence:
```bash
docker compose -f mongo.yml pull
```

### 3.3 Configure Environment & Credentials
Copy [.env.example](../.env.example) to `.env` on each node:
```bash
cp .env.example .env
```

Set matching cluster settings and per-node IPs in `.env`:

| Key | Node A Value | Node B Value |
| :--- | :--- | :--- |
| `VIP_ADDRESS` | `192.168.6.10` | `192.168.6.10` |
| `SELF_NODE_IP` | `192.168.6.251` | `192.168.6.252` |
| `OTHER_NODE_IP` | `192.168.6.252` | `192.168.6.251` |
| `PING_INTERVAL` | `2` | `2` |
| `DB_FAILURE_THRESHOLD` | `3` | `3` |
| `FAILOVER_COOLDOWN_SECONDS` | `30` | `30` |
| `WEB_SERVER_PORT` | `8000` | `8000` |
| `MONGO_USERNAME` | `nido` | `nido` |
| `MONGO_PASSWORD` | `nido@123` | `nido@123` |

> **Credential & Keyfile Consistency**: Keep `MONGO_USERNAME` / `MONGO_PASSWORD` in `.env` aligned with `MONGO_INITDB_ROOT_USERNAME` / `MONGO_INITDB_ROOT_PASSWORD` in [mongo.yml](../mongo.yml), and ensure `MONGO_KEYFILE_SECRET` matches across [mongo.yml](../mongo.yml) and [arbitor.yml](../arbitor.yml) on both hosts (base64 characters `A-Za-z0-9+/=` only).

---

## 4. Starting & Persisting the Service

Use [ecosystem.config.js](../ecosystem.config.js) with PM2 so `.venv/bin/python` runs `main.py` directly in single-instance `fork` mode. Start on Node A (`PRIMARY`) and Node B (`SECONDARY`):

```bash
cd /data/ha_test_lab/ha_agent
sudo pm2 start ecosystem.config.js
sudo pm2 save
sudo pm2 startup
```

### Cold-Start Convergence Sequence

```mermaid
flowchart LR
    Step1["1. Keepalived assigns VIP to Node A"] --> Step2["2. Node A starts API, mongo, and rs0"]
    Step2 --> Step3["3. Node B starts mongo and arbitor"]
    Step3 --> Step4["4. Node B POSTs /mongo/replica-set/members"]
    Step4 --> Step5["5. Healthy 3-member PSA cluster"]
```

Tail logs on both nodes until convergence completes:
```bash
sudo pm2 logs ha-agent
```

Expected milestones:
- **Node A (`PRIMARY`)**: `Node role determined: PRIMARY`, `Embedded web server started on http://0.0.0.0:8000`, `Primary Mongo container [mongo] is healthy`, `Initialized MongoDB replica set [rs0]`.
- **Node B (`SECONDARY`)**: `Node role determined: SECONDARY`, `Secondary containers are healthy (mongo=healthy, arbitor=healthy)`, `Registered secondary containers with primary agent`.

---

## 5. Post-Deployment Verification & Failover Drill

### 5.1 Verify Cluster State
Run on Node A (`PRIMARY`):
```bash
# 1. Agent HTTP health
curl -s http://localhost:8000/health | jq

# 2. Replica-set status (1 PRIMARY, 1 SECONDARY, 1 ARBITER)
docker exec -it mongo mongosh -u nido -p 'nido@123' --authenticationDatabase admin \
  --eval 'rs.status().members.map(m => ({name: m.name, stateStr: m.stateStr, health: m.health}))'
```

### 5.2 Optional Failover Verification Drill
1. Stop MongoDB on Node A:
   ```bash
   curl -s -X DELETE http://192.168.6.251:8000/mongo | jq
   ```
2. Observe Node A logs: after `DB_FAILURE_THRESHOLD` checks (~6 seconds with `PING_INTERVAL=2`), `PrimaryFailoverManager` verifies Node B is healthy and restarts `keepalived`.
3. Confirm the VIP (`192.168.6.10`) moves to Node B (`ip -o addr show` on Node B), Node B's `mongo` transitions to `PRIMARY` in `rs0`, and Node B swaps the arbiter to Node A's arbiter (`192.168.6.251:27018`) once Node A rejoins as `SECONDARY`.

---

## 6. Rolling Upgrade Procedure

To update `ha-agent` without dropping cluster availability:

1. **Upgrade the `SECONDARY` node first**:
   ```bash
   cd /data/ha_test_lab/ha_agent
   git pull
   uv sync
   .venv/bin/python -m unittest discover -s tests -v
   sudo pm2 restart ha-agent
   ```
2. Confirm the `SECONDARY` reports healthy in `sudo pm2 logs ha-agent` and `rs.status()`.
3. **Upgrade the `PRIMARY` node** using the same commands (`git pull`, `uv sync`, unit tests, `sudo pm2 restart ha-agent`). Restarting `ha-agent` does **not** stop running Docker containers (`mongo` / `arbitor`) or release the Keepalived VIP.
