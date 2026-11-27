import json
import socket
import subprocess
import time
import unittest
from unittest.mock import MagicMock, patch
import urllib.request

from main import run_cycle
from mongo_monitor import (
    MongoContainerManager,
    MongoMonitor,
    MongoReplicaSetManager,
    ReplicaSetAddMembersRequest,
    ReplicaSetInitRequest,
)
from node_monitor import NodeMonitor
from fastapi import HTTPException
import io
from pymongo.errors import ConnectionFailure, OperationFailure
from rich.console import Console
from rich.logging import RichHandler
from vip_monitor import KeepalivedManager, NodeRole, VIPMonitor
from web_server import WebServer, create_app


class TestVIPMonitorRole(unittest.TestCase):
    def setUp(self):
        self.monitor = VIPMonitor("192.168.1.200")

    @patch("vip_monitor.subprocess.run")
    def test_vip_present_marks_node_primary(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="2: eth0    inet 192.168.1.200/24 brd 192.168.1.255 scope global eth0\n"
        )

        has_vip = self.monitor.check_vip()

        self.assertTrue(has_vip)
        self.assertEqual(self.monitor.role, NodeRole.PRIMARY)
        self.assertTrue(self.monitor.is_primary)

    @patch("vip_monitor.subprocess.run")
    def test_vip_absent_marks_node_secondary(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="2: eth0    inet 192.168.1.10/24 brd 192.168.1.255 scope global eth0\n"
        )

        role = self.monitor.get_role()

        self.assertEqual(role, NodeRole.SECONDARY)
        self.assertEqual(self.monitor.role, NodeRole.SECONDARY)
        self.assertFalse(self.monitor.is_primary)

    @patch("vip_monitor.subprocess.run")
    def test_role_transitions_between_primary_and_secondary(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="2: eth0    inet 192.168.1.10/24 scope global eth0\n"
        )
        self.assertEqual(self.monitor.get_role(), NodeRole.SECONDARY)

        mock_run.return_value = MagicMock(
            stdout="2: eth0    inet 192.168.1.200/24 scope global eth0\n"
        )
        self.assertEqual(self.monitor.get_role(), NodeRole.PRIMARY)

        mock_run.side_effect = subprocess.TimeoutExpired(cmd="ip", timeout=3)
        self.assertEqual(self.monitor.get_role(), NodeRole.SECONDARY)

    @patch("vip_monitor.subprocess.run")
    def test_vip_logs_only_when_role_changes(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="2: eth0    inet 192.168.1.200/24 scope global eth0\n"
        )
        with self.assertLogs("HA-AGENT", level="INFO") as initial_logs:
            self.monitor.get_role()
        self.assertEqual(len(initial_logs.output), 2)

        with self.assertNoLogs("HA-AGENT", level="INFO"):
            self.monitor.get_role()

        mock_run.return_value = MagicMock(
            stdout="2: eth0    inet 192.168.1.10/24 scope global eth0\n"
        )
        with self.assertLogs("HA-AGENT", level="INFO") as change_logs:
            self.monitor.get_role()
        self.assertEqual(len(change_logs.output), 2)

        with self.assertNoLogs("HA-AGENT", level="INFO"):
            self.monitor.get_role()


class TestNodeMonitorWithRole(unittest.TestCase):
    @patch.object(NodeMonitor, "execute_node_ping_failover")
    @patch.object(NodeMonitor, "ping", return_value=False)
    def test_secondary_triggers_failover_on_threshold(self, _mock_ping, mock_failover):
        nm = NodeMonitor(ip="192.168.1.11", interval=1, failure_threshold=2)
        nm.check_node(role=NodeRole.SECONDARY)
        mock_failover.assert_not_called()

        nm.check_node(role=NodeRole.SECONDARY)
        mock_failover.assert_called_once()

    @patch.object(NodeMonitor, "execute_node_ping_failover")
    @patch.object(NodeMonitor, "ping", return_value=False)
    def test_primary_skips_failover_on_threshold(self, _mock_ping, mock_failover):
        nm = NodeMonitor(ip="192.168.1.11", interval=1, failure_threshold=1)
        nm.check_node(role=NodeRole.PRIMARY)
        mock_failover.assert_not_called()

    @patch.object(NodeMonitor, "ping")
    def test_node_logs_only_when_status_changes(self, mock_ping):
        nm = NodeMonitor(ip="192.168.1.11", interval=1, failure_threshold=2)

        mock_ping.return_value = True
        with self.assertLogs("HA-AGENT", level="INFO") as online_logs:
            nm.check_node(role=NodeRole.PRIMARY)
        self.assertEqual(len(online_logs.output), 1)

        with self.assertNoLogs("HA-AGENT", level="INFO"):
            nm.check_node(role=NodeRole.PRIMARY)

        mock_ping.return_value = False
        with self.assertLogs("HA-AGENT", level="WARNING") as fail1_logs:
            nm.check_node(role=NodeRole.PRIMARY)
        self.assertEqual(len(fail1_logs.output), 1)

        with self.assertLogs("HA-AGENT", level="WARNING") as fail2_logs:
            nm.check_node(role=NodeRole.PRIMARY)
        self.assertEqual(len(fail2_logs.output), 3)

        # Steady-state offline after threshold should not keep logging
        with self.assertNoLogs("HA-AGENT", level="INFO"):
            nm.check_node(role=NodeRole.PRIMARY)

        # Transition back to online logs once
        mock_ping.return_value = True
        with self.assertLogs("HA-AGENT", level="INFO") as recovered_logs:
            nm.check_node(role=NodeRole.PRIMARY)
        self.assertEqual(len(recovered_logs.output), 1)

        with self.assertNoLogs("HA-AGENT", level="INFO"):
            nm.check_node(role=NodeRole.PRIMARY)


class TestPrimaryWebServer(unittest.TestCase):
    def test_run_cycle_starts_web_server_when_primary(self):
        vip_monitor = MagicMock(spec=VIPMonitor)
        vip_monitor.get_role.return_value = NodeRole.PRIMARY
        node_monitor = MagicMock(spec=NodeMonitor)
        web_server = MagicMock(spec=WebServer)

        role = run_cycle(vip_monitor, node_monitor, web_server)

        self.assertEqual(role, NodeRole.PRIMARY)
        web_server.start.assert_called_once()
        web_server.stop.assert_not_called()
        node_monitor.check_node.assert_called_once_with(role=NodeRole.PRIMARY)

    def test_run_cycle_stops_web_server_when_secondary(self):
        vip_monitor = MagicMock(spec=VIPMonitor)
        vip_monitor.get_role.return_value = NodeRole.SECONDARY
        node_monitor = MagicMock(spec=NodeMonitor)
        web_server = MagicMock(spec=WebServer)

        role = run_cycle(vip_monitor, node_monitor, web_server)

        self.assertEqual(role, NodeRole.SECONDARY)
        web_server.start.assert_not_called()
        web_server.stop.assert_called_once()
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

            # Calling start again while running is a no-op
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


class TestMongoMonitorAndHealth(unittest.TestCase):
    @patch("mongo_monitor.MongoClient")
    @patch.object(MongoMonitor, "_is_tcp_reachable", return_value=False)
    def test_mongo_monitor_fails_fast_when_tcp_unreachable(
        self, _mock_tcp, mock_client_cls
    ):
        monitor = MongoMonitor(uri="mongodb://localhost:27017", timeout_ms=1000)

        self.assertFalse(monitor.is_primary())
        mock_client_cls.assert_not_called()

    @patch("mongo_monitor.MongoClient")
    @patch.object(MongoMonitor, "_is_tcp_reachable", return_value=True)
    def test_mongo_monitor_primary_secondary_and_failure(
        self, _mock_tcp, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client

        monitor = MongoMonitor(uri="mongodb://localhost:27017", timeout_ms=500)

        mock_client.admin.command.return_value = {"isWritablePrimary": True}
        self.assertTrue(monitor.is_primary())
        mock_client.admin.command.assert_called_with("hello")

        mock_client.admin.command.return_value = {"isWritablePrimary": False}
        self.assertFalse(monitor.is_primary())

        mock_client.admin.command.side_effect = ConnectionFailure("unreachable")
        self.assertFalse(monitor.is_primary())

        monitor.close()
        mock_client.close.assert_called_once()

    def test_health_endpoint_unhealthy_when_either_check_is_false(self):
        vip_monitor = MagicMock(spec=VIPMonitor)
        mongo_monitor = MagicMock(spec=MongoMonitor)
        test_app = create_app(vip_monitor=vip_monitor, mongo_monitor=mongo_monitor)

        health_route = next(
            route.endpoint for route in test_app.routes if route.path == "/health"
        )

        vip_monitor.check_vip.return_value = True
        mongo_monitor.is_primary.return_value = False
        self.assertEqual(
            health_route(),
            {
                "status": "unhealthy",
                "is_vip_present": True,
                "is_mongo_primary": False,
            },
        )

        vip_monitor.check_vip.return_value = False
        mongo_monitor.is_primary.return_value = True
        self.assertEqual(
            health_route(),
            {
                "status": "unhealthy",
                "is_vip_present": False,
                "is_mongo_primary": True,
            },
        )


class TestMongoContainerStart(unittest.TestCase):
    @patch("mongo_monitor.subprocess.run")
    def test_skips_when_container_already_running(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="true\n", stderr="")
        manager = MongoContainerManager(container_name="mongo")

        result = manager.start_container()

        self.assertEqual(
            result,
            {
                "status": "already_exists",
                "container_name": "mongo",
                "running": True,
                "created": False,
            },
        )
        mock_run.assert_called_once_with(
            ["docker", "inspect", "-f", "{{.State.Running}}", "mongo"],
            capture_output=True,
            text=True,
            timeout=10,
        )

    @patch("command_runner.subprocess.Popen")
    @patch("mongo_monitor.subprocess.run")
    def test_starts_existing_stopped_container(self, mock_run, mock_popen):
        mock_run.return_value = MagicMock(returncode=0, stdout="false\n", stderr="")
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["mongo\n"])
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc
        manager = MongoContainerManager(container_name="mongo")

        result = manager.start_container()

        self.assertEqual(
            result,
            {
                "status": "started",
                "container_name": "mongo",
                "running": True,
                "created": False,
            },
        )
        mock_popen.assert_called_once_with(
            ["docker", "start", "mongo"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    @patch("command_runner.subprocess.Popen")
    @patch("mongo_monitor.subprocess.run")
    def test_creates_and_starts_container_via_compose_when_missing(
        self, mock_run, mock_popen
    ):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="Error: No such object: mongo\n",
        )
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["Container mongo Starting\n", "Container mongo Started\n"])
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc
        manager = MongoContainerManager(
            container_name="mongo",
            compose_file="mongo.yml",
        )

        result = manager.start_container()

        self.assertEqual(
            result,
            {
                "status": "created",
                "container_name": "mongo",
                "running": True,
                "created": True,
            },
        )
        mock_popen.assert_called_once_with(
            ["docker", "compose", "-f", str(manager.compose_file), "up", "-d"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    @patch("mongo_monitor.subprocess.run")
    def test_raises_when_docker_inspect_fails_unexpectedly(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="permission denied while trying to connect to the Docker daemon socket",
        )
        manager = MongoContainerManager(container_name="mongo")

        with self.assertRaises(RuntimeError):
            manager.start_container()

    def test_mongo_start_endpoint_returns_result_and_handles_errors(self):
        manager = MagicMock(spec=MongoContainerManager)
        test_app = create_app(mongo_container_manager=manager)
        start_route = next(
            route.endpoint for route in test_app.routes if route.path == "/mongo/start"
        )

        manager.start_container.return_value = {
            "status": "already_exists",
            "container_name": "mongo",
            "running": True,
            "created": False,
        }
        self.assertEqual(start_route()["status"], "already_exists")

        manager.start_container.side_effect = RuntimeError("docker unavailable")
        with self.assertRaises(HTTPException) as ctx:
            start_route()
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.detail, "docker unavailable")

    def test_mongo_delete_endpoint_returns_result_and_handles_errors(self):
        manager = MagicMock(spec=MongoContainerManager)
        test_app = create_app(mongo_container_manager=manager)
        delete_route = next(
            route.endpoint
            for route in test_app.routes
            if route.path == "/mongo" and "DELETE" in route.methods
        )

        manager.delete_container.return_value = {
            "status": "deleted",
            "container_name": "mongo",
            "deleted": True,
        }
        self.assertEqual(delete_route()["status"], "deleted")

        manager.delete_container.side_effect = RuntimeError("docker unavailable")
        with self.assertRaises(HTTPException) as ctx:
            delete_route()
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.detail, "docker unavailable")


class TestLoggerFormatting(unittest.TestCase):
    def test_consecutive_logs_always_include_date_and_time(self):
        import logging
        from logger import get_logger

        buffer = io.StringIO()
        test_console = Console(file=buffer, force_terminal=False, width=120)
        logger = get_logger("TEST-LOGGER")
        rich_handler = next(
            h for h in logging.getLogger().handlers if isinstance(h, RichHandler)
        )
        rich_handler.console = test_console

        logger.info("first message")
        logger.info("second message")

        lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertRegex(line, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+INFO")

        # Restore default handler state for any subsequent tests
        get_logger()


class TestKeepalivedRestart(unittest.TestCase):
    @patch("command_runner.subprocess.Popen")
    @patch("vip_monitor.os.geteuid", return_value=1000)
    def test_restart_uses_sudo_when_not_root(self, _mock_euid, mock_popen):
        mock_proc = MagicMock()
        mock_proc.stdout = iter([])
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        manager = KeepalivedManager(service_name="keepalived")
        result = manager.restart()

        self.assertEqual(
            result,
            {"status": "restarted", "service_name": "keepalived"},
        )
        mock_popen.assert_called_once_with(
            ["sudo", "-n", "systemctl", "restart", "keepalived"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    @patch("command_runner.subprocess.Popen")
    def test_restart_without_sudo_when_disabled(self, mock_popen):
        mock_proc = MagicMock()
        mock_proc.stdout = iter([])
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        manager = KeepalivedManager(service_name="keepalived", use_sudo=False)
        result = manager.restart()

        self.assertEqual(result["status"], "restarted")
        mock_popen.assert_called_once_with(
            ["systemctl", "restart", "keepalived"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def test_keepalived_restart_endpoint_returns_result_and_handles_errors(self):
        manager = MagicMock(spec=KeepalivedManager)
        test_app = create_app(keepalived_manager=manager)
        restart_route = next(
            route.endpoint
            for route in test_app.routes
            if route.path == "/keepalived/restart"
        )

        manager.restart.return_value = {
            "status": "restarted",
            "service_name": "keepalived",
        }
        self.assertEqual(restart_route()["status"], "restarted")

        manager.restart.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=["sudo", "-n", "systemctl", "restart", "keepalived"],
            output="sudo: a password is required",
        )
        with self.assertRaises(HTTPException) as ctx:
            restart_route()
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.detail, "sudo: a password is required")


class TestArbitorContainerStart(unittest.TestCase):
    @patch("command_runner.subprocess.Popen")
    @patch("mongo_monitor.subprocess.run")
    def test_creates_arbitor_via_compose_when_missing(self, mock_run, mock_popen):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="Error: No such object: arbitor\n",
        )
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["Container arbitor Starting\n", "Container arbitor Started\n"])
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        manager = MongoContainerManager(
            container_name="arbitor",
            compose_file="arbitor.yml",
            label="Arbitor",
        )
        result = manager.start_container()

        self.assertEqual(
            result,
            {
                "status": "created",
                "container_name": "arbitor",
                "running": True,
                "created": True,
            },
        )
        mock_popen.assert_called_once_with(
            ["docker", "compose", "-f", str(manager.compose_file), "up", "-d"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def test_arbitor_start_endpoint_returns_result_and_handles_errors(self):
        manager = MagicMock(spec=MongoContainerManager)
        test_app = create_app(arbitor_container_manager=manager)
        start_route = next(
            route.endpoint for route in test_app.routes if route.path == "/arbitor/start"
        )

        manager.start_container.return_value = {
            "status": "already_exists",
            "container_name": "arbitor",
            "running": True,
            "created": False,
        }
        self.assertEqual(start_route()["status"], "already_exists")

        manager.start_container.side_effect = RuntimeError("docker unavailable")
        with self.assertRaises(HTTPException) as ctx:
            start_route()
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.detail, "docker unavailable")

    @patch("command_runner.subprocess.Popen")
    @patch("mongo_monitor.subprocess.run")
    def test_deletes_existing_arbitor_container(self, mock_run, mock_popen):
        mock_run.return_value = MagicMock(returncode=0, stdout="true\n", stderr="")
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["arbitor\n"])
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        manager = MongoContainerManager(
            container_name="arbitor",
            compose_file="arbitor.yml",
            label="Arbitor",
        )
        result = manager.delete_container()

        self.assertEqual(
            result,
            {
                "status": "deleted",
                "container_name": "arbitor",
                "deleted": True,
            },
        )
        mock_popen.assert_called_once_with(
            ["docker", "rm", "-f", "arbitor"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    @patch("command_runner.subprocess.Popen")
    @patch("mongo_monitor.subprocess.run")
    def test_delete_arbitor_skips_when_missing(self, mock_run, mock_popen):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="Error: No such object: arbitor\n",
        )
        manager = MongoContainerManager(
            container_name="arbitor",
            compose_file="arbitor.yml",
            label="Arbitor",
        )

        result = manager.delete_container()

        self.assertEqual(
            result,
            {
                "status": "not_found",
                "container_name": "arbitor",
                "deleted": False,
            },
        )
        mock_popen.assert_not_called()

    def test_arbitor_delete_endpoint_returns_result_and_handles_errors(self):
        manager = MagicMock(spec=MongoContainerManager)
        test_app = create_app(arbitor_container_manager=manager)
        delete_route = next(
            route.endpoint
            for route in test_app.routes
            if route.path == "/arbitor" and "DELETE" in route.methods
        )

        manager.delete_container.return_value = {
            "status": "deleted",
            "container_name": "arbitor",
            "deleted": True,
        }
        self.assertEqual(delete_route()["status"], "deleted")

        manager.delete_container.side_effect = RuntimeError("docker unavailable")
        with self.assertRaises(HTTPException) as ctx:
            delete_route()
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(ctx.exception.detail, "docker unavailable")


class TestMongoReplicaSet(unittest.TestCase):
    def test_build_init_config_uses_self_node_only(self):
        manager = MongoReplicaSetManager(
            self_node_ip="192.168.6.251",
            other_node_ip="192.168.6.252",
            mongo_port=27017,
            arbitor_port=27018,
            default_rs_name="rs0",
        )

        config = manager.build_init_config()

        self.assertEqual(
            config,
            {
                "_id": "rs0",
                "members": [{"_id": 0, "host": "192.168.6.251:27017"}],
            },
        )

    def test_default_peer_members_include_other_node_and_arbitor(self):
        manager = MongoReplicaSetManager(
            self_node_ip="192.168.6.251",
            other_node_ip="192.168.6.252",
            mongo_port=27017,
            arbitor_port=27018,
        )
        members = manager._default_peer_members()
        self.assertEqual(
            [(m.host, m.arbiter_only) for m in members],
            [
                ("192.168.6.252:27017", False),
                ("192.168.6.252:27018", True),
            ],
        )

        override_manager = MongoReplicaSetManager(
            self_node_ip="192.168.6.251",
            other_node_ip="192.168.6.252",
            arbitor_node_ip="192.168.6.253",
        )
        self.assertEqual(
            override_manager._default_peer_members()[1].host,
            "192.168.6.253:27018",
        )

    @patch("mongo_monitor.MongoClient")
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_initiate_runs_replset_initiate_with_self_node(
        self, _mock_reach, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.admin.command.side_effect = [
            OperationFailure("no replset config has been received", code=94),
            {"ok": 1},
        ]

        manager = MongoReplicaSetManager(
            uri="mongodb://localhost:27017",
            username="nido",
            password="nido@123",
            self_node_ip="192.168.1.6",
            other_node_ip="192-168-5-249",
        )
        result = manager.initiate()

        self.assertEqual(
            result,
            {
                "status": "initialized",
                "rs_name": "rs0",
                "members": [{"_id": 0, "host": "192.168.1.6:27017"}],
            },
        )
        mock_client_cls.assert_called_once_with(
            "mongodb://localhost:27017",
            serverSelectionTimeoutMS=15000,
            connectTimeoutMS=15000,
            socketTimeoutMS=15000,
            directConnection=True,
            username="nido",
            password="nido@123",
            authSource="admin",
        )
        self.assertEqual(
            mock_client.admin.command.call_args_list[0].args,
            ("replSetGetStatus",),
        )
        self.assertEqual(
            mock_client.admin.command.call_args_list[1].args,
            ("replSetInitiate", {"_id": "rs0", "members": [{"_id": 0, "host": "192.168.1.6:27017"}]}),
        )
        mock_client.close.assert_called_once()

    @patch("mongo_monitor.MongoClient")
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_initiate_returns_already_initialized_when_active(
        self, _mock_reach, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.admin.command.return_value = {"set": "rs0", "ok": 1}

        manager = MongoReplicaSetManager(
            self_node_ip="192.168.1.6",
            other_node_ip="192-168-5-249",
        )
        result = manager.initiate()

        self.assertEqual(result["status"], "already_initialized")
        self.assertEqual(result["rs_name"], "rs0")
        mock_client.admin.command.assert_called_once_with("replSetGetStatus")
        mock_client.close.assert_called_once()

    @patch("mongo_monitor.MongoClient")
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_initiate_raises_when_in_progress_not_yet_initialized(
        self, _mock_reach, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.admin.command.side_effect = [
            OperationFailure("no replset config has been received", code=94),
            OperationFailure("already initialized", code=23),
            OperationFailure("no replset config has been received", code=94),
        ]

        manager = MongoReplicaSetManager(
            self_node_ip="192.168.1.6",
            other_node_ip="192-168-5-249",
        )
        with self.assertRaises(RuntimeError):
            manager.initiate()

        mock_client.close.assert_called_once()

    @patch("mongo_monitor.MongoClient")
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_add_members_reconfigures_existing_replica_set(
        self, _mock_reach, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.admin.command.side_effect = [
            {
                "config": {
                    "_id": "rs0",
                    "version": 1,
                    "members": [{"_id": 0, "host": "192.168.1.6:27017"}],
                }
            },
            {"ok": 1},
        ]

        manager = MongoReplicaSetManager(
            self_node_ip="192.168.1.6",
            other_node_ip="192-168-5-249",
        )
        result = manager.add_members()

        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["rs_name"], "rs0")
        self.assertEqual(
            result["added_members"],
            [
                {"_id": 1, "host": "192-168-5-249:27017"},
                {"_id": 2, "host": "192-168-5-249:27018", "arbiterOnly": True},
            ],
        )
        reconfig_call = mock_client.admin.command.call_args_list[1].args
        self.assertEqual(reconfig_call[0], "replSetReconfig")
        self.assertEqual(reconfig_call[1]["version"], 2)
        self.assertEqual(len(reconfig_call[1]["members"]), 3)
        mock_client.close.assert_called_once()

    @patch("mongo_monitor.MongoClient")
    def test_add_members_returns_already_configured_when_present(self, mock_client_cls):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.admin.command.return_value = {
            "config": {
                "_id": "rs0",
                "version": 2,
                "members": [
                    {"_id": 0, "host": "192.168.1.6:27017"},
                    {"_id": 1, "host": "192-168-5-249:27017"},
                    {"_id": 2, "host": "192-168-5-249:27018", "arbiterOnly": True},
                ],
            }
        }

        manager = MongoReplicaSetManager(
            self_node_ip="192.168.1.6",
            other_node_ip="192-168-5-249",
        )
        result = manager.add_members()

        self.assertEqual(result["status"], "already_configured")
        self.assertEqual(result["added_members"], [])
        mock_client.admin.command.assert_called_once_with("replSetGetConfig")
        mock_client.close.assert_called_once()

    @patch("mongo_monitor.MongoClient")
    @patch.object(
        MongoReplicaSetManager,
        "_find_unreachable_members",
        return_value=["192-168-5-249:27017"],
    )
    def test_add_members_raises_when_peer_unreachable(self, _mock_reach, mock_client_cls):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.admin.command.return_value = {
            "config": {
                "_id": "rs0",
                "version": 1,
                "members": [{"_id": 0, "host": "192.168.1.6:27017"}],
            }
        }

        manager = MongoReplicaSetManager(
            self_node_ip="192.168.1.6",
            other_node_ip="192-168-5-249",
        )
        with self.assertRaises(RuntimeError) as ctx:
            manager.add_members()

        self.assertIn("192-168-5-249:27017", str(ctx.exception))
        mock_client.close.assert_called_once()

    def test_replica_set_endpoints_support_optional_bodies_and_errors(self):
        manager = MagicMock(spec=MongoReplicaSetManager)
        test_app = create_app(mongo_replica_set_manager=manager)
        init_route = next(
            route.endpoint
            for route in test_app.routes
            if route.path == "/mongo/replica-set"
        )
        add_members_route = next(
            route.endpoint
            for route in test_app.routes
            if route.path == "/mongo/replica-set/members"
        )

        manager.initiate.return_value = {
            "status": "initialized",
            "rs_name": "rs0",
            "members": [{"_id": 0, "host": "192.168.1.6:27017"}],
        }
        self.assertEqual(init_route(payload=None)["status"], "initialized")
        manager.initiate.assert_called_with(rs_name=None, host=None)

        init_payload = ReplicaSetInitRequest(rs_name="custom-rs", host="10.0.0.1:27017")
        init_route(payload=init_payload)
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
        self.assertEqual(add_members_route(payload=None)["status"], "updated")
        manager.add_members.assert_called_with(members=None)

        add_payload = ReplicaSetAddMembersRequest.model_validate(
            {
                "members": [
                    {"host": "10.0.0.2:27017"},
                    {"host": "10.0.0.2:27018", "arbiterOnly": True},
                ]
            }
        )
        add_members_route(payload=add_payload)
        manager.add_members.assert_called_with(members=add_payload.members)

        manager.initiate.side_effect = ValueError("SELF_NODE_IP is required")
        with self.assertRaises(HTTPException) as bad_req:
            init_route(payload=None)
        self.assertEqual(bad_req.exception.status_code, 400)

        manager.add_members.side_effect = ConnectionFailure("mongo unreachable")
        with self.assertRaises(HTTPException) as server_err:
            add_members_route(payload=None)
        self.assertEqual(server_err.exception.status_code, 500)


if __name__ == "__main__":
    unittest.main()
