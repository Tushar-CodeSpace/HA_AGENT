from collections.abc import Callable
import subprocess
import threading
from typing import Any

from fastapi import Body, FastAPI, HTTPException
from pymongo.errors import PyMongoError
import uvicorn

from config import settings
from logger import log
from mongo_monitor import (
    MongoContainerManager,
    MongoMonitor,
    MongoReplicaSetManager,
    ReplicaSetAddMembersRequest,
    ReplicaSetInitRequest,
)
from vip_monitor import KeepalivedManager, VIPMonitor


def _create_default_vip_monitor() -> VIPMonitor | None:
    if not settings.VIP_ADDRESS:
        return None
    try:
        return VIPMonitor(vip=settings.VIP_ADDRESS)
    except ValueError:
        log.warning(f"Invalid VIP_ADDRESS configured: {settings.VIP_ADDRESS!r}")
        return None


def _create_default_mongo_monitor() -> MongoMonitor:
    return MongoMonitor(
        uri=settings.MONGO_URI,
        timeout_ms=settings.MONGO_TIMEOUT_MS,
    )


def _create_default_mongo_container_manager() -> MongoContainerManager:
    return MongoContainerManager(
        container_name=settings.MONGO_CONTAINER_NAME,
        compose_file=settings.MONGO_COMPOSE_FILE,
        label="Mongo",
    )


def _create_default_arbitor_container_manager() -> MongoContainerManager:
    return MongoContainerManager(
        container_name=settings.ARBITOR_CONTAINER_NAME,
        compose_file=settings.ARBITOR_COMPOSE_FILE,
        label="Arbitor",
    )


def _create_default_mongo_replica_set_manager() -> MongoReplicaSetManager:
    return MongoReplicaSetManager(
        uri=settings.MONGO_URI,
        username=settings.MONGO_USERNAME,
        password=settings.MONGO_PASSWORD,
        auth_source=settings.MONGO_AUTH_SOURCE,
        timeout_ms=max(settings.MONGO_TIMEOUT_MS, 5000),
        default_rs_name=settings.MONGO_REPLICA_SET_NAME,
        self_node_ip=settings.SELF_NODE_IP,
        other_node_ip=settings.OTHER_NODE_IP,
        arbitor_node_ip=settings.ARBITOR_NODE_IP,
        mongo_port=settings.MONGO_PORT,
        arbitor_port=settings.ARBITOR_PORT,
    )


def _create_default_keepalived_manager() -> KeepalivedManager:
    return KeepalivedManager(
        service_name=settings.KEEPALIVED_SERVICE_NAME,
        use_sudo=settings.KEEPALIVED_USE_SUDO,
    )


def _execute_action(
    action_label: str,
    action: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Run a management action and map subprocess/OS errors to HTTP 500."""
    try:
        return action()
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.output or str(exc)).strip()
        log.error(f"Failed to {action_label}: {detail}")
        raise HTTPException(status_code=500, detail=detail) from exc
    except (
        FileNotFoundError,
        OSError,
        PyMongoError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        log.error(f"Failed to {action_label}: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except ValueError as exc:
        log.error(f"Invalid request to {action_label}: {exc}")
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def create_app(
    vip_monitor: VIPMonitor | None = None,
    mongo_monitor: MongoMonitor | None = None,
    mongo_container_manager: MongoContainerManager | None = None,
    arbitor_container_manager: MongoContainerManager | None = None,
    mongo_replica_set_manager: MongoReplicaSetManager | None = None,
    keepalived_manager: KeepalivedManager | None = None,
) -> FastAPI:
    """Create the FastAPI application wired to VIP, MongoDB, and Keepalived managers."""
    fastapi_app = FastAPI(title="HA Agent")
    fastapi_app.state.vip_monitor = vip_monitor
    fastapi_app.state.mongo_monitor = mongo_monitor
    fastapi_app.state.mongo_container_manager = mongo_container_manager
    fastapi_app.state.arbitor_container_manager = arbitor_container_manager
    fastapi_app.state.mongo_replica_set_manager = mongo_replica_set_manager
    fastapi_app.state.keepalived_manager = keepalived_manager

    @fastapi_app.get("/")
    def read_root() -> dict[str, str]:
        """Return basic service status."""
        return {"status": "ok", "service": "ha-agent"}

    @fastapi_app.get("/health")
    def health_check() -> dict[str, Any]:
        """Return VIP presence, MongoDB primary status, and overall health."""
        vip = fastapi_app.state.vip_monitor
        if vip is None:
            vip = _create_default_vip_monitor()
            fastapi_app.state.vip_monitor = vip

        mongo = fastapi_app.state.mongo_monitor
        if mongo is None:
            mongo = _create_default_mongo_monitor()
            fastapi_app.state.mongo_monitor = mongo

        is_vip_present = vip.check_vip() if vip is not None else False
        is_mongo_primary = mongo.is_primary()
        status = "healthy" if (is_vip_present and is_mongo_primary) else "unhealthy"

        return {
            "status": status,
            "is_vip_present": is_vip_present,
            "is_mongo_primary": is_mongo_primary,
        }

    @fastapi_app.post("/mongo/start")
    def start_mongo_container() -> dict[str, Any]:
        """Start the MongoDB Docker container if it does not already exist/run."""
        log.info("Received request: POST /mongo/start")
        manager = fastapi_app.state.mongo_container_manager
        if manager is None:
            manager = _create_default_mongo_container_manager()
            fastapi_app.state.mongo_container_manager = manager

        return _execute_action("start Mongo container", manager.start_container)

    @fastapi_app.delete("/mongo")
    def delete_mongo_container() -> dict[str, Any]:
        """Delete the MongoDB Docker container if it exists."""
        log.info("Received request: DELETE /mongo")
        manager = fastapi_app.state.mongo_container_manager
        if manager is None:
            manager = _create_default_mongo_container_manager()
            fastapi_app.state.mongo_container_manager = manager

        return _execute_action("delete Mongo container", manager.delete_container)

    @fastapi_app.post("/mongo/replica-set")
    def init_mongo_replica_set(
        payload: ReplicaSetInitRequest | None = Body(default=None),
    ) -> dict[str, Any]:
        """Initialize the MongoDB replica set with this node only."""
        log.info("Received request: POST /mongo/replica-set")
        manager = fastapi_app.state.mongo_replica_set_manager
        if manager is None:
            manager = _create_default_mongo_replica_set_manager()
            fastapi_app.state.mongo_replica_set_manager = manager

        rs_name = payload.rs_name if payload is not None else None
        host = payload.host if payload is not None else None
        return _execute_action(
            "initialize MongoDB replica set",
            lambda: manager.initiate(rs_name=rs_name, host=host),
        )

    @fastapi_app.post("/mongo/replica-set/members")
    def add_mongo_replica_set_members(
        payload: ReplicaSetAddMembersRequest | None = Body(default=None),
    ) -> dict[str, Any]:
        """Add the secondary MongoDB node and arbitor to the replica set."""
        log.info("Received request: POST /mongo/replica-set/members")
        manager = fastapi_app.state.mongo_replica_set_manager
        if manager is None:
            manager = _create_default_mongo_replica_set_manager()
            fastapi_app.state.mongo_replica_set_manager = manager

        members = payload.members if payload is not None else None
        return _execute_action(
            "add MongoDB replica set members",
            lambda: manager.add_members(members=members),
        )

    @fastapi_app.post("/arbitor/start")
    def start_arbitor_container() -> dict[str, Any]:
        """Start the MongoDB Arbitor Docker container if it does not already exist/run."""
        log.info("Received request: POST /arbitor/start")
        manager = fastapi_app.state.arbitor_container_manager
        if manager is None:
            manager = _create_default_arbitor_container_manager()
            fastapi_app.state.arbitor_container_manager = manager

        return _execute_action("start Arbitor container", manager.start_container)

    @fastapi_app.delete("/arbitor")
    def delete_arbitor_container() -> dict[str, Any]:
        """Delete the MongoDB Arbitor Docker container if it exists."""
        log.info("Received request: DELETE /arbitor")
        manager = fastapi_app.state.arbitor_container_manager
        if manager is None:
            manager = _create_default_arbitor_container_manager()
            fastapi_app.state.arbitor_container_manager = manager

        return _execute_action("delete Arbitor container", manager.delete_container)

    @fastapi_app.post("/keepalived/restart")
    def restart_keepalived() -> dict[str, Any]:
        """Restart the keepalived service."""
        log.info("Received request: POST /keepalived/restart")
        manager = fastapi_app.state.keepalived_manager
        if manager is None:
            manager = _create_default_keepalived_manager()
            fastapi_app.state.keepalived_manager = manager

        return _execute_action("restart keepalived", manager.restart)

    return fastapi_app


app = create_app()


class _ThreadedUvicornServer(uvicorn.Server):
    """Uvicorn server subclass safe to run inside a background thread."""

    def install_signal_handlers(self) -> None:
        # Signal handlers can only be registered on the main thread.
        pass


class WebServer:
    """Manages the lifecycle of the embedded FastAPI web server."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8000,
        vip_monitor: VIPMonitor | None = None,
        mongo_monitor: MongoMonitor | None = None,
        mongo_container_manager: MongoContainerManager | None = None,
        arbitor_container_manager: MongoContainerManager | None = None,
        mongo_replica_set_manager: MongoReplicaSetManager | None = None,
        keepalived_manager: KeepalivedManager | None = None,
    ):
        self.host = host
        self.port = port
        self.app = create_app(
            vip_monitor=vip_monitor,
            mongo_monitor=mongo_monitor,
            mongo_container_manager=mongo_container_manager,
            arbitor_container_manager=arbitor_container_manager,
            mongo_replica_set_manager=mongo_replica_set_manager,
            keepalived_manager=keepalived_manager,
        )
        self._server: _ThreadedUvicornServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        """Return True while the web server thread is active."""
        return self._thread is not None and self._thread.is_alive()

    def _run_server(self, server: _ThreadedUvicornServer) -> None:
        try:
            server.run()
        except Exception:
            log.exception("Web server stopped due to an unexpected error")
        finally:
            if self._server is server:
                self._server = None

    def start(self) -> None:
        """Start the FastAPI web server in a background thread if not running."""
        if self.is_running:
            return

        config = uvicorn.Config(
            app=self.app,
            host=self.host,
            port=self.port,
            log_config=None,
        )
        server = _ThreadedUvicornServer(config)
        thread = threading.Thread(
            target=self._run_server,
            args=(server,),
            name="ha-web-server",
            daemon=True,
        )
        self._server = server
        self._thread = thread
        thread.start()
        log.info(f"Web server started on http://{self.host}:{self.port}")

    def stop(self) -> None:
        """Signal the running web server to shut down and wait for exit."""
        if not self.is_running:
            return

        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
        log.info("Web server stopped")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
