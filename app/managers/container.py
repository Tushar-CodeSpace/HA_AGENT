from pathlib import Path
import subprocess
from typing import Any

from app.core.command_runner import run_logged_command
from app.core.config import BASE_DIR
from app.core.logger import log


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


MongoContainerManager = DockerContainerManager
