from enum import StrEnum
import ipaddress
import subprocess
import threading

from app.core.logger import log


class NodeRole(StrEnum):
    """Operational role of the local HA node based on VIP presence."""

    PRIMARY = "PRIMARY"
    SECONDARY = "SECONDARY"


class VIPMonitor:
    """Monitors whether the configured Virtual IP is assigned to this node."""

    def __init__(self, vip: str):
        self.vip = ipaddress.ip_address(vip)
        self.role: NodeRole = NodeRole.SECONDARY
        self._role_initialized: bool = False
        self._lock = threading.Lock()

    @property
    def is_primary(self) -> bool:
        """Return True when this node currently holds the VIP."""
        return self.role == NodeRole.PRIMARY

    def _set_role(self, new_role: NodeRole) -> bool:
        """Update the node role and log initial assignment or transitions."""
        with self._lock:
            if not self._role_initialized:
                self.role = new_role
                self._role_initialized = True
                log.info(f"Node role determined: {self.role.value}")
                return True
            if self.role != new_role:
                previous = self.role
                self.role = new_role
                log.warning(f"Node role changed: {previous.value} -> {self.role.value}")
                return True
            return False

    def _has_vip_in_output(self, output: str) -> bool:
        """Return True if self.vip appears as a configured interface address."""
        for line in output.splitlines():
            for field in line.split():
                if "/" not in field:
                    continue
                try:
                    if ipaddress.ip_interface(field).ip == self.vip:
                        return True
                except ValueError:
                    continue
        return False

    def get_role(self) -> NodeRole:
        """Check local VIP presence and return the resulting NodeRole."""
        self.check_vip()
        return self.role

    def check_vip(self) -> bool:
        """Check if the VIP is assigned locally and update the node role."""
        try:
            result = subprocess.run(
                ["ip", "-o", "addr", "show"],
                capture_output=True,
                text=True,
                timeout=3,
                check=True,
            )

            if self._has_vip_in_output(result.stdout):
                if self._set_role(NodeRole.PRIMARY):
                    log.info(
                        f"VIP [{self.vip}] is ASSIGNED to this node | Role: {self.role.value}"
                    )
                return True

            if self._set_role(NodeRole.SECONDARY):
                log.info(
                    f"VIP [{self.vip}] is NOT assigned to this node | Role: {self.role.value}"
                )
            return False

        except subprocess.TimeoutExpired:
            log.error("VIP check timed out")
        except subprocess.CalledProcessError:
            log.exception("Failed to execute IP address command")
        except OSError:
            log.exception("Unable to execute 'ip' command")

        self._set_role(NodeRole.SECONDARY)
        return False
