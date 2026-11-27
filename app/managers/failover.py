import time

from app.core.logger import log
from app.managers.container import DockerContainerManager
from app.managers.keepalived import KeepalivedManager
from app.monitors.mongo import MongoMonitor
from app.monitors.node import NodeMonitor


class PrimaryFailoverManager:
    """Restarts keepalived on PRIMARY when local DB fails and peer node/DB is healthy."""

    def __init__(
        self,
        mongo_container: DockerContainerManager,
        local_mongo_monitor: MongoMonitor,
        peer_mongo_monitor: MongoMonitor | None,
        node_monitor: NodeMonitor,
        keepalived_manager: KeepalivedManager,
        failure_threshold: int = 3,
        cooldown_seconds: int = 30,
    ):
        self.mongo_container = mongo_container
        self.local_mongo_monitor = local_mongo_monitor
        self.peer_mongo_monitor = peer_mongo_monitor
        self.node_monitor = node_monitor
        self.keepalived_manager = keepalived_manager
        self.failure_threshold = max(failure_threshold, 1)
        self.cooldown_seconds = max(cooldown_seconds, 0)
        self.failure_count = 0
        self._last_restart_at: float | None = None
        self._skip_logged = False

    def reset(self) -> None:
        """Reset failure tracking when leaving PRIMARY role."""
        self.failure_count = 0
        self._skip_logged = False

    def _get_local_db_state(self, primary_sync_status: str = "healthy") -> bool | None:
        """Return True if healthy, False if unhealthy, or None while starting up."""
        if primary_sync_status == "container_error":
            return False

        try:
            health = self.mongo_container.get_health()
        except Exception:
            return False

        if health.health_status == "starting":
            return None
        if not health.healthy:
            return False
        return self.local_mongo_monitor.is_healthy()

    def is_peer_healthy(self) -> bool:
        """Return True when Node B is reachable via ping and its MongoDB responds."""
        if not self.node_monitor.is_online:
            return False
        if self.peer_mongo_monitor is None:
            return False
        return self.peer_mongo_monitor.is_healthy()

    def should_defer_recovery(self) -> bool:
        """Return True if local DB is down and peer is healthy so failover can take over."""
        return self._get_local_db_state() is False and self.is_peer_healthy()

    def check_and_failover(self, primary_sync_status: str = "healthy") -> bool:
        """Check local vs peer DB health on PRIMARY and restart keepalived if needed."""
        db_state = self._get_local_db_state(primary_sync_status)
        if db_state is None:
            self.failure_count = 0
            self._skip_logged = False
            return False

        if db_state is True:
            if self.failure_count > 0:
                log.info("Primary local DB health recovered")
            self.failure_count = 0
            self._skip_logged = False
            return False

        self.failure_count += 1
        log.warning(
            f"Primary local DB is unhealthy ({self.failure_count}/{self.failure_threshold})"
        )
        if self.failure_count < self.failure_threshold:
            return False

        now = time.monotonic()
        if (
            self._last_restart_at is not None
            and (now - self._last_restart_at) < self.cooldown_seconds
        ):
            return False

        if not self.is_peer_healthy():
            if not self._skip_logged:
                log.warning(
                    "Primary DB is unhealthy, but peer node/DB is not healthy; skipping keepalived restart"
                )
                self._skip_logged = True
            return False

        self._skip_logged = False
        log.critical(
            "Primary DB is unhealthy and peer node/DB is healthy; restarting keepalived to shift VIP"
        )
        try:
            self.keepalived_manager.restart()
            self._last_restart_at = now
            self.failure_count = 0
            return True
        except Exception as exc:
            log.error(f"Failed to restart keepalived during failover: {exc}")
            return False
