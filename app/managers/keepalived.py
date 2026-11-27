import os
from typing import Any

from app.core.command_runner import run_logged_command
from app.core.logger import log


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
