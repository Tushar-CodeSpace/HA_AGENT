import time

from app.api.dependencies import (
    create_default_arbitor_container_manager,
    create_default_keepalived_manager,
    create_default_mongo_container_manager,
    create_default_mongo_monitor,
    create_default_mongo_replica_set_manager,
    create_default_peer_mongo_monitor,
    create_default_primary_failover,
    create_default_primary_sync,
    create_default_secondary_sync,
)
from app.api.server import WebServer
from app.core.config import settings
from app.core.logger import log
from app.managers.cluster_sync import PrimaryClusterSync, SecondaryClusterSync
from app.managers.failover import PrimaryFailoverManager
from app.monitors.node import NodeMonitor
from app.monitors.vip import NodeRole, VIPMonitor


def run_cycle(
    vip_monitor: VIPMonitor,
    node_monitor: NodeMonitor,
    web_server: WebServer,
    secondary_sync: SecondaryClusterSync | None = None,
    primary_sync: PrimaryClusterSync | None = None,
    primary_failover: PrimaryFailoverManager | None = None,
) -> NodeRole:
    """Execute one monitoring cycle and manage role-specific actions."""
    role = vip_monitor.get_role()
    node_monitor.check_node(role=role)

    if role == NodeRole.PRIMARY:
        web_server.start()
        if secondary_sync is not None:
            secondary_sync.reset()

        primary_status = "healthy"
        defer_spin = (
            primary_failover is not None and primary_failover.should_defer_recovery()
        )
        if primary_sync is not None and not defer_spin:
            primary_status = primary_sync.ensure_mongo()

        if primary_failover is not None:
            primary_failover.check_and_failover(primary_status)
    else:
        web_server.stop()
        if primary_sync is not None:
            primary_sync.reset()
        if primary_failover is not None:
            primary_failover.reset()
        if secondary_sync is not None:
            secondary_sync.ensure_synced()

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
    peer_mongo_monitor = create_default_peer_mongo_monitor()
    primary_sync = create_default_primary_sync()
    secondary_sync = create_default_secondary_sync()
    primary_failover = create_default_primary_failover(
        local_mongo_monitor=mongo_monitor,
        peer_mongo_monitor=peer_mongo_monitor,
        node_monitor=node_monitor,
    )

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
                primary_failover=primary_failover,
            )
            time.sleep(settings.PING_INTERVAL)
    except KeyboardInterrupt:
        log.warning("HA Agent stopped")
    finally:
        web_server.stop()
        mongo_monitor.close()
        if peer_mongo_monitor is not None:
            peer_mongo_monitor.close()


if __name__ == "__main__":
    main()
