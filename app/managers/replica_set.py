import socket
import threading
import time
from typing import Any

from pydantic import AliasChoices, BaseModel, Field
from pymongo import MongoClient
from pymongo.errors import OperationFailure

from app.core.logger import log
from app.monitors.mongo import build_mongo_client_kwargs, is_mongo_uri_reachable


class ReplicaSetMember(BaseModel):
    """Single MongoDB replica set member configuration."""

    host: str
    arbiter_only: bool = Field(
        default=False,
        validation_alias=AliasChoices("arbiter_only", "arbiterOnly"),
    )
    priority: int | float | None = None


class ReplicaSetInitRequest(BaseModel):
    """Optional request payload for initializing the replica set with this node."""

    rs_name: str | None = None
    host: str | None = None


class ReplicaSetAddMembersRequest(BaseModel):
    """Optional request payload for adding members to an existing replica set."""

    members: list[ReplicaSetMember] | None = None


def _is_not_initialized_error(exc: OperationFailure) -> bool:
    msg = str(exc).lower()
    return exc.code == 94 or "not yet initialized" in msg or "no replset config" in msg


class MongoReplicaSetManager:
    """Initializes a MongoDB replica set on this node and adds peer/arbitor members."""

    def __init__(
        self,
        uri: str = "mongodb://localhost:27017",
        username: str | None = None,
        password: str | None = None,
        auth_source: str = "admin",
        timeout_ms: int = 5000,
        default_rs_name: str = "rs0",
        self_node_ip: str = "",
        other_node_ip: str = "",
        arbitor_node_ip: str = "",
        mongo_port: int = 27017,
        arbitor_port: int = 27018,
    ):
        self.uri = uri
        self.username = username
        self.password = password
        self.auth_source = auth_source
        self.timeout_ms = timeout_ms
        self.default_rs_name = default_rs_name
        self.self_node_ip = self_node_ip
        self.other_node_ip = other_node_ip
        self.arbitor_node_ip = arbitor_node_ip
        self.mongo_port = mongo_port
        self.arbitor_port = arbitor_port
        self._lock = threading.Lock()

    def _default_self_host(self) -> str:
        if not self.self_node_ip:
            raise ValueError("SELF_NODE_IP is required to initialize the replica set")
        return f"{self.self_node_ip}:{self.mongo_port}"

    def _default_peer_members(self) -> list[ReplicaSetMember]:
        if not self.other_node_ip:
            raise ValueError("OTHER_NODE_IP is required to add peer and arbitor members")

        arbitor_host = self.arbitor_node_ip or self.other_node_ip
        return [
            ReplicaSetMember(host=f"{self.other_node_ip}:{self.mongo_port}"),
            ReplicaSetMember(
                host=f"{arbitor_host}:{self.arbitor_port}",
                arbiter_only=True,
            ),
        ]

    def build_init_config(
        self,
        rs_name: str | None = None,
        host: str | None = None,
    ) -> dict[str, Any]:
        """Build a single-node MongoDB replSetInitiate configuration document."""
        resolved_name = (rs_name or self.default_rs_name).strip()
        if not resolved_name:
            raise ValueError("Replica set name cannot be empty")

        resolved_host = (host or self._default_self_host()).strip()
        if not resolved_host:
            raise ValueError("Primary host cannot be empty")

        return {
            "_id": resolved_name,
            "members": [{"_id": 0, "host": resolved_host}],
        }

    def _member_to_doc(self, member_id: int, member: ReplicaSetMember) -> dict[str, Any]:
        doc: dict[str, Any] = {"_id": member_id, "host": member.host}
        if member.arbiter_only:
            doc["arbiterOnly"] = True
        if member.priority is not None:
            doc["priority"] = member.priority
        return doc

    def _find_unreachable_members(self, member_docs: list[dict[str, Any]]) -> list[str]:
        """Return any resolvable member host:port entries that refuse/time out TCP."""
        unreachable: list[str] = []
        timeout_s = min(max(self.timeout_ms / 1000.0, 0.5), 2.0)
        for doc in member_docs:
            host_port = doc["host"]
            host, _, port_str = host_port.rpartition(":")
            if not host or not port_str.isdigit():
                continue
            port = int(port_str)
            try:
                socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError:
                # Skip names that only resolve inside Docker networks.
                continue
            try:
                with socket.create_connection((host, port), timeout=timeout_s):
                    pass
            except OSError:
                unreachable.append(host_port)
        return unreachable

    def _is_local_mongo_reachable(self) -> bool:
        return is_mongo_uri_reachable(self.uri, min(self.timeout_ms, 1000))

    def _connect(self) -> MongoClient:
        if not self._is_local_mongo_reachable():
            raise RuntimeError(
                f"Local MongoDB is not reachable at {self.uri}; start mongo first"
            )
        kwargs = build_mongo_client_kwargs(
            self.uri,
            max(self.timeout_ms, 15000),
            username=self.username,
            password=self.password,
            auth_source=self.auth_source,
        )
        return MongoClient(self.uri, **kwargs)

    def _already_initialized_response(
        self,
        status_doc: dict[str, Any],
        fallback_name: str,
        members: list[dict[str, Any]],
    ) -> dict[str, Any]:
        existing_name = status_doc.get("set", fallback_name)
        log.info(f"Replica set [{existing_name}] is already initialized")
        return {
            "status": "already_initialized",
            "rs_name": existing_name,
            "members": members,
        }

    def initiate(
        self,
        rs_name: str | None = None,
        host: str | None = None,
    ) -> dict[str, Any]:
        """Initialize the MongoDB replica set with this node if not already initialized."""
        rs_config = self.build_init_config(rs_name=rs_name, host=host)
        resolved_name = rs_config["_id"]

        client = self._connect()
        try:
            try:
                status_doc = client.admin.command("replSetGetStatus")
                return self._already_initialized_response(
                    status_doc, resolved_name, rs_config["members"]
                )
            except OperationFailure as exc:
                if not _is_not_initialized_error(exc):
                    raise

            unreachable = self._find_unreachable_members(rs_config["members"])
            if unreachable:
                raise RuntimeError(
                    "Unreachable replica set member(s): " + ", ".join(unreachable)
                )

            log.info(
                f"Initializing MongoDB replica set [{resolved_name}] with {rs_config['members'][0]['host']}..."
            )
            try:
                client.admin.command("replSetInitiate", rs_config)
            except OperationFailure as exc:
                if exc.code == 23 or "already initialized" in str(exc).lower():
                    try:
                        status_doc = client.admin.command("replSetGetStatus")
                    except OperationFailure:
                        raise RuntimeError(
                            "Replica set initialization is already in progress; check member reachability and retry"
                        ) from exc
                    return self._already_initialized_response(
                        status_doc, resolved_name, rs_config["members"]
                    )
                raise

            log.info(f"Initialized MongoDB replica set [{resolved_name}]")
            return {
                "status": "initialized",
                "rs_name": resolved_name,
                "members": rs_config["members"],
            }
        finally:
            client.close()

    def _ensure_default_write_concern(self, client: MongoClient) -> None:
        """Ensure an explicit cluster write concern before PSA arbiter reconfigs."""
        rw = client.admin.command("getDefaultRWConcern")
        if rw.get("defaultWriteConcernSource", "implicit") == "implicit":
            log.info(
                "Setting cluster-wide defaultWriteConcern={w: 1} before replica set reconfig"
            )
            client.admin.command("setDefaultRWConcern", defaultWriteConcern={"w": 1})

    def _reconfig_with_retry(
        self,
        client: MongoClient,
        build_members,
        max_attempts: int = 10,
        retry_delay: float = 0.5,
    ) -> dict[str, Any]:
        """Apply replSetReconfig, retrying briefly if previous config is committing."""
        for attempt in range(max_attempts):
            cfg = dict(client.admin.command("replSetGetConfig")["config"])
            updated_members = build_members(list(cfg.get("members", [])))
            updated_config = {
                **cfg,
                "version": int(cfg.get("version", 1)) + 1,
                "members": updated_members,
            }
            try:
                client.admin.command("replSetReconfig", updated_config)
                return updated_config
            except OperationFailure as exc:
                msg = str(exc).lower()
                transient = (
                    exc.code in {46, 103}
                    and (
                        "currently running" in msg
                        or "in progress" in msg
                        or "committed" in msg
                    )
                )
                if transient and attempt + 1 < max_attempts:
                    time.sleep(retry_delay)
                    continue
                raise

    def add_members(
        self,
        members: list[ReplicaSetMember] | None = None,
    ) -> dict[str, Any]:
        """Add the other Mongo node and arbitor to the initialized replica set."""
        requested_members = self._default_peer_members() if members is None else members
        if not requested_members:
            raise ValueError("At least one member must be provided")

        with self._lock:
            client = self._connect()
            try:
                try:
                    config_resp = client.admin.command("replSetGetConfig")
                except OperationFailure as exc:
                    if _is_not_initialized_error(exc):
                        raise ValueError(
                            "Replica set is not initialized yet; call POST /mongo/replica-set first"
                        ) from exc
                    raise

                current_config = dict(config_resp["config"])
                current_members = list(current_config.get("members", []))
                existing_hosts = {m["host"] for m in current_members}

                new_member_requests: list[ReplicaSetMember] = []
                for member in requested_members:
                    if member.host in existing_hosts:
                        continue
                    existing_hosts.add(member.host)
                    new_member_requests.append(member)

                if not new_member_requests:
                    log.info(
                        f"Replica set [{current_config['_id']}] already contains all requested members"
                    )
                    return {
                        "status": "already_configured",
                        "rs_name": current_config["_id"],
                        "members": current_members,
                        "added_members": [],
                    }

                next_id = max((m["_id"] for m in current_members), default=-1) + 1
                added_preview = [
                    self._member_to_doc(next_id + idx, member)
                    for idx, member in enumerate(new_member_requests)
                ]

                unreachable = self._find_unreachable_members(added_preview)
                if unreachable:
                    raise RuntimeError(
                        "Unreachable replica set member(s): " + ", ".join(unreachable)
                    )

                adding_arbiter = any(m.arbiter_only for m in new_member_requests)
                if adding_arbiter:
                    self._ensure_default_write_concern(client)

                existing_arbiters = [
                    m["host"] for m in current_members if m.get("arbiterOnly")
                ]
                if adding_arbiter and existing_arbiters:
                    log.info(
                        f"Removing previous arbiter(s) from [{current_config['_id']}]: "
                        + ", ".join(existing_arbiters)
                    )
                    existing_arbiter_set = set(existing_arbiters)
                    self._reconfig_with_retry(
                        client,
                        lambda members_list: [
                            m for m in members_list if m["host"] not in existing_arbiter_set
                        ],
                    )

                log.info(
                    f"Reconfiguring replica set [{current_config['_id']}] to add: "
                    + ", ".join(m.host for m in new_member_requests)
                )
                added_members: list[dict[str, Any]] = []

                def _append_new_members(
                    members_list: list[dict[str, Any]],
                ) -> list[dict[str, Any]]:
                    nonlocal added_members
                    present = {m["host"] for m in members_list}
                    base_id = max((m["_id"] for m in members_list), default=-1) + 1
                    added_members = []
                    for member in new_member_requests:
                        if member.host in present:
                            continue
                        present.add(member.host)
                        added_members.append(self._member_to_doc(base_id, member))
                        base_id += 1
                    return members_list + added_members

                updated_config = self._reconfig_with_retry(client, _append_new_members)
                log.info(f"Updated MongoDB replica set [{current_config['_id']}]")
                return {
                    "status": "updated",
                    "rs_name": current_config["_id"],
                    "members": updated_config["members"],
                    "added_members": added_members,
                }
            finally:
                client.close()

    def swap_arbiter(self, old_arbiter_host: str, new_arbiter_host: str) -> str:
        """If old_arbiter_host is in RS, remove it and add new_arbiter_host safely."""
        if old_arbiter_host == new_arbiter_host:
            return "absent"

        with self._lock:
            client = self._connect()
            try:
                try:
                    config_resp = client.admin.command("replSetGetConfig")
                except OperationFailure as exc:
                    if _is_not_initialized_error(exc):
                        return "not_initialized"
                    raise

                current_config = dict(config_resp["config"])
                current_members = list(current_config.get("members", []))
                if not any(m["host"] == old_arbiter_host for m in current_members):
                    return "absent"

                if self._find_unreachable_members([{"host": new_arbiter_host}]):
                    return "new_arbiter_unreachable"

                remaining_voting = {
                    m["host"]
                    for m in current_members
                    if m["host"] != old_arbiter_host and m.get("votes", 1) > 0
                }
                if not remaining_voting:
                    return "deferred"

                status_doc = client.admin.command("replSetGetStatus")
                healthy_remaining = sum(
                    1
                    for m in status_doc.get("members", [])
                    if m.get("name") in remaining_voting and m.get("health") == 1
                )
                required_quorum = (len(remaining_voting) // 2) + 1
                if healthy_remaining < required_quorum:
                    return "deferred"

                self._ensure_default_write_concern(client)
                log.info(
                    f"Removing this node's arbitor [{old_arbiter_host}] from replica set [{current_config['_id']}]..."
                )
                self._reconfig_with_retry(
                    client,
                    lambda members_list: [
                        m for m in members_list if m["host"] != old_arbiter_host
                    ],
                )

                log.info(
                    f"Adding other node's arbitor [{new_arbiter_host}] to replica set [{current_config['_id']}]..."
                )

                def _add_new_arbiter(
                    members_list: list[dict[str, Any]],
                ) -> list[dict[str, Any]]:
                    if any(m["host"] == new_arbiter_host for m in members_list):
                        return members_list
                    next_id = max((m["_id"] for m in members_list), default=-1) + 1
                    return members_list + [
                        {"_id": next_id, "host": new_arbiter_host, "arbiterOnly": True}
                    ]

                self._reconfig_with_retry(client, _add_new_arbiter)
                return "swapped"
            finally:
                client.close()
