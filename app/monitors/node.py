import subprocess
import time

from app.core.logger import log
from app.monitors.vip import NodeRole


class NodeMonitor:
    """Monitors peer node reachability and triggers failover on secondary nodes."""

    def __init__(
        self,
        ip: str,
        interval: int,
        failure_threshold: int,
    ):
        self.ip = ip
        self.interval = interval
        self.is_running = False
        self.failure_threshold = failure_threshold
        self.failure_count = 0
        self._is_online: bool | None = None

    @property
    def is_online(self) -> bool:
        """Return True when the latest ping check succeeded."""
        return self._is_online is True

    def ping(self) -> bool:
        """Return True if the peer node responds to a single ICMP ping."""
        try:
            result = subprocess.run(
                ["ping", "-c", "1", "-W", "2", self.ip],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return result.returncode == 0

        except subprocess.TimeoutExpired:
            log.warning(f"Ping timeout: {self.ip}")
            return False

        except OSError:
            log.exception("Unable to execute ping command")
            return False

    def check_node(self, role: NodeRole | None = None) -> None:
        """Check peer node reachability and trigger failover on Secondary nodes."""
        if self.ping():
            self.failure_count = 0
            if self._is_online is not True:
                self._is_online = True
                log.info(f"Node [{self.ip}] is ONLINE")
            return

        was_online = self._is_online
        self._is_online = False
        if was_online is not False or self.failure_count < self.failure_threshold:
            self.failure_count += 1
            log.warning(
                f"Node [{self.ip}] is OFFLINE"
                f"({self.failure_count}/{self.failure_threshold})"
            )
            if self.failure_count >= self.failure_threshold:
                log.critical("PING FAILURE THRESHOLD REACHED")
                if role == NodeRole.PRIMARY:
                    log.warning(
                        "Node is PRIMARY; secondary node is offline, skipping failover"
                    )
                else:
                    self.execute_node_ping_failover()

    def execute_node_ping_failover(self) -> None:
        """Run failover actions when the peer is confirmed unreachable."""
        log.critical("Executing failover procedure...")

    def start(self) -> None:
        """Run the standalone node monitoring loop."""
        self.is_running = True
        log.info(f"Starting node monitor: {self.ip}")
        log.info(f"Monitoring interval: {self.interval}s")

        try:
            while self.is_running:
                self.check_node()
                time.sleep(self.interval)
        except KeyboardInterrupt:
            self.stop()

    def stop(self) -> None:
        """Stop the standalone node monitoring loop."""
        self.is_running = False
        log.warning("Node monitor stopped")
