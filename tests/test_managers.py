import io
import json
import subprocess
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from pymongo.errors import OperationFailure

from app.managers.cluster_sync import PrimaryClusterSync, SecondaryClusterSync
from app.managers.container import ContainerHealth, DockerContainerManager
from app.managers.failover import PrimaryFailoverManager
from app.managers.keepalived import KeepalivedManager
from app.managers.replica_set import MongoReplicaSetManager
from app.monitors.mongo import MongoMonitor
from app.monitors.node import NodeMonitor


class TestMongoContainerManager(unittest.TestCase):
    @patch("app.managers.container.subprocess.run")
    def test_skips_when_container_already_running(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="true\n", stderr="")
        manager = DockerContainerManager(container_name="mongo")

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

    @patch("app.core.command_runner.subprocess.Popen")
    @patch("app.managers.container.subprocess.run")
    def test_starts_existing_stopped_container(self, mock_run, mock_popen):
        mock_run.return_value = MagicMock(returncode=0, stdout="false\n", stderr="")
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["mongo\n"])
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc
        manager = DockerContainerManager(container_name="mongo")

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

    @patch("app.core.command_runner.subprocess.Popen")
    @patch("app.managers.container.subprocess.run")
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
        manager = DockerContainerManager(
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

    @patch("app.managers.container.subprocess.run")
    def test_raises_when_docker_inspect_fails_unexpectedly(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="permission denied while trying to connect to the Docker daemon socket",
        )
        manager = DockerContainerManager(container_name="mongo")

        with self.assertRaises(RuntimeError):
            manager.start_container()

    @patch("app.core.command_runner.subprocess.Popen")
    @patch("app.managers.container.subprocess.run")
    def test_deletes_running_mongo_gracefully_without_removing_volumes(
        self, mock_run, mock_popen
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout="true\n", stderr="")
        mock_proc_stop = MagicMock(stdout=iter(["mongo\n"]))
        mock_proc_stop.wait.return_value = 0
        mock_proc_rm = MagicMock(stdout=iter(["mongo\n"]))
        mock_proc_rm.wait.return_value = 0
        mock_popen.side_effect = [mock_proc_stop, mock_proc_rm]

        manager = DockerContainerManager(container_name="mongo")
        result = manager.delete_container()

        self.assertEqual(
            result,
            {
                "status": "deleted",
                "container_name": "mongo",
                "deleted": True,
                "volume_preserved": True,
            },
        )
        self.assertEqual(
            [call.args[0] for call in mock_popen.call_args_list],
            [["docker", "stop", "mongo"], ["docker", "rm", "mongo"]],
        )


class TestArbitorContainerManager(unittest.TestCase):
    @patch("app.core.command_runner.subprocess.Popen")
    @patch("app.managers.container.subprocess.run")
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

        manager = DockerContainerManager(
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

    @patch("app.core.command_runner.subprocess.Popen")
    @patch("app.managers.container.subprocess.run")
    def test_deletes_existing_arbitor_container(self, mock_run, mock_popen):
        mock_run.return_value = MagicMock(returncode=0, stdout="false\n", stderr="")
        mock_proc = MagicMock()
        mock_proc.stdout = iter(["arbitor\n"])
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        manager = DockerContainerManager(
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
                "volume_preserved": True,
            },
        )
        mock_popen.assert_called_once_with(
            ["docker", "rm", "arbitor"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    @patch("app.core.command_runner.subprocess.Popen")
    @patch("app.managers.container.subprocess.run")
    def test_delete_arbitor_skips_when_missing(self, mock_run, mock_popen):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="Error: No such object: arbitor\n",
        )
        manager = DockerContainerManager(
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
                "volume_preserved": True,
            },
        )
        mock_popen.assert_not_called()


class TestKeepalivedManager(unittest.TestCase):
    @patch("app.core.command_runner.subprocess.Popen")
    @patch("app.managers.keepalived.os.geteuid", return_value=1000)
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

    @patch("app.core.command_runner.subprocess.Popen")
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


class TestMongoReplicaSetManager(unittest.TestCase):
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

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=False)
    def test_connect_fails_fast_when_local_mongo_unreachable(
        self, _mock_local_reach, mock_client_cls
    ):
        manager = MongoReplicaSetManager(
            uri="mongodb://localhost:27017",
            self_node_ip="192.168.1.6",
            other_node_ip="192-168-5-249",
        )
        with self.assertRaises(RuntimeError) as ctx:
            manager.add_members()

        self.assertIn("Local MongoDB is not reachable", str(ctx.exception))
        mock_client_cls.assert_not_called()

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_initiate_runs_replset_initiate_with_self_node(
        self, _mock_reach, _mock_local_reach, mock_client_cls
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
            (
                "replSetInitiate",
                {"_id": "rs0", "members": [{"_id": 0, "host": "192.168.1.6:27017"}]},
            ),
        )
        mock_client.close.assert_called_once()

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_initiate_returns_already_initialized_when_active(
        self, _mock_reach, _mock_local_reach, mock_client_cls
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

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_initiate_raises_when_in_progress_not_yet_initialized(
        self, _mock_reach, _mock_local_reach, mock_client_cls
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

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_add_members_reconfigures_existing_replica_set(
        self, _mock_reach, _mock_local_reach, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        initial_cfg = {
            "_id": "rs0",
            "version": 1,
            "members": [{"_id": 0, "host": "192.168.1.6:27017"}],
        }
        mock_client.admin.command.side_effect = [
            {"config": initial_cfg},
            {"defaultWriteConcernSource": "implicit"},
            {"ok": 1},
            {"config": initial_cfg},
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
        self.assertEqual(
            mock_client.admin.command.call_args_list[1].args,
            ("getDefaultRWConcern",),
        )
        self.assertEqual(
            mock_client.admin.command.call_args_list[2].args,
            ("setDefaultRWConcern",),
        )
        self.assertEqual(
            mock_client.admin.command.call_args_list[2].kwargs,
            {"defaultWriteConcern": {"w": 1}},
        )
        reconfig_call = mock_client.admin.command.call_args_list[4].args
        self.assertEqual(reconfig_call[0], "replSetReconfig")
        self.assertEqual(reconfig_call[1]["version"], 2)
        self.assertEqual(len(reconfig_call[1]["members"]), 3)
        mock_client.close.assert_called_once()

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_add_members_skips_set_default_rw_concern_when_already_global(
        self, _mock_reach, _mock_local_reach, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        initial_cfg = {
            "_id": "rs0",
            "version": 1,
            "members": [{"_id": 0, "host": "192.168.1.6:27017"}],
        }
        mock_client.admin.command.side_effect = [
            {"config": initial_cfg},
            {"defaultWriteConcernSource": "global"},
            {"config": initial_cfg},
            {"ok": 1},
        ]

        manager = MongoReplicaSetManager(
            self_node_ip="192.168.1.6",
            other_node_ip="192-168-5-249",
        )
        result = manager.add_members()

        self.assertEqual(result["status"], "updated")
        self.assertEqual(
            [c.args[0] for c in mock_client.admin.command.call_args_list],
            ["replSetGetConfig", "getDefaultRWConcern", "replSetGetConfig", "replSetReconfig"],
        )
        mock_client.close.assert_called_once()

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members", return_value=[])
    def test_add_members_replaces_old_arbiter_on_role_swap(
        self, _mock_reach, _mock_local_reach, mock_client_cls
    ):
        from app.managers.replica_set import ReplicaSetMember

        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        cfg_with_old_arbiter = {
            "_id": "rs0",
            "version": 2,
            "members": [
                {"_id": 0, "host": "192.168.6.251:27017"},
                {"_id": 1, "host": "192.168.6.252:27017"},
                {"_id": 2, "host": "192.168.6.252:27018", "arbiterOnly": True},
            ],
        }
        cfg_without_arbiter = {
            "_id": "rs0",
            "version": 3,
            "members": [
                {"_id": 0, "host": "192.168.6.251:27017"},
                {"_id": 1, "host": "192.168.6.252:27017"},
            ],
        }
        mock_client.admin.command.side_effect = [
            {"config": cfg_with_old_arbiter},
            {"defaultWriteConcernSource": "global"},
            {"config": cfg_with_old_arbiter},
            {"ok": 1},
            {"config": cfg_without_arbiter},
            {"ok": 1},
        ]

        manager = MongoReplicaSetManager(
            self_node_ip="192.168.6.252",
            other_node_ip="192.168.6.251",
        )
        result = manager.add_members(
            members=[
                ReplicaSetMember(host="192.168.6.251:27017"),
                ReplicaSetMember(host="192.168.6.251:27018", arbiter_only=True),
            ]
        )

        self.assertEqual(result["status"], "updated")
        self.assertEqual(
            result["members"],
            [
                {"_id": 0, "host": "192.168.6.251:27017"},
                {"_id": 1, "host": "192.168.6.252:27017"},
                {"_id": 2, "host": "192.168.6.251:27018", "arbiterOnly": True},
            ],
        )
        reconfigs = [
            c.args[1]
            for c in mock_client.admin.command.call_args_list
            if c.args[0] == "replSetReconfig"
        ]
        self.assertEqual(len(reconfigs), 2)
        self.assertEqual(reconfigs[0]["version"], 3)
        self.assertEqual(len(reconfigs[0]["members"]), 2)
        self.assertEqual(reconfigs[1]["version"], 4)
        self.assertEqual(len(reconfigs[1]["members"]), 3)
        mock_client.close.assert_called_once()

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    def test_add_members_returns_already_configured_when_present(
        self, _mock_local_reach, mock_client_cls
    ):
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

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    @patch.object(
        MongoReplicaSetManager,
        "_find_unreachable_members",
        return_value=["192-168-5-249:27017"],
    )
    def test_add_members_raises_when_peer_unreachable(
        self, _mock_reach, _mock_local_reach, mock_client_cls
    ):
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

    @patch("app.managers.replica_set.MongoClient")
    @patch.object(MongoReplicaSetManager, "_is_local_mongo_reachable", return_value=True)
    @patch.object(MongoReplicaSetManager, "_find_unreachable_members")
    def test_swap_arbiter_replaces_self_arbiter_with_other_node_arbiter(
        self, mock_unreach, _mock_local_reach, mock_client_cls
    ):
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        cfg = {
            "_id": "rs0",
            "version": 2,
            "members": [
                {"_id": 0, "host": "192.168.6.251:27017"},
                {"_id": 1, "host": "192.168.6.252:27017"},
                {"_id": 2, "host": "192.168.6.252:27018", "arbiterOnly": True},
            ],
        }
        cfg_removed = {
            "_id": "rs0",
            "version": 3,
            "members": [
                {"_id": 0, "host": "192.168.6.251:27017"},
                {"_id": 1, "host": "192.168.6.252:27017"},
            ],
        }
        manager = MongoReplicaSetManager(
            self_node_ip="192.168.6.252",
            other_node_ip="192.168.6.251",
        )

        # Case 1: other node's arbitor not reachable yet -> wait
        mock_unreach.return_value = ["192.168.6.251:27018"]
        mock_client.admin.command.return_value = {"config": cfg}
        self.assertEqual(
            manager.swap_arbiter("192.168.6.252:27018", "192.168.6.251:27018"),
            "new_arbiter_unreachable",
        )

        # Case 2: peer data node unhealthy -> deferred
        mock_unreach.return_value = []
        mock_client.admin.command.side_effect = [
            {"config": cfg},
            {
                "members": [
                    {"name": "192.168.6.251:27017", "health": 0},
                    {"name": "192.168.6.252:27017", "health": 1},
                    {"name": "192.168.6.252:27018", "health": 1},
                ]
            },
        ]
        self.assertEqual(
            manager.swap_arbiter("192.168.6.252:27018", "192.168.6.251:27018"),
            "deferred",
        )

        # Case 3: both healthy -> remove self arbitor, add other node's arbitor
        mock_client.admin.command.side_effect = [
            {"config": cfg},
            {
                "members": [
                    {"name": "192.168.6.251:27017", "health": 1},
                    {"name": "192.168.6.252:27017", "health": 1},
                    {"name": "192.168.6.252:27018", "health": 1},
                ]
            },
            {"defaultWriteConcernSource": "global"},
            {"config": cfg},
            {"ok": 1},
            {"config": cfg_removed},
            {"ok": 1},
        ]
        self.assertEqual(
            manager.swap_arbiter("192.168.6.252:27018", "192.168.6.251:27018"),
            "swapped",
        )
        reconfigs = [
            c.args[1]
            for c in mock_client.admin.command.call_args_list
            if c.args[0] == "replSetReconfig"
        ]
        self.assertEqual(
            [m["host"] for m in reconfigs[0]["members"]],
            ["192.168.6.251:27017", "192.168.6.252:27017"],
        )
        self.assertEqual(
            [(m["host"], m.get("arbiterOnly", False)) for m in reconfigs[1]["members"]],
            [
                ("192.168.6.251:27017", False),
                ("192.168.6.252:27017", False),
                ("192.168.6.251:27018", True),
            ],
        )


class TestContainerHealthAndSecondarySync(unittest.TestCase):
    @patch("app.managers.container.subprocess.run")
    def test_get_health_states(self, mock_run):
        manager = DockerContainerManager(container_name="mongo")

        mock_run.return_value = MagicMock(
            returncode=1, stdout="", stderr="Error: No such object: mongo\n"
        )
        self.assertEqual(
            manager.get_health(),
            ContainerHealth(exists=False, running=False, healthy=False, health_status="missing"),
        )

        mock_run.return_value = MagicMock(returncode=0, stdout="false|unhealthy\n", stderr="")
        self.assertEqual(
            manager.get_health(),
            ContainerHealth(exists=True, running=False, healthy=False, health_status="stopped"),
        )

        mock_run.return_value = MagicMock(returncode=0, stdout="true|starting\n", stderr="")
        self.assertEqual(
            manager.get_health(),
            ContainerHealth(exists=True, running=True, healthy=False, health_status="starting"),
        )

        mock_run.return_value = MagicMock(returncode=0, stdout="true|healthy\n", stderr="")
        self.assertEqual(
            manager.get_health(),
            ContainerHealth(exists=True, running=True, healthy=True, health_status="healthy"),
        )

    @patch("app.managers.cluster_sync.urllib.request.urlopen")
    def test_secondary_sync_spins_up_waits_for_health_and_registers_once(
        self, mock_urlopen
    ):
        mongo_container = MagicMock(spec=DockerContainerManager)
        mongo_container.label = "Mongo"
        mongo_container.container_name = "mongo"
        arbitor_container = MagicMock(spec=DockerContainerManager)
        arbitor_container.label = "Arbitor"
        arbitor_container.container_name = "arbitor"

        # Cycle 1: both missing -> start both -> still starting
        mongo_container.get_health.side_effect = [
            ContainerHealth(exists=False, running=False, healthy=False, health_status="missing"),
            ContainerHealth(exists=True, running=True, healthy=False, health_status="starting"),
        ]
        arbitor_container.get_health.side_effect = [
            ContainerHealth(exists=False, running=False, healthy=False, health_status="missing"),
            ContainerHealth(exists=True, running=True, healthy=False, health_status="starting"),
        ]

        sync = SecondaryClusterSync(
            mongo_container=mongo_container,
            arbitor_container=arbitor_container,
            primary_agent_url="http://192.168.6.251:8000",
            self_node_ip="192.168.6.252",
        )
        self.assertEqual(sync.ensure_synced(), "waiting_health")
        mongo_container.start_container.assert_called_once()
        arbitor_container.start_container.assert_called_once()
        mock_urlopen.assert_not_called()

        # Cycle 2: both healthy -> registers with primary agent
        mongo_container.get_health.side_effect = None
        arbitor_container.get_health.side_effect = None
        mongo_container.get_health.return_value = ContainerHealth(
            exists=True, running=True, healthy=True, health_status="healthy"
        )
        arbitor_container.get_health.return_value = ContainerHealth(
            exists=True, running=True, healthy=True, health_status="healthy"
        )
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = json.dumps({"status": "updated"}).encode("utf-8")
        mock_urlopen.return_value = mock_resp

        self.assertEqual(sync.ensure_synced(), "registered")
        req = mock_urlopen.call_args.args[0]
        self.assertEqual(req.full_url, "http://192.168.6.251:8000/mongo/replica-set/members")
        self.assertEqual(
            json.loads(req.data.decode("utf-8")),
            {
                "members": [
                    {"host": "192.168.6.252:27017"},
                    {"host": "192.168.6.252:27018", "arbiterOnly": True},
                ]
            },
        )

        # Cycle 3: stays registered without calling primary again
        self.assertEqual(sync.ensure_synced(), "already_registered")
        self.assertEqual(mock_urlopen.call_count, 1)

        # Reset allows re-registration if role flips later
        sync.reset()
        self.assertEqual(sync.ensure_synced(), "registered")
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("app.managers.cluster_sync.urllib.request.urlopen")
    def test_secondary_sync_retries_when_primary_returns_http_error(self, mock_urlopen):
        mongo_container = MagicMock(spec=DockerContainerManager)
        mongo_container.get_health.return_value = ContainerHealth(
            exists=True, running=True, healthy=True, health_status="healthy"
        )
        arbitor_container = MagicMock(spec=DockerContainerManager)
        arbitor_container.get_health.return_value = ContainerHealth(
            exists=True, running=True, healthy=True, health_status="healthy"
        )

        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="http://192.168.6.251:8000/mongo/replica-set/members",
            code=400,
            msg="Bad Request",
            hdrs=None,
            fp=io.BytesIO(b'{"detail": "Replica set is not initialized yet"}'),
        )

        sync = SecondaryClusterSync(
            mongo_container=mongo_container,
            arbitor_container=arbitor_container,
            primary_agent_url="http://192.168.6.251:8000",
            self_node_ip="192.168.6.252",
        )
        self.assertEqual(sync.ensure_synced(), "registration_failed")
        self.assertFalse(sync._registered)

    def test_primary_sync_spins_up_mongo_only_when_not_healthy(self):
        mongo_container = MagicMock(spec=DockerContainerManager)
        mongo_container.label = "Mongo"
        mongo_container.container_name = "mongo"
        mongo_container.get_health.side_effect = [
            ContainerHealth(exists=False, running=False, healthy=False, health_status="missing"),
            ContainerHealth(exists=True, running=True, healthy=False, health_status="starting"),
            ContainerHealth(exists=True, running=True, healthy=True, health_status="healthy"),
            ContainerHealth(exists=True, running=True, healthy=True, health_status="healthy"),
        ]
        replica_set_manager = MagicMock(spec=MongoReplicaSetManager)
        replica_set_manager.self_node_ip = ""
        replica_set_manager.initiate.return_value = {
            "status": "initialized",
            "rs_name": "rs0",
            "members": [{"_id": 0, "host": "192.168.6.251:27017"}],
        }

        sync = PrimaryClusterSync(
            mongo_container=mongo_container,
            replica_set_manager=replica_set_manager,
        )

        self.assertEqual(sync.ensure_mongo(), "waiting_health")
        mongo_container.start_container.assert_called_once()
        replica_set_manager.initiate.assert_not_called()

        self.assertEqual(sync.ensure_mongo(), "healthy")
        self.assertEqual(mongo_container.start_container.call_count, 1)
        replica_set_manager.initiate.assert_called_once()

        # Subsequent healthy cycles do not re-call initiate()
        self.assertEqual(sync.ensure_mongo(), "healthy")
        self.assertEqual(replica_set_manager.initiate.call_count, 1)

    def test_primary_sync_swaps_self_arbitor_and_deletes_local_container(self):
        mongo_container = MagicMock(spec=DockerContainerManager)
        mongo_container.label = "Mongo"
        mongo_container.container_name = "mongo"
        mongo_container.get_health.return_value = ContainerHealth(
            exists=True, running=True, healthy=True, health_status="healthy"
        )
        arbitor_container = MagicMock(spec=DockerContainerManager)
        arbitor_container.get_health.return_value = ContainerHealth(
            exists=True, running=True, healthy=True, health_status="healthy"
        )
        replica_set_manager = MagicMock(spec=MongoReplicaSetManager)
        replica_set_manager.self_node_ip = "192.168.6.252"
        replica_set_manager.other_node_ip = "192.168.6.251"
        replica_set_manager.arbitor_node_ip = ""
        replica_set_manager.arbitor_port = 27018
        replica_set_manager.initiate.return_value = {"status": "already_initialized"}
        replica_set_manager.swap_arbiter.side_effect = ["new_arbiter_unreachable", "swapped"]

        sync = PrimaryClusterSync(
            mongo_container=mongo_container,
            replica_set_manager=replica_set_manager,
            arbitor_container=arbitor_container,
        )

        # Wait while other node's arbitor is unreachable -> do not delete container yet
        self.assertEqual(sync.ensure_mongo(), "healthy")
        arbitor_container.delete_container.assert_not_called()

        # Once swapped -> deletes local arbitor container and stops re-checking RS
        self.assertEqual(sync.ensure_mongo(), "healthy")
        replica_set_manager.swap_arbiter.assert_called_with(
            "192.168.6.252:27018",
            "192.168.6.251:27018",
        )
        arbitor_container.delete_container.assert_called_once()

        # Next tick with no local container does not call swap_arbiter again
        arbitor_container.get_health.return_value = ContainerHealth(
            exists=False, running=False, healthy=False, health_status="missing"
        )
        self.assertEqual(sync.ensure_mongo(), "healthy")
        self.assertEqual(replica_set_manager.swap_arbiter.call_count, 2)


class TestPrimaryFailoverManager(unittest.TestCase):
    def _build_failover(self, threshold: int = 2, cooldown: int = 30):
        mongo_container = MagicMock(spec=DockerContainerManager)
        mongo_container.get_health.return_value = ContainerHealth(
            exists=True, running=True, healthy=True, health_status="healthy"
        )
        local_mongo = MagicMock(spec=MongoMonitor)
        peer_mongo = MagicMock(spec=MongoMonitor)
        node_monitor = MagicMock(spec=NodeMonitor)
        keepalived = MagicMock(spec=KeepalivedManager)
        failover = PrimaryFailoverManager(
            mongo_container=mongo_container,
            local_mongo_monitor=local_mongo,
            peer_mongo_monitor=peer_mongo,
            node_monitor=node_monitor,
            keepalived_manager=keepalived,
            failure_threshold=threshold,
            cooldown_seconds=cooldown,
        )
        return failover, mongo_container, local_mongo, peer_mongo, node_monitor, keepalived

    def test_restarts_keepalived_when_local_db_stopped_and_peer_healthy(self):
        failover, mc, local_mongo, peer_mongo, node_mon, keepalived = self._build_failover(
            threshold=2, cooldown=60
        )
        mc.get_health.return_value = ContainerHealth(
            exists=True, running=False, healthy=False, health_status="stopped"
        )
        local_mongo.is_healthy.return_value = False
        node_mon.is_online = True
        peer_mongo.is_healthy.return_value = True

        self.assertTrue(failover.should_defer_recovery())
        self.assertFalse(failover.check_and_failover("healthy"))
        keepalived.restart.assert_not_called()

        self.assertTrue(failover.check_and_failover("healthy"))
        keepalived.restart.assert_called_once()

    def test_restarts_keepalived_when_local_db_unhealthy_and_peer_healthy(self):
        failover, _mc, local_mongo, peer_mongo, node_mon, keepalived = self._build_failover(
            threshold=2, cooldown=60
        )
        local_mongo.is_healthy.return_value = False
        node_mon.is_online = True
        peer_mongo.is_healthy.return_value = True

        self.assertFalse(failover.check_and_failover("healthy"))
        keepalived.restart.assert_not_called()

        self.assertTrue(failover.check_and_failover("healthy"))
        keepalived.restart.assert_called_once()

        # Within cooldown: even after hitting threshold again, does not spam restart
        self.assertFalse(failover.check_and_failover("healthy"))
        self.assertFalse(failover.check_and_failover("healthy"))
        keepalived.restart.assert_called_once()

    def test_skips_restart_when_peer_node_or_db_unhealthy(self):
        failover, _mc, local_mongo, peer_mongo, node_mon, keepalived = self._build_failover(
            threshold=1
        )
        local_mongo.is_healthy.return_value = False

        node_mon.is_online = False
        peer_mongo.is_healthy.return_value = True
        self.assertFalse(failover.check_and_failover("healthy"))
        keepalived.restart.assert_not_called()

        node_mon.is_online = True
        peer_mongo.is_healthy.return_value = False
        self.assertFalse(failover.check_and_failover("healthy"))
        keepalived.restart.assert_not_called()

    def test_waits_without_failover_while_container_starting(self):
        failover, mc, _local_mongo, _peer_mongo, _node_mon, keepalived = self._build_failover(
            threshold=1
        )
        mc.get_health.return_value = ContainerHealth(
            exists=True, running=True, healthy=False, health_status="starting"
        )

        self.assertFalse(failover.check_and_failover("waiting_health"))
        self.assertEqual(failover.failure_count, 0)
        keepalived.restart.assert_not_called()
