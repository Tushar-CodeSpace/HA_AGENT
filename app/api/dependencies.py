from collections.abc import Callable
import subprocess
from typing import Any, TypeVar

from fastapi import FastAPI, HTTPException, Request
from pymongo.errors import PyMongoError

from app.core.config import settings
from app.core.logger import log
from app.managers.cluster_sync import PrimaryClusterSync, SecondaryClusterSync
from app.managers.container import DockerContainerManager
from app.managers.failover import PrimaryFailoverManager
from app.managers.keepalived import KeepalivedManager
from app.managers.replica_set import MongoReplicaSetManager
from app.monitors.mongo import MongoMonitor
from app.monitors.node import NodeMonitor
from app.monitors.vip import VIPMonitor


T = TypeVar("T")


def create_default_vip_monitor() -> VIPMonitor | None:
    if not settings.VIP_ADDRESS:
        return None
    try:
        return VIPMonitor(vip=settings.VIP_ADDRESS)
    except ValueError:
        log.warning(f"Invalid VIP_ADDRESS configured: {settings.VIP_ADDRESS!r}")
        return None


def create_default_mongo_monitor() -> MongoMonitor:
    return MongoMonitor(
        uri=settings.MONGO_URI,
        timeout_ms=settings.MONGO_TIMEOUT_MS,
    )


def create_default_peer_mongo_monitor() -> MongoMonitor | None:
    if not settings.OTHER_NODE_IP:
        return None
    return MongoMonitor(
        uri=f"mongodb://{settings.OTHER_NODE_IP}:{settings.MONGO_PORT}",
        timeout_ms=settings.MONGO_TIMEOUT_MS,
    )


def create_default_mongo_container_manager() -> DockerContainerManager:
    return DockerContainerManager(
        container_name=settings.MONGO_CONTAINER_NAME,
        compose_file=settings.MONGO_COMPOSE_FILE,
        label="Mongo",
    )


def create_default_arbitor_container_manager() -> DockerContainerManager:
    return DockerContainerManager(
        container_name=settings.ARBITOR_CONTAINER_NAME,
        compose_file=settings.ARBITOR_COMPOSE_FILE,
        label="Arbitor",
    )


def create_default_mongo_replica_set_manager() -> MongoReplicaSetManager:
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


def create_default_keepalived_manager() -> KeepalivedManager:
    return KeepalivedManager(
        service_name=settings.KEEPALIVED_SERVICE_NAME,
        use_sudo=settings.KEEPALIVED_USE_SUDO,
    )


def create_default_primary_sync() -> PrimaryClusterSync:
    return PrimaryClusterSync(
        mongo_container=create_default_mongo_container_manager(),
        replica_set_manager=create_default_mongo_replica_set_manager(),
        arbitor_container=create_default_arbitor_container_manager(),
    )


def create_default_secondary_sync() -> SecondaryClusterSync:
    primary_url = settings.PRIMARY_AGENT_URL.strip()
    if not primary_url:
        primary_host = settings.OTHER_NODE_IP or settings.VIP_ADDRESS
        if primary_host:
            primary_url = f"http://{primary_host}:{settings.WEB_SERVER_PORT}"

    return SecondaryClusterSync(
        mongo_container=create_default_mongo_container_manager(),
        arbitor_container=create_default_arbitor_container_manager(),
        primary_agent_url=primary_url,
        self_node_ip=settings.SELF_NODE_IP,
        mongo_port=settings.MONGO_PORT,
        arbitor_port=settings.ARBITOR_PORT,
    )


def create_default_primary_failover(
    local_mongo_monitor: MongoMonitor,
    peer_mongo_monitor: MongoMonitor | None,
    node_monitor: NodeMonitor,
) -> PrimaryFailoverManager:
    return PrimaryFailoverManager(
        mongo_container=create_default_mongo_container_manager(),
        local_mongo_monitor=local_mongo_monitor,
        peer_mongo_monitor=peer_mongo_monitor,
        node_monitor=node_monitor,
        keepalived_manager=create_default_keepalived_manager(),
        failure_threshold=settings.DB_FAILURE_THRESHOLD,
        cooldown_seconds=settings.FAILOVER_COOLDOWN_SECONDS,
    )


def get_or_init_state(
    app_or_request: FastAPI | Request,
    attr: str,
    factory: Callable[[], T],
) -> T:
    """Return a lazily initialized service stored on app.state."""
    target_app = (
        app_or_request.app
        if isinstance(app_or_request, Request)
        else app_or_request
    )
    instance = getattr(target_app.state, attr, None)
    if instance is None:
        instance = factory()
        setattr(target_app.state, attr, instance)
    return instance


def execute_action(
    action_label: str,
    action: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Run a management action and map domain/process errors to HTTP errors."""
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
