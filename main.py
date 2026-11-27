import time

from app.api.dependencies import (
    create_default_arbitor_container_manager,
    create_default_keepalived_manager,
    create_default_mongo_container_manager,
    create_default_mongo_monitor,
    create_default_mongo_replica_set_manager,
    create_default_primary_sync,
    create_default_secondary_sync,
)
from app.api.server import WebServer
from app.core.config import settings
from app.core.logger import log
from app.managers.cluster_sync import PrimaryClusterSync, SecondaryClusterSync
from app.monitors.node import NodeMonitor
from app.monitors.vip import NodeRole, VIPMonitor


def run_cycle(
    vip_monitor: VIPMonitor,
    node_monitor: NodeMonitor,
    web_server: WebServer,
    secondary_sync: SecondaryClusterSync | None = None,
    primary_sync: PrimaryClusterSync | None = None,
) -> NodeRole:
    """Execute one monitoring cycle and manage role-specific actions."""
    role = vip_monitor.get_role()

    if role == NodeRole.PRIMARY:
        web_server.start()
        if secondary_sync is not None:
            secondary_sync.reset()
        if primary_sync is not None:
            primary_sync.ensure_mongo()
    else:
        web_server.stop()
        if primary_sync is not None:
            primary_sync.reset()
        if secondary_sync is not None:
            secondary_sync.ensure_synced()

    node_monitor.check_node(role=role)
    return role


def main() -> None:
    """Initialize monitors/managers and run the HA Agent polling loop."""
    log.info("Initializing HA Agent")

    node_monitor = NodeMonitor(
        ip=settings.OTHER_NODE_IP,
        interval=settings.PING_INTERVAL,
        failure_threshold=settings.PING_FAILURE_THRESHOLD,
    )
    vip_monitor = VIPMonitor(vip=settings.VIP_ADDRESS)
    mongo_monitor = create_default_mongo_monitor()
    primary_sync = create_default_primary_sync()
    secondary_sync = create_default_secondary_sync()

    web_server = WebServer(
        host=settings.WEB_SERVER_HOST,
        port=settings.WEB_SERVER_PORT,
        vip_monitor=vip_monitor,
        mongo_monitor=mongo_monitor,
        mongo_container_manager=create_default_mongo_container_manager(),
        arbitor_container_manager=create_default_arbitor_container_manager(),
        mongo_replica_set_manager=create_default_mongo_replica_set_manager(),
        keepalived_manager=create_default_keepalived_manager(),
    )

    log.info("HA Agent monitoring started")

    try:
        while True:
            run_cycle(
                vip_monitor,
                node_monitor,
                web_server,
                secondary_sync=secondary_sync,
                primary_sync=primary_sync,
            )
            time.sleep(settings.PING_INTERVAL)
    except KeyboardInterrupt:
        log.warning("HA Agent stopped")
    finally:
        web_server.stop()
        mongo_monitor.close()


if __name__ == "__main__":
    main()
