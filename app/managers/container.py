from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Any

from app.core.command_runner import run_logged_command
from app.core.config import BASE_DIR
from app.core.logger import log


@dataclass(frozen=True)
class ContainerHealth:
    """Snapshot of a Docker container's existence, run state, and health status."""

    exists: bool
    running: bool
    healthy: bool
    health_status: str


class DockerContainerManager:
    """Manages starting and deleting a Docker Compose container idempotently."""

    def __init__(
        self,
        container_name: str = "mongo",
        compose_file: str | Path = "mongo.yml",
        label: str = "Mongo",
    ):
        self.container_name = container_name
        self.label = label
        compose_path = Path(compose_file)
        if not compose_path.is_absolute():
            compose_path = BASE_DIR / compose_path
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

    def get_health(self) -> ContainerHealth:
        """Inspect container existence, running state, and Docker health status."""
        result = subprocess.run(
            [
                "docker",
                "inspect",
                "-f",
                "{{.State.Running}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                self.container_name,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            stderr = result.stderr.strip()
            if "no such object" in stderr.lower() or "no such container" in stderr.lower():
                return ContainerHealth(
                    exists=False,
                    running=False,
                    healthy=False,
                    health_status="missing",
                )
            raise RuntimeError(
                stderr or f"Failed to inspect container '{self.container_name}'"
            )

        running_str, _, health_str = result.stdout.strip().partition("|")
        running = running_str.lower() == "true"
        health_status = health_str.lower() if running else "stopped"
        healthy = running and health_status in {"healthy", "none"}
        return ContainerHealth(
            exists=True,
            running=running,
            healthy=healthy,
            health_status=health_status,
        )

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
        """Gracefully stop and remove the container while preserving volumes/data."""
        log.info(f"Checking {self.label} container [{self.container_name}] status...")
        running = self._inspect_container_running()

        if running is None:
            log.info(f"{self.label} container [{self.container_name}] does not exist")
            return {
                "status": "not_found",
                "container_name": self.container_name,
                "deleted": False,
                "volume_preserved": True,
            }

        if running is True:
            log.info(f"Stopping {self.label} container [{self.container_name}]...")
            run_logged_command(["docker", "stop", self.container_name], timeout=30)

        log.info(
            f"Removing {self.label} container [{self.container_name}] (keeping volumes/data)..."
        )
        run_logged_command(["docker", "rm", self.container_name], timeout=30)
        log.info(f"Deleted {self.label} container [{self.container_name}]")
        return {
            "status": "deleted",
            "container_name": self.container_name,
            "deleted": True,
            "volume_preserved": True,
        }


MongoContainerManager = DockerContainerManager
