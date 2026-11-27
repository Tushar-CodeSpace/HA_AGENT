import json
from typing import Any
import urllib.error
import urllib.request

from app.core.logger import log
from app.managers.container import ContainerHealth, DockerContainerManager
from app.managers.replica_set import MongoReplicaSetManager


class _ContainerSyncBase:
    """Shared container health check, startup, and change-only logging helpers."""

    def __init__(self) -> None:
        self._last_state: str | None = None

    def reset(self) -> None:
        """Reset cached state tracking on role transitions."""
        self._last_state = None

    def _set_state(
        self,
        state: str,
        message: str | None = None,
        warn: bool = False,
    ) -> None:
        if self._last_state != state:
            self._last_state = state
            if message:
                if warn:
                    log.warning(message)
                else:
                    log.info(message)

    def _ensure_container_running(
        self,
        manager: DockerContainerManager,
        role_label: str,
    ) -> ContainerHealth:
        health = manager.get_health()
        if not health.running:
            self._on_container_restarted()
            action = "Starting stopped" if health.exists else "Spinning up missing"
            log.info(
                f"{action} {manager.label} container [{manager.container_name}] on {role_label}..."
            )
            manager.start_container()
            health = manager.get_health()
        return health

    def _on_container_restarted(self) -> None:
        """Hook for subclasses to invalidate cached registration state."""


class PrimaryClusterSync(_ContainerSyncBase):
    """Ensures local mongo is healthy/RS-ready and replaces any local arbitor with peer's."""

    def __init__(
        self,
        mongo_container: DockerContainerManager,
        replica_set_manager: MongoReplicaSetManager | None = None,
        arbitor_container: DockerContainerManager | None = None,
    ):
        super().__init__()
        self.mongo_container = mongo_container
        self.replica_set_manager = replica_set_manager
        self.arbitor_container = arbitor_container
        self._replica_set_ready = False
        self._arbitor_reconciled = False
        self._arbitor_wait_state: str | None = None

    def reset(self) -> None:
        """Reset cached health and replica-set initialization state."""
        super().reset()
        self._replica_set_ready = False
        self._arbitor_reconciled = False
        self._arbitor_wait_state = None

    def _on_container_restarted(self) -> None:
        self._replica_set_ready = False
        self._arbitor_reconciled = False

    def _reconcile_arbitor_on_primary(self) -> None:
        rs_mgr = self.replica_set_manager
        if (
            not self._arbitor_reconciled
            and rs_mgr is not None
            and rs_mgr.self_node_ip
        ):
            other_host = rs_mgr.arbitor_node_ip or rs_mgr.other_node_ip
            if other_host:
                self_arbiter = f"{rs_mgr.self_node_ip}:{rs_mgr.arbitor_port}"
                other_arbiter = f"{other_host}:{rs_mgr.arbitor_port}"
                try:
                    status = rs_mgr.swap_arbiter(self_arbiter, other_arbiter)
                except Exception as exc:
                    if self._arbitor_wait_state != f"error:{exc}":
                        self._arbitor_wait_state = f"error:{exc}"
                        log.warning(f"Failed to swap arbitor on PRIMARY: {exc}")
                    return

                if status in {"deferred", "new_arbiter_unreachable"}:
                    if self._arbitor_wait_state != status:
                        self._arbitor_wait_state = status
                        log.info(
                            f"Waiting to replace arbitor [{self_arbiter}] with [{other_arbiter}] ({status})"
                        )
                    return

                self._arbitor_wait_state = None
                self._arbitor_reconciled = True
                if status == "swapped":
                    log.info(
                        f"Replaced this node's arbitor [{self_arbiter}] with [{other_arbiter}] in replica set"
                    )
            else:
                self._arbitor_reconciled = True

        if self.arbitor_container is None:
            return
        try:
            arbitor_health = self.arbitor_container.get_health()
        except Exception as exc:
            log.warning(f"Failed to inspect arbitor container on PRIMARY: {exc}")
            return

        if arbitor_health.exists:
            log.info("Removing this node's Arbitor container on PRIMARY...")
            self.arbitor_container.delete_container()

    def ensure_mongo(self) -> str:
        """Check local mongo health, spin it up if needed, and initiate replica set."""
        try:
            health = self._ensure_container_running(self.mongo_container, "PRIMARY")
        except Exception as exc:
            self._replica_set_ready = False
            self._set_state(
                f"container_error:{exc}",
                f"Failed to check/start primary mongo container: {exc}",
                warn=True,
            )
            return "container_error"

        if not health.healthy:
            self._replica_set_ready = False
            self._set_state(
                f"waiting:{health.health_status}",
                f"Waiting for primary mongo container to become healthy (mongo={health.health_status})",
                warn=health.health_status == "unhealthy",
            )
            return "waiting_health"

        if self.replica_set_manager is not None and not self._replica_set_ready:
            try:
                result = self.replica_set_manager.initiate()
                self._replica_set_ready = True
                status = result.get("status", "ok")
                self._set_state(
                    "healthy_rs",
                    f"Primary mongo is healthy and replica set ready ({status})",
                )
            except Exception as exc:
                self._set_state(
                    f"rs_init_error:{exc}",
                    f"Primary mongo is healthy but replica set initialization failed: {exc}",
                    warn=True,
                )
                return "rs_init_error"
            self._reconcile_arbitor_on_primary()
            return "healthy"

        self._reconcile_arbitor_on_primary()
        self._set_state(
            "healthy",
            f"Primary {self.mongo_container.label} container [{self.mongo_container.container_name}] is healthy",
        )
        return "healthy"


class SecondaryClusterSync(_ContainerSyncBase):
    """Ensures local mongo & arbitor are healthy on SECONDARY and registers them."""

    def __init__(
        self,
        mongo_container: DockerContainerManager,
        arbitor_container: DockerContainerManager,
        primary_agent_url: str,
        self_node_ip: str = "",
        mongo_port: int = 27017,
        arbitor_port: int = 27018,
        request_timeout: float = 30.0,
    ):
        super().__init__()
        self.mongo_container = mongo_container
        self.arbitor_container = arbitor_container
        self.primary_agent_url = primary_agent_url.rstrip("/")
        self.self_node_ip = self_node_ip
        self.mongo_port = mongo_port
        self.arbitor_port = arbitor_port
        self.request_timeout = request_timeout
        self._registered = False

    def reset(self) -> None:
        """Reset registration tracking (e.g., when transitioning to PRIMARY)."""
        super().reset()
        self._registered = False

    def _on_container_restarted(self) -> None:
        self._registered = False

    def _build_register_payload(self) -> bytes | None:
        if not self.self_node_ip:
            return None
        body = {
            "members": [
                {"host": f"{self.self_node_ip}:{self.mongo_port}"},
                {"host": f"{self.self_node_ip}:{self.arbitor_port}", "arbiterOnly": True},
            ]
        }
        return json.dumps(body).encode("utf-8")

    def _register_with_primary(self) -> dict[str, Any]:
        if not self.primary_agent_url:
            raise RuntimeError("Primary agent URL is not configured")

        url = f"{self.primary_agent_url}/mongo/replica-set/members"
        payload = self._build_register_payload()
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")

        with urllib.request.urlopen(req, timeout=self.request_timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def ensure_synced(self) -> str:
        """Check local mongo/arbitor health, spin up if absent, and register on primary."""
        try:
            mongo_health = self._ensure_container_running(
                self.mongo_container, "SECONDARY"
            )
            arbitor_health = self._ensure_container_running(
                self.arbitor_container, "SECONDARY"
            )
        except Exception as exc:
            self._registered = False
            self._set_state(
                f"container_error:{exc}",
                f"Failed to check/start secondary containers: {exc}",
                warn=True,
            )
            return "container_error"

        if not (mongo_health.healthy and arbitor_health.healthy):
            self._registered = False
            self._set_state(
                f"waiting:{mongo_health.health_status}:{arbitor_health.health_status}",
                (
                    f"Waiting for secondary containers to become healthy "
                    f"(mongo={mongo_health.health_status}, arbitor={arbitor_health.health_status})"
                ),
            )
            return "waiting_health"

        if self._registered:
            return "already_registered"

        try:
            result = self._register_with_primary()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            self._set_state(
                f"register_http_error:{exc.code}:{detail}",
                f"Primary agent rejected replica-set member registration ({exc.code}): {detail}",
                warn=True,
            )
            return "registration_failed"
        except Exception as exc:
            self._set_state(
                f"register_error:{exc}",
                f"Failed to call primary agent to add secondary members: {exc}",
                warn=True,
            )
            return "registration_failed"

        self._registered = True
        status = result.get("status", "ok")
        self._set_state(
            "registered",
            f"Secondary mongo and arbitor registered with primary agent ({status})",
        )
        return "registered"
