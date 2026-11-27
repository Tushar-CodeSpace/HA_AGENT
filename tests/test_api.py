import json
import socket
import subprocess
import time
import unittest
from unittest.mock import MagicMock
import urllib.request

from fastapi import FastAPI, HTTPException
from pymongo.errors import ConnectionFailure
from starlette.requests import Request

from app.api.server import WebServer, create_app
from app.core.config import Settings
from app.managers.container import DockerContainerManager
from app.managers.keepalived import KeepalivedManager
from app.managers.cluster_sync import PrimaryClusterSync, SecondaryClusterSync
from app.managers.failover import PrimaryFailoverManager
from app.managers.replica_set import (
    MongoReplicaSetManager,
    ReplicaSetAddMembersRequest,
    ReplicaSetInitRequest,
)
from app.monitors.mongo import MongoMonitor
from app.monitors.node import NodeMonitor
from app.monitors.vip import NodeRole, VIPMonitor
from main import run_cycle


def _make_request(fastapi_app: FastAPI) -> Request:
    return Request({"type": "http", "app": fastapi_app})


def _get_endpoint(fastapi_app: FastAPI, path: str, method: str):
    routes = []
    for route in fastapi_app.routes:
        if hasattr(route, "original_router"):
            routes.extend(route.original_router.routes)
        else:
            routes.append(route)
    return next(
        route.endpoint
        for route in routes
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set())
    )


class TestPrimaryWebServer(unittest.TestCase):
    def test_run_cycle_starts_web_server_when_primary(self):
        vip_monitor = MagicMock(spec=VIPMonitor)
        vip_monitor.get_role.return_value = NodeRole.PRIMARY
        node_monitor = MagicMock(spec=NodeMonitor)
        web_server = MagicMock(spec=WebServer)
        secondary_sync = MagicMock(spec=SecondaryClusterSync)
        primary_sync = MagicMock(spec=PrimaryClusterSync)
        primary_sync.ensure_mongo.return_value = "healthy"
        primary_failover = MagicMock(spec=PrimaryFailoverManager)
        primary_failover.should_defer_recovery.return_value = False

        role = run_cycle(
            vip_monitor,
            node_monitor,
            web_server,
            secondary_sync=secondary_sync,
            primary_sync=primary_sync,
            primary_failover=primary_failover,
        )

        self.assertEqual(role, NodeRole.PRIMARY)
        web_server.start.assert_called_once()
        web_server.stop.assert_not_called()
        secondary_sync.reset.assert_called_once()
        primary_sync.ensure_mongo.assert_called_once()
        secondary_sync.ensure_synced.assert_not_called()
        node_monitor.check_node.assert_called_once_with(role=NodeRole.PRIMARY)
        primary_failover.check_and_failover.assert_called_once_with("healthy")

    def test_run_cycle_defers_primary_mongo_spin_when_failing_over(self):
        vip_monitor = MagicMock(spec=VIPMonitor)
        vip_monitor.get_role.return_value = NodeRole.PRIMARY
        node_monitor = MagicMock(spec=NodeMonitor)
        web_server = MagicMock(spec=WebServer)
        primary_sync = MagicMock(spec=PrimaryClusterSync)
        primary_failover = MagicMock(spec=PrimaryFailoverManager)
        primary_failover.should_defer_recovery.return_value = True

        run_cycle(
            vip_monitor,
            node_monitor,
            web_server,
            primary_sync=primary_sync,
            primary_failover=primary_failover,
        )

        primary_sync.ensure_mongo.assert_not_called()
        primary_failover.check_and_failover.assert_called_once_with("healthy")

    def test_run_cycle_stops_web_server_when_secondary(self):
        vip_monitor = MagicMock(spec=VIPMonitor)
        vip_monitor.get_role.return_value = NodeRole.SECONDARY
        node_monitor = MagicMock(spec=NodeMonitor)
        web_server = MagicMock(spec=WebServer)
        secondary_sync = MagicMock(spec=SecondaryClusterSync)
        primary_sync = MagicMock(spec=PrimaryClusterSync)
        primary_failover = MagicMock(spec=PrimaryFailoverManager)

        role = run_cycle(
            vip_monitor,
            node_monitor,
            web_server,
            secondary_sync=secondary_sync,
            primary_sync=primary_sync,
            primary_failover=primary_failover,
        )

        self.assertEqual(role, NodeRole.SECONDARY)
        web_server.start.assert_not_called()
        web_server.stop.assert_called_once()
        primary_sync.reset.assert_called_once()
        primary_failover.reset.assert_called_once()
        secondary_sync.ensure_synced.assert_called_once()
        secondary_sync.reset.assert_not_called()
        node_monitor.check_node.assert_called_once_with(role=NodeRole.SECONDARY)

    def test_web_server_start_serves_requests_and_stops(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        vip_monitor = MagicMock(spec=VIPMonitor)
        vip_monitor.check_vip.return_value = True
        mongo_monitor = MagicMock(spec=MongoMonitor)
        mongo_monitor.is_primary.return_value = True

        server = WebServer(
            host="127.0.0.1",
            port=port,
            vip_monitor=vip_monitor,
            mongo_monitor=mongo_monitor,
        )
        try:
            server.start()
            self.assertTrue(server.is_running)

            first_thread = server._thread
            server.start()
            self.assertIs(server._thread, first_thread)

            deadline = time.monotonic() + 5.0
            response_data = None
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/health", timeout=1
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        response_data = json.loads(resp.read().decode("utf-8"))
                        break
                except OSError:
                    time.sleep(0.05)

            self.assertEqual(
                response_data,
                {
                    "status": "healthy",
                    "is_vip_present": True,
                    "is_mongo_primary": True,
                },
            )
        finally:
            server.stop()

        self.assertFalse(server.is_running)

    def test_web_server_uses_settings_port_by_default(self):
        with unittest.mock.patch("app.api.server.settings") as mock_settings:
            mock_settings.WEB_SERVER_HOST = "127.0.0.1"
            mock_settings.WEB_SERVER_PORT = 9090
            server = WebServer()

        self.assertEqual(server.host, "127.0.0.1")
        self.assertEqual(server.port, 9090)

        custom_env = Settings(_env_file=None, WEB_SERVER_PORT=8123)
        self.assertEqual(custom_env.WEB_SERVER_PORT, 8123)


class TestAPIRoutes(unittest.TestCase):
    def test_health_endpoint_unhealthy_when_either_check_is_false(self):
        vip_monitor = MagicMock(spec=VIPMonitor)
        mongo_monitor = MagicMock(spec=MongoMonitor)
        test_app = create_app(vip_monitor=vip_monitor, mongo_monitor=mongo_monitor)
        req = _make_request(test_app)
        health_route = _get_endpoint(test_app, "/health", "GET")

        vip_monitor.check_vip.return_value = True
        mongo_monitor.is_primary.return_value = False
        self.assertEqual(
            health_route(req),
            {
                "status": "unhealthy",
                "is_vip_present": True,
                "is_mongo_primary": False,
            },
        )

        vip_monitor.check_vip.return_value = False
        mongo_monitor.is_primary.return_value = True
        self.assertEqual(
            health_route(req),
            {
                "status": "unhealthy",
                "is_vip_present": False,
                "is_mongo_primary": True,
            },
        )

    def test_mongo_start_and_delete_endpoints(self):
        manager = MagicMock(spec=DockerContainerManager)
        test_app = create_app(mongo_container_manager=manager)
        req = _make_request(test_app)
        start_route = _get_endpoint(test_app, "/mongo/start", "POST")
        delete_route = _get_endpoint(test_app, "/mongo", "DELETE")

        manager.start_container.return_value = {
            "status": "already_exists",
            "container_name": "mongo",
            "running": True,
            "created": False,
        }
        self.assertEqual(start_route(req)["status"], "already_exists")

        manager.delete_container.return_value = {
            "status": "deleted",
            "container_name": "mongo",
            "deleted": True,
        }
        self.assertEqual(delete_route(req)["status"], "deleted")

        manager.start_container.side_effect = RuntimeError("docker unavailable")
        with self.assertRaises(HTTPException) as ctx:
            start_route(req)
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.detail, "docker unavailable")

        manager.delete_container.side_effect = RuntimeError("docker unavailable")
        with self.assertRaises(HTTPException) as ctx:
            delete_route(req)
        self.assertEqual(ctx.exception.status_code, 500)

    def test_arbitor_start_and_delete_endpoints(self):
        manager = MagicMock(spec=DockerContainerManager)
        test_app = create_app(arbitor_container_manager=manager)
        req = _make_request(test_app)
        start_route = _get_endpoint(test_app, "/arbitor/start", "POST")
        delete_route = _get_endpoint(test_app, "/arbitor", "DELETE")

        manager.start_container.return_value = {
            "status": "already_exists",
            "container_name": "arbitor",
            "running": True,
            "created": False,
        }
        self.assertEqual(start_route(req)["status"], "already_exists")

        manager.delete_container.return_value = {
            "status": "deleted",
            "container_name": "arbitor",
            "deleted": True,
        }
        self.assertEqual(delete_route(req)["status"], "deleted")

        manager.start_container.side_effect = RuntimeError("docker unavailable")
        with self.assertRaises(HTTPException) as ctx:
            start_route(req)
        self.assertEqual(ctx.exception.status_code, 500)

        manager.delete_container.side_effect = RuntimeError("docker unavailable")
        with self.assertRaises(HTTPException) as ctx:
            delete_route(req)
        self.assertEqual(ctx.exception.status_code, 500)

    def test_keepalived_restart_endpoint(self):
        manager = MagicMock(spec=KeepalivedManager)
        test_app = create_app(keepalived_manager=manager)
        req = _make_request(test_app)
        restart_route = _get_endpoint(test_app, "/keepalived/restart", "POST")

        manager.restart.return_value = {
            "status": "restarted",
            "service_name": "keepalived",
        }
        self.assertEqual(restart_route(req)["status"], "restarted")

        manager.restart.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=["sudo", "-n", "systemctl", "restart", "keepalived"],
            output="sudo: a password is required",
        )
        with self.assertRaises(HTTPException) as ctx:
            restart_route(req)
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.detail, "sudo: a password is required")

    def test_replica_set_endpoints(self):
        manager = MagicMock(spec=MongoReplicaSetManager)
        test_app = create_app(mongo_replica_set_manager=manager)
        req = _make_request(test_app)
        init_route = _get_endpoint(test_app, "/mongo/replica-set", "POST")
        add_members_route = _get_endpoint(test_app, "/mongo/replica-set/members", "POST")

        manager.initiate.return_value = {
            "status": "initialized",
            "rs_name": "rs0",
            "members": [{"_id": 0, "host": "192.168.1.6:27017"}],
        }
        self.assertEqual(init_route(req, payload=None)["status"], "initialized")
        manager.initiate.assert_called_with(rs_name=None, host=None)

        init_payload = ReplicaSetInitRequest(rs_name="custom-rs", host="10.0.0.1:27017")
        init_route(req, payload=init_payload)
        manager.initiate.assert_called_with(
            rs_name="custom-rs",
            host="10.0.0.1:27017",
        )

        manager.add_members.return_value = {
            "status": "updated",
            "rs_name": "rs0",
            "members": [],
            "added_members": [],
        }
        self.assertEqual(add_members_route(req, payload=None)["status"], "updated")
        manager.add_members.assert_called_with(members=None)

        add_payload = ReplicaSetAddMembersRequest.model_validate(
            {
                "members": [
                    {"host": "10.0.0.2:27017"},
                    {"host": "10.0.0.2:27018", "arbiterOnly": True},
                ]
            }
        )
        add_members_route(req, payload=add_payload)
        manager.add_members.assert_called_with(members=add_payload.members)

        manager.initiate.side_effect = ValueError("SELF_NODE_IP is required")
        with self.assertRaises(HTTPException) as bad_req:
            init_route(req, payload=None)
        self.assertEqual(bad_req.exception.status_code, 400)

        manager.add_members.side_effect = ConnectionFailure("mongo unreachable")
        with self.assertRaises(HTTPException) as server_err:
            add_members_route(req, payload=None)
        self.assertEqual(server_err.exception.status_code, 500)
