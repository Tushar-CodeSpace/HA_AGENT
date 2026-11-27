import json
from typing import Any
import urllib.error
import urllib.request

from app.core.logger import log
from app.managers.container import ContainerHealth, DockerContainerManager


class SecondaryClusterSync:
    """Ensures local mongo & arbitor are healthy on a SECONDARY and registers them."""

    def __init__(
        self,
        mongo_container: DockerContainerManager,
        arbitor_container: DockerContainerManager,
        primary_agent_url: str,
        self_node_ip: str = "",
        mongo_port: int = 27017,
        arbitor_port: int = 27018,
        request_timeout: float = 15.0,
    ):
        self.mongo_container = mongo_container
        self.arbitor_container = arbitor_container
        self.primary_agent_url = primary_agent_url.rstrip("/")
        self.self_node_ip = self_node_ip
        self.mongo_port = mongo_port
        self.arbitor_port = arbitor_port
        self.request_timeout = request_timeout
        self._registered = False
        self._last_state: str | None = None

    def reset(self) -> None:
        """Reset registration tracking (e.g., when transitioning to PRIMARY)."""
        self._registered = False
        self._last_state = None

    def _set_state(self, state: str, message: str | None = None, warn: bool = False) -> None:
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
    ) -> ContainerHealth:
        health = manager.get_health()
        if not health.running:
            self._registered = False
            action = "Starting stopped" if health.exists else "Spinning up missing"
            log.info(f"{action} {manager.label} container [{manager.container_name}] on SECONDARY...")
            manager.start_container()
            health = manager.get_health()
        return health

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
            mongo_health = self._ensure_container_running(self.mongo_container)
            arbitor_health = self._ensure_container_running(self.arbitor_container)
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
