# Operations & Runbook

This guide covers node deployment, PM2 management, Docker Compose configuration, verification, and troubleshooting.

---

## 1. Node Configuration

Copy [.env.example](../.env.example) to `.env` on each node and adjust `SELF_NODE_IP` and `OTHER_NODE_IP` accordingly:

**Node A (e.g. `192.168.6.251`)**
```dotenv
VIP_ADDRESS=192.168.6.10
SELF_NODE_IP=192.168.6.251
OTHER_NODE_IP=192.168.6.252
PING_INTERVAL=2
PING_FAILURE_THRESHOLD=3
DB_FAILURE_THRESHOLD=3
FAILOVER_COOLDOWN_SECONDS=30
WEB_SERVER_PORT=8000
MONGO_USERNAME=nido
MONGO_PASSWORD=nido@123
```

**Node B (e.g. `192.168.6.252`)**
```dotenv
VIP_ADDRESS=192.168.6.10
SELF_NODE_IP=192.168.6.252
OTHER_NODE_IP=192.168.6.251
PING_INTERVAL=2
PING_FAILURE_THRESHOLD=3
DB_FAILURE_THRESHOLD=3
FAILOVER_COOLDOWN_SECONDS=30
WEB_SERVER_PORT=8000
MONGO_USERNAME=nido
MONGO_PASSWORD=nido@123
```

---

## 2. Permissions

`ha-agent` executes:
- `ip -o addr show` and `ping` (unprivileged)
- `docker` / `docker compose` (requires `root` or membership in the `docker` group)
- `systemctl restart keepalived` (requires `root`, or passwordless `sudo` for non-root users because `KeepalivedManager` invokes `sudo -n`)

If running PM2 as a non-root user, grant passwordless sudo for restarting Keepalived:
```text
<user> ALL=(root) NOPASSWD: /usr/bin/systemctl restart keepalived
```

---

## 3. Running with PM2

[ecosystem.config.js](../ecosystem.config.js) launches `main.py` using `.venv/bin/python` in single-instance `fork` mode:

```bash
# Install Python dependencies first
uv sync

# Start via PM2 (as root if managing systemd/docker directly)
sudo pm2 start ecosystem.config.js
sudo pm2 save
sudo pm2 logs ha-agent
```

Reload after pulling code changes:
```bash
git pull
uv sync
sudo pm2 restart ha-agent
```

---

## 4. Docker Compose Services

- **[mongo.yml](../mongo.yml)**:
  - Container: `mongo` (`mongo:7`), port `27017:27017`
  - Volume: `mongo_data:/data/db`
  - Network: `mongo_network`
  - Entrypoint generates `/etc/mongo-keyfile` (`0400`, owned by `mongodb`) and starts `mongod --bind_ip_all --wiredTigerCacheSizeGB 4 --replSet rs0 --keyFile /etc/mongo-keyfile`
  - Healthcheck: `mongosh --quiet -u nido -p 'nido@123' --authenticationDatabase admin --eval 'db.adminCommand({ ping: 1 }).ok' | grep 1`
- **[arbitor.yml](../arbitor.yml)**:
  - Container: `arbitor` (`mongo:7`), host port `27018:27017`
  - Volume: `arbitor_data:/data/db`
  - Network: `mongo_network`
  - Entrypoint generates the matching `/etc/mongo-keyfile` and starts `mongod --bind_ip_all --replSet rs0 --keyFile /etc/mongo-keyfile`
  - Healthcheck: `mongosh --quiet --eval 'db.hello().ok' | grep 1`

> **Important**: `MONGO_KEYFILE_SECRET` must use valid base64 characters (`A-Z`, `a-z`, `0-9`, `+`, `/`, `=`) and match across all nodes and arbiters.

---

## 5. Verification Commands

```bash
# Check VIP assignment
ip -o addr show | grep 192.168.6.10

# Check local containers
docker ps -a

# Query embedded API on the PRIMARY node
curl -s http://localhost:8000/health | jq

# Inspect replica set members & state inside MongoDB
docker exec -it mongo mongosh -u nido -p 'nido@123' --authenticationDatabase admin --eval 'rs.status().members.map(m => ({name: m.name, stateStr: m.stateStr, health: m.health}))'
```

---

## 6. Troubleshooting

| Symptom | Cause | Resolution |
| :--- | :--- | :--- |
| `/usr/bin/bash: cannot execute binary file` in PM2 error log | PM2 started a binary using default `bash` interpreter instead of `ecosystem.config.js` | `pm2 delete ha-agent && pm2 start ecosystem.config.js` |
| `Found orphan containers ([mongo])` when Compose runs `arbitor.yml` | Both `mongo.yml` and `arbitor.yml` share the same Compose project directory to share `mongo_network` | Harmless warning; do **not** run `docker compose down --remove-orphans` unless removing both |
| `MongoServerError[NotYetInitialized]` after earlier error | `SELF_NODE_IP` / `OTHER_NODE_IP` wasn't reachable from inside `mongod` during `replSetInitiate` | Verify `SELF_NODE_IP` and `OTHER_NODE_IP` in `.env` match real host IPs reachable across nodes |
| `sudo: a password is required` on `/keepalived/restart` | Running as non-root without `NOPASSWD` sudoers entry for `systemctl restart keepalived` | Run PM2 as `root` or add `NOPASSWD` sudoers rule; set `KEEPALIVED_USE_SUDO=false` only when running as `root` |
| Changes to `.env` or code not reflected in API | Running `ha-agent` process started before the edit | Restart the process (`sudo pm2 restart ha-agent` or restart `uv run main.py`) |
