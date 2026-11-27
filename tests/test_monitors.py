import subprocess
import unittest
from unittest.mock import MagicMock, patch

from pymongo.errors import ConnectionFailure

from app.monitors.mongo import MongoMonitor
from app.monitors.node import NodeMonitor
from app.monitors.vip import NodeRole, VIPMonitor


class TestVIPMonitorRole(unittest.TestCase):
    def setUp(self):
        self.monitor = VIPMonitor("192.168.1.200")

    @patch("app.monitors.vip.subprocess.run")
    def test_vip_present_marks_node_primary(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="2: eth0    inet 192.168.1.200/24 brd 192.168.1.255 scope global eth0\n"
        )

        has_vip = self.monitor.check_vip()

        self.assertTrue(has_vip)
        self.assertEqual(self.monitor.role, NodeRole.PRIMARY)
        self.assertTrue(self.monitor.is_primary)

    @patch("app.monitors.vip.subprocess.run")
    def test_vip_absent_marks_node_secondary(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="2: eth0    inet 192.168.1.10/24 brd 192.168.1.255 scope global eth0\n"
        )

        role = self.monitor.get_role()

        self.assertEqual(role, NodeRole.SECONDARY)
        self.assertEqual(self.monitor.role, NodeRole.SECONDARY)
        self.assertFalse(self.monitor.is_primary)

    @patch("app.monitors.vip.subprocess.run")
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

    @patch("app.monitors.vip.subprocess.run")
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

        with self.assertNoLogs("HA-AGENT", level="INFO"):
            nm.check_node(role=NodeRole.PRIMARY)

        mock_ping.return_value = True
        with self.assertLogs("HA-AGENT", level="INFO") as recovered_logs:
            nm.check_node(role=NodeRole.PRIMARY)
        self.assertEqual(len(recovered_logs.output), 1)

        with self.assertNoLogs("HA-AGENT", level="INFO"):
            nm.check_node(role=NodeRole.PRIMARY)


class TestMongoMonitor(unittest.TestCase):
    @patch("app.monitors.mongo.MongoClient")
    @patch.object(MongoMonitor, "_is_tcp_reachable", return_value=False)
    def test_mongo_monitor_fails_fast_when_tcp_unreachable(
        self, _mock_tcp, mock_client_cls
    ):
        monitor = MongoMonitor(uri="mongodb://localhost:27017", timeout_ms=1000)

        self.assertFalse(monitor.is_primary())
        mock_client_cls.assert_not_called()

    @patch("app.monitors.mongo.MongoClient")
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
        self.assertFalse(monitor.is_healthy())

        mock_client.admin.command.side_effect = None
        mock_client.admin.command.return_value = {"ok": 1.0, "secondary": True}
        self.assertTrue(monitor.is_healthy())

        monitor.close()
        mock_client.close.assert_called_once()
