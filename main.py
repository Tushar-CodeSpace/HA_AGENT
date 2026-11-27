import time

from config import settings
from logger import log
from mongo_monitor import (
    MongoContainerManager,
    MongoMonitor,
    MongoReplicaSetManager,
)
from node_monitor import NodeMonitor
from vip_monitor import KeepalivedManager, NodeRole, VIPMonitor
from web_server import WebServer


def run_cycle(
    vip_monitor: VIPMonitor,
    node_monitor: NodeMonitor,
    web_server: WebServer,
) -> NodeRole:
    """Execute one monitoring cycle and manage the web server based on node role."""
    role = vip_monitor.get_role()

    if role == NodeRole.PRIMARY:
        web_server.start()
    else:
        web_server.stop()

    node_monitor.check_node(role=role)
    return role


def main():

    log.info("Initializing HA Agent")

    node_monitor = NodeMonitor(
        ip=settings.OTHER_NODE_IP,
        interval=settings.PING_INTERVAL,
        failure_threshold=settings.PING_FAILURE_THRESHOLD,
    )

    vip_monitor = VIPMonitor(
        vip=settings.VIP_ADDRESS,
    )

    mongo_monitor = MongoMonitor(
        uri=settings.MONGO_URI,
        timeout_ms=settings.MONGO_TIMEOUT_MS,
    )

    mongo_container_manager = MongoContainerManager(
        container_name=settings.MONGO_CONTAINER_NAME,
        compose_file=settings.MONGO_COMPOSE_FILE,
        label="Mongo",
    )

    arbitor_container_manager = MongoContainerManager(
        container_name=settings.ARBITOR_CONTAINER_NAME,
        compose_file=settings.ARBITOR_COMPOSE_FILE,
        label="Arbitor",
    )

    mongo_replica_set_manager = MongoReplicaSetManager(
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

    keepalived_manager = KeepalivedManager(
        service_name=settings.KEEPALIVED_SERVICE_NAME,
        use_sudo=settings.KEEPALIVED_USE_SUDO,
    )

    web_server = WebServer(
        host=settings.WEB_SERVER_HOST,
        port=settings.WEB_SERVER_PORT,
        vip_monitor=vip_monitor,
        mongo_monitor=mongo_monitor,
        mongo_container_manager=mongo_container_manager,
        arbitor_container_manager=arbitor_container_manager,
        mongo_replica_set_manager=mongo_replica_set_manager,
        keepalived_manager=keepalived_manager,
    )

    log.info("HA Agent monitoring started")

    try:
        while True:
            run_cycle(vip_monitor, node_monitor, web_server)
            time.sleep(settings.PING_INTERVAL)

    except KeyboardInterrupt:
        log.warning("HA Agent stopped")
    finally:
        web_server.stop()
        mongo_monitor.close()


if __name__ == "__main__":
    main()
