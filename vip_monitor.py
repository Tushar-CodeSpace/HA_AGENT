from enum import StrEnum
import ipaddress
import os
import subprocess
import threading
from typing import Any

from command_runner import run_logged_command
from logger import log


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
        """Update the node role and log initial assignment or transitions.

        Returns True when the role was initialized or changed.
        """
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


class KeepalivedManager:
    """Manages restarting the keepalived systemd service."""

    def __init__(
        self,
        service_name: str = "keepalived",
        use_sudo: bool | None = None,
    ):
        self.service_name = service_name
        self.use_sudo = use_sudo

    def _build_restart_command(self) -> list[str]:
        should_sudo = (os.geteuid() != 0) if self.use_sudo is None else self.use_sudo
        cmd = ["systemctl", "restart", self.service_name]
        if should_sudo:
            return ["sudo", "-n", *cmd]
        return cmd

    def restart(self) -> dict[str, Any]:
        """Restart the keepalived service and return status details."""
        cmd = self._build_restart_command()
        log.info(f"Restarting service [{self.service_name}]...")
        run_logged_command(cmd, timeout=30)
        log.info(f"Restarted service [{self.service_name}]")
        return {
            "status": "restarted",
            "service_name": self.service_name,
        }