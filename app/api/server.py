import threading

from fastapi import FastAPI
import uvicorn

from app.api.routes import arbitor, health, keepalived, mongo
from app.core.config import settings
from app.core.logger import log
from app.managers.container import DockerContainerManager
from app.managers.keepalived import KeepalivedManager
from app.managers.replica_set import MongoReplicaSetManager
from app.monitors.mongo import MongoMonitor
from app.monitors.vip import VIPMonitor


def create_app(
    vip_monitor: VIPMonitor | None = None,
    mongo_monitor: MongoMonitor | None = None,
    mongo_container_manager: DockerContainerManager | None = None,
    arbitor_container_manager: DockerContainerManager | None = None,
    mongo_replica_set_manager: MongoReplicaSetManager | None = None,
    keepalived_manager: KeepalivedManager | None = None,
) -> FastAPI:
    """Create the FastAPI application wired to monitors and managers."""
    fastapi_app = FastAPI(title="HA Agent")
    fastapi_app.state.vip_monitor = vip_monitor
    fastapi_app.state.mongo_monitor = mongo_monitor
    fastapi_app.state.mongo_container_manager = mongo_container_manager
    fastapi_app.state.arbitor_container_manager = arbitor_container_manager
    fastapi_app.state.mongo_replica_set_manager = mongo_replica_set_manager
    fastapi_app.state.keepalived_manager = keepalived_manager

    fastapi_app.include_router(health.router)
    fastapi_app.include_router(mongo.router)
    fastapi_app.include_router(arbitor.router)
    fastapi_app.include_router(keepalived.router)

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
        host: str | None = None,
        port: int | None = None,
        vip_monitor: VIPMonitor | None = None,
        mongo_monitor: MongoMonitor | None = None,
        mongo_container_manager: DockerContainerManager | None = None,
        arbitor_container_manager: DockerContainerManager | None = None,
        mongo_replica_set_manager: MongoReplicaSetManager | None = None,
        keepalived_manager: KeepalivedManager | None = None,
    ):
        self.host = settings.WEB_SERVER_HOST if host is None else host
        self.port = settings.WEB_SERVER_PORT if port is None else port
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
