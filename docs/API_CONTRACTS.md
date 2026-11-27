# API Contracts

When the local node holds the VIP (`NodeRole.PRIMARY`), `ha-agent` runs an embedded FastAPI + Uvicorn HTTP server on `WEB_SERVER_HOST:WEB_SERVER_PORT` (default `0.0.0.0:8000`). On `SECONDARY` nodes, the HTTP server is stopped.

---

## Summary of Endpoints

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/` | Basic service metadata |
| `GET` | `/health` | Live VIP presence, local MongoDB primary status, and overall node health |
| `POST` | `/mongo/start` | Idempotently start/create the `mongo` container |
| `DELETE` | `/mongo` | Gracefully stop and remove the `mongo` container (preserving data volumes) |
| `POST` | `/mongo/replica-set` | Initialize MongoDB replica set with this node only |
| `POST` | `/mongo/replica-set/members` | Add peer MongoDB node and arbiter to the replica set |
| `POST` | `/arbitor/start` | Idempotently start/create the `arbitor` container |
| `DELETE` | `/arbitor` | Gracefully stop and remove the `arbitor` container (preserving data volumes) |
| `POST` | `/keepalived/restart` | Restart the `keepalived` systemd service |

---

## Error Contract

All management endpoints (`POST /mongo/*`, `DELETE /mongo`, `POST /arbitor/*`, `DELETE /arbitor`, `POST /keepalived/restart`) map exceptions uniformly via `execute_action()`:

| HTTP Status | Trigger | Response Body |
| :--- | :--- | :--- |
| `400 Bad Request` | Invalid request or precondition (`ValueError`, e.g. empty members, missing `SELF_NODE_IP`/`OTHER_NODE_IP`, replica set not yet initialized) | `{"detail": "<reason>"}` |
| `500 Internal Server Error` | Subprocess/Docker/systemd failure, unreachable MongoDB, or PyMongo `OperationFailure` | `{"detail": "<error output or message>"}` |

---

## Endpoint Specifications

### 1. Service Status — `GET /`

**Response `200 OK`**
```json
{
  "status": "ok",
  "service": "ha-agent"
}
```

---

### 2. Health Check — `GET /health`

Evaluates live VIP assignment (`VIPMonitor.check_vip()`) and local MongoDB writable primary status (`MongoMonitor.is_primary()`). Uses a fast TCP reachability pre-check so closed ports return immediately instead of blocking on PyMongo server selection.

**Response `200 OK`**
- `"status"` is `"healthy"` if and only if both `is_vip_present` and `is_mongo_primary` are `true`; otherwise `"unhealthy"` (still HTTP `200`).

```json
{
  "status": "healthy",
  "is_vip_present": true,
  "is_mongo_primary": true
}
```

```bash
curl -s http://localhost:8000/health | jq
```

---

### 3. Start Mongo Container — `POST /mongo/start`

Idempotently ensures container `MONGO_CONTAINER_NAME` (`mongo`) is running:
- Already running → no-op (`"status": "already_exists"`, `"created": false`)
- Exists but stopped → runs `docker start mongo` (`"status": "started"`, `"created": false`)
- Missing → runs `docker compose -f mongo.yml up -d` (`"status": "created"`, `"created": true`)

**Response `200 OK`**
```json
{
  "status": "created",
  "container_name": "mongo",
  "running": true,
  "created": true
}
```

```bash
curl -s -X POST http://localhost:8000/mongo/start | jq
```

---

### 4. Delete Mongo Container — `DELETE /mongo`

Gracefully stops (`docker stop mongo` if running) and removes only the container (`docker rm mongo` without `-v`), preserving the `mongo_data` named volume and `/data/db` contents.

**Response `200 OK`**
- Removed:
```json
{
  "status": "deleted",
  "container_name": "mongo",
  "deleted": true,
  "volume_preserved": true
}
```
- Already absent:
```json
{
  "status": "not_found",
  "container_name": "mongo",
  "deleted": false,
  "volume_preserved": true
}
```

```bash
curl -s -X DELETE http://localhost:8000/mongo | jq
```

---

### 5. Initialize Replica Set (Single Node) — `POST /mongo/replica-set`

Initializes the replica set with **only this node** (`_id: 0`). Safe to call before the secondary node or arbiter exist.

**Request Body (optional)**
```json
{
  "rs_name": "rs0",
  "host": "192.168.6.251:27017"
}
```
- Both fields are optional; defaults to `MONGO_REPLICA_SET_NAME` (`"rs0"`) and `"{SELF_NODE_IP}:{MONGO_PORT}"`.
- Empty request body is supported.

**Response `200 OK`**
- Newly initialized:
```json
{
  "status": "initialized",
  "rs_name": "rs0",
  "members": [
    {"_id": 0, "host": "192.168.6.251:27017"}
  ]
}
```
- Already active (`replSetGetStatus` succeeded):
```json
{
  "status": "already_initialized",
  "rs_name": "rs0",
  "members": [
    {"_id": 0, "host": "192.168.6.251:27017"}
  ]
}
```

```bash
curl -s -X POST http://localhost:8000/mongo/replica-set | jq
```

---

### 6. Add Replica-Set Members — `POST /mongo/replica-set/members`

Adds peer data node(s) and arbiter to an already initialized replica set via `replSetReconfig`.
- Automatically sets `defaultWriteConcern: {w: 1}` if `defaultWriteConcernSource == "implicit"` when adding an arbiter.
- If another arbiter is already present in `rs0`, safely removes the old arbiter first and then adds the new arbiter.
- Verifies TCP reachability of new members before reconfiguring.

**Request Body (optional)**
```json
{
  "members": [
    {"host": "192.168.6.252:27017"},
    {"host": "192.168.6.252:27018", "arbiterOnly": true}
  ]
}
```
- Accepts both `arbiterOnly` and `arbiter_only`, plus optional `priority` (`int | float`).
- If omitted, defaults to `OTHER_NODE_IP:MONGO_PORT` and `(ARBITOR_NODE_IP or OTHER_NODE_IP):ARBITOR_PORT` (`arbiterOnly: true`).

**Response `200 OK`**
- Updated:
```json
{
  "status": "updated",
  "rs_name": "rs0",
  "members": [
    {"_id": 0, "host": "192.168.6.251:27017"},
    {"_id": 1, "host": "192.168.6.252:27017"},
    {"_id": 2, "host": "192.168.6.252:27018", "arbiterOnly": true}
  ],
  "added_members": [
    {"_id": 1, "host": "192.168.6.252:27017"},
    {"_id": 2, "host": "192.168.6.252:27018", "arbiterOnly": true}
  ]
}
```
- All requested hosts already present:
```json
{
  "status": "already_configured",
  "rs_name": "rs0",
  "members": [...],
  "added_members": []
}
```

```bash
curl -s -X POST http://localhost:8000/mongo/replica-set/members | jq
```

---

### 7. Start Arbitor Container — `POST /arbitor/start`

Idempotently starts or creates container `ARBITOR_CONTAINER_NAME` (`arbitor`) using `ARBITOR_COMPOSE_FILE` (`arbitor.yml`, host port `27018:27017`).

**Response `200 OK`**
```json
{
  "status": "created",
  "container_name": "arbitor",
  "running": true,
  "created": true
}
```

```bash
curl -s -X POST http://localhost:8000/arbitor/start | jq
```

---

### 8. Delete Arbitor Container — `DELETE /arbitor`

Gracefully stops (`docker stop arbitor` if running) and removes only the `arbitor` container (`docker rm arbitor` without `-v`), preserving `arbitor_data`.

**Response `200 OK`**
```json
{
  "status": "deleted",
  "container_name": "arbitor",
  "deleted": true,
  "volume_preserved": true
}
```

```bash
curl -s -X DELETE http://localhost:8000/arbitor | jq
```

---

### 9. Restart Keepalived — `POST /keepalived/restart`

Restarts `KEEPALIVED_SERVICE_NAME` (`keepalived`) via `systemctl restart keepalived` (or `sudo -n systemctl restart keepalived` when running as non-root unless overridden via `KEEPALIVED_USE_SUDO`).

**Response `200 OK`**
```json
{
  "status": "restarted",
  "service_name": "keepalived"
}
```

```bash
curl -s -X POST http://localhost:8000/keepalived/restart | jq
```
