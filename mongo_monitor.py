from pathlib import Path
import socket
import subprocess
from typing import Any

from pydantic import AliasChoices, BaseModel, Field
from pymongo import MongoClient
from pymongo.errors import OperationFailure, PyMongoError
from pymongo.uri_parser import parse_uri

from command_runner import run_logged_command
from logger import log


def _build_mongo_client_kwargs(
    uri: str,
    timeout_ms: int,
    username: str | None = None,
    password: str | None = None,
    auth_source: str | None = None,
) -> dict[str, object]:
    """Build PyMongo MongoClient keyword args with single-host directConnection."""
    kwargs: dict[str, object] = {
        "serverSelectionTimeoutMS": timeout_ms,
        "connectTimeoutMS": timeout_ms,
        "socketTimeoutMS": timeout_ms,
    }
    try:
        parsed = parse_uri(uri)
    except Exception:
        parsed = None

    if parsed is not None:
        option_keys = {k.lower() for k in parsed["options"]}
        if (
            len(parsed["nodelist"]) == 1
            and parsed["fqdn"] is None
            and "directconnection" not in option_keys
        ):
            kwargs["directConnection"] = True
        if parsed["username"] is None and username:
            kwargs["username"] = username
            if password is not None:
                kwargs["password"] = password
            if auth_source:
                kwargs["authSource"] = auth_source
    elif username:
        kwargs["username"] = username
        if password is not None:
            kwargs["password"] = password
        if auth_source:
            kwargs["authSource"] = auth_source

    return kwargs


class MongoMonitor:
    """Monitors whether the configured MongoDB instance is a writable primary."""

    def __init__(self, uri: str, timeout_ms: int = 1000):
        self.uri = uri
        self.timeout_ms = timeout_ms
        self._client: MongoClient | None = None
        self._is_primary: bool | None = None

    def _parse_uri(self) -> dict | None:
        try:
            return parse_uri(self.uri)
        except Exception:
            return None

    def _build_client_kwargs(self) -> dict[str, object]:
        return _build_mongo_client_kwargs(self.uri, self.timeout_ms)

    def _is_tcp_reachable(self) -> bool:
        """Fail fast on closed ports instead of waiting on PyMongo's retry loop."""
        parsed = self._parse_uri()
        if parsed is None or parsed["fqdn"] is not None or not parsed["nodelist"]:
            return True

        timeout_s = max(self.timeout_ms / 1000.0, 0.1)
        for host, port in parsed["nodelist"]:
            try:
                with socket.create_connection((host, port), timeout=timeout_s):
                    return True
            except OSError:
                continue
        return False

    def _get_client(self) -> MongoClient:
        if self._client is None:
            self._client = MongoClient(self.uri, **self._build_client_kwargs())
        return self._client

    def _mark_unreachable(self, reason: object) -> None:
        if self._is_primary is not False:
            self._is_primary = False
            log.warning(f"MongoDB health check failed: {reason}")

    def is_primary(self) -> bool:
        """Return True if the target MongoDB node reports isWritablePrimary."""
        if not self._is_tcp_reachable():
            self._mark_unreachable(f"TCP connection failed for {self.uri}")
            return False

        try:
            hello = self._get_client().admin.command("hello")
            primary = bool(hello.get("isWritablePrimary", False))
            if self._is_primary != primary:
                self._is_primary = primary
                log.info(f"MongoDB primary status changed: {primary}")
            return primary
        except PyMongoError as exc:
            self._mark_unreachable(exc)
            return False

    def close(self) -> None:
        """Close the underlying MongoDB client if initialized."""
        if self._client is not None:
            self._client.close()
            self._client = None


class MongoContainerManager:
    """Manages starting a Docker container via Compose without duplicating it."""

    def __init__(
        self,
        container_name: str = "mongo",
        compose_file: str | Path = Path(__file__).resolve().parent / "mongo.yml",
        label: str = "Mongo",
    ):
        self.container_name = container_name
        self.label = label
        compose_path = Path(compose_file)
        if not compose_path.is_absolute():
            compose_path = Path(__file__).resolve().parent / compose_path
        self.compose_file = compose_path

    def _inspect_container_running(self) -> bool | None:
        """Return True if running, False if stopped, or None if container doesn't exist."""
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.container_name],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.strip().lower() == "true"

        stderr = result.stderr.strip()
        if "no such object" in stderr.lower() or "no such container" in stderr.lower():
            return None

        raise RuntimeError(stderr or f"Failed to inspect container '{self.container_name}'")

    def start_container(self) -> dict[str, Any]:
        """Start the container if absent or stopped; skip if already running."""
        log.info(f"Checking {self.label} container [{self.container_name}] status...")
        running = self._inspect_container_running()

        if running is True:
            log.info(
                f"{self.label} container [{self.container_name}] already exists and is running"
            )
            return {
                "status": "already_exists",
                "container_name": self.container_name,
                "running": True,
                "created": False,
            }

        if running is False:
            log.info(f"Starting existing {self.label} container [{self.container_name}]...")
            run_logged_command(["docker", "start", self.container_name], timeout=30)
            log.info(f"Started existing {self.label} container [{self.container_name}]")
            return {
                "status": "started",
                "container_name": self.container_name,
                "running": True,
                "created": False,
            }

        if not self.compose_file.is_file():
            raise FileNotFoundError(f"Compose file not found: {self.compose_file}")

        log.info(f"Creating and starting {self.label} container [{self.container_name}]...")
        run_logged_command(
            ["docker", "compose", "-f", str(self.compose_file), "up", "-d"],
            timeout=120,
        )
        log.info(f"Created and started {self.label} container [{self.container_name}]")
        return {
            "status": "created",
            "container_name": self.container_name,
            "running": True,
            "created": True,
        }

    def delete_container(self) -> dict[str, Any]:
        """Force-remove the container if it exists; skip if already absent."""
        log.info(f"Checking {self.label} container [{self.container_name}] status...")
        running = self._inspect_container_running()

        if running is None:
            log.info(f"{self.label} container [{self.container_name}] does not exist")
            return {
                "status": "not_found",
                "container_name": self.container_name,
                "deleted": False,
            }

        log.info(f"Deleting {self.label} container [{self.container_name}]...")
        run_logged_command(["docker", "rm", "-f", self.container_name], timeout=30)
        log.info(f"Deleted {self.label} container [{self.container_name}]")
        return {
            "status": "deleted",
            "container_name": self.container_name,
            "deleted": True,
        }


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

    def _connect(self) -> MongoClient:
        kwargs = _build_mongo_client_kwargs(
            self.uri,
            max(self.timeout_ms, 15000),
            username=self.username,
            password=self.password,
            auth_source=self.auth_source,
        )
        return MongoClient(self.uri, **kwargs)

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
                existing_name = status_doc.get("set", resolved_name)
                log.info(f"Replica set [{existing_name}] is already initialized")
                return {
                    "status": "already_initialized",
                    "rs_name": existing_name,
                    "members": rs_config["members"],
                }
            except OperationFailure as exc:
                not_initialized = (
                    exc.code == 94
                    or "not yet initialized" in str(exc).lower()
                    or "no replset config" in str(exc).lower()
                )
                if not not_initialized:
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
                        existing_name = status_doc.get("set", resolved_name)
                        log.info(f"Replica set [{existing_name}] is already initialized")
                        return {
                            "status": "already_initialized",
                            "rs_name": existing_name,
                            "members": rs_config["members"],
                        }
                    except OperationFailure:
                        raise RuntimeError(
                            "Replica set initialization is already in progress; check member reachability and retry"
                        ) from exc
                raise

            log.info(f"Initialized MongoDB replica set [{resolved_name}]")
            return {
                "status": "initialized",
                "rs_name": resolved_name,
                "members": rs_config["members"],
            }
        finally:
            client.close()

    def add_members(
        self,
        members: list[ReplicaSetMember] | None = None,
    ) -> dict[str, Any]:
        """Add the other Mongo node and arbitor to the initialized replica set."""
        requested_members = self._default_peer_members() if members is None else members
        if not requested_members:
            raise ValueError("At least one member must be provided")

        client = self._connect()
        try:
            try:
                config_resp = client.admin.command("replSetGetConfig")
            except OperationFailure as exc:
                not_initialized = (
                    exc.code == 94
                    or "not yet initialized" in str(exc).lower()
                    or "no replset config" in str(exc).lower()
                )
                if not_initialized:
                    raise ValueError(
                        "Replica set is not initialized yet; call POST /mongo/replica-set first"
                    ) from exc
                raise

            current_config = dict(config_resp["config"])
            current_members = list(current_config.get("members", []))
            existing_hosts = {m["host"] for m in current_members}
            next_id = max((m["_id"] for m in current_members), default=-1) + 1

            added_members: list[dict[str, Any]] = []
            for member in requested_members:
                if member.host in existing_hosts:
                    continue
                existing_hosts.add(member.host)
                added_members.append(self._member_to_doc(next_id, member))
                next_id += 1

            if not added_members:
                log.info(
                    f"Replica set [{current_config['_id']}] already contains all requested members"
                )
                return {
                    "status": "already_configured",
                    "rs_name": current_config["_id"],
                    "members": current_members,
                    "added_members": [],
                }

            unreachable = self._find_unreachable_members(added_members)
            if unreachable:
                raise RuntimeError(
                    "Unreachable replica set member(s): " + ", ".join(unreachable)
                )

            updated_members = current_members + added_members
            updated_config = {
                **current_config,
                "version": int(current_config.get("version", 1)) + 1,
                "members": updated_members,
            }

            log.info(
                f"Reconfiguring replica set [{current_config['_id']}] to add: "
                + ", ".join(m["host"] for m in added_members)
            )
            client.admin.command("replSetReconfig", updated_config)
            log.info(f"Updated MongoDB replica set [{current_config['_id']}]")
            return {
                "status": "updated",
                "rs_name": current_config["_id"],
                "members": updated_members,
                "added_members": added_members,
            }
        finally:
            client.close()
