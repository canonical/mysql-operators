# Copyright 2022 Canonical Ltd.
# See LICENSE file for licensing details.
#
# Learn more about testing at: https://juju.is/docs/sdk/testing

import unittest
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from charmlibs.rollingops import OperationResult
from charms.mysql.v0.mysql import MySQLUnableToGetMemberStateError
from ops.model import ActiveStatus, BlockedStatus, WaitingStatus
from ops.pebble import Layer
from ops.testing import Harness
from tenacity import RetryError, stop_after_attempt, wait_fixed

from charm import MySQLOperatorCharm
from constants import (
    BACKUPS_PASSWORD_KEY,
    CLUSTER_ADMIN_PASSWORD_KEY,
    MONITORING_PASSWORD_KEY,
    MYSQLD_EXPORTER_SERVICE,
    MYSQLD_LOCATION,
    MYSQLD_SERVICE,
    PASSWORD_LENGTH,
    ROOT_PASSWORD_KEY,
    SERVER_CONFIG_PASSWORD_KEY,
)
from k8s_helpers import KubernetesClientError
from mysql_k8s_helpers import MySQL, MySQLInitialiseMySQLDError

APP_NAME = "mysql-k8s"
UNIT_FQDN = "mysql-k8s-0.mysql-k8s-endpoints.model.svc.cluster.local."
REQUIRED_PASSWORD_KEYS = [
    ROOT_PASSWORD_KEY,
    MONITORING_PASSWORD_KEY,
    CLUSTER_ADMIN_PASSWORD_KEY,
    SERVER_CONFIG_PASSWORD_KEY,
    BACKUPS_PASSWORD_KEY,
]


class TestCharm(unittest.TestCase):
    def setUp(self) -> None:
        self.patcher = patch("lightkube.core.client.GenericSyncClient")
        self.patcher.start()
        self.harness = Harness(MySQLOperatorCharm)
        self.addCleanup(self.harness.cleanup)
        self.harness.begin()
        self.peer_relation_id = self.harness.add_relation("database-peers", "database-peers")
        self.restart_relation_id = self.harness.add_relation("restart", "restart")
        self.harness.add_relation_unit(self.peer_relation_id, f"{APP_NAME}/1")
        self.harness.update_relation_data(
            self.peer_relation_id,
            "mysql-k8s",
            {"cluster-name": "test_cluster", "cluster-set-domain-name": "test_cluster_set"},
        )
        self.charm = self.harness.charm
        self.maxDiff = None

    @pytest.fixture
    def use_caplog(self, caplog):
        self._caplog = caplog

    def layer_dict(self):
        mysqld_cmd = [
            MYSQLD_LOCATION,
            "--basedir=/usr",
            "--datadir=/var/lib/mysql",
            "--plugin-dir=/usr/lib/mysql/plugin",
            "--log-error=/var/log/mysql/error.log",
            f"--pid-file={self.charm.unit_label}.pid",
        ]
        return {
            "summary": "mysqld services layer",
            "description": "pebble config layer for mysqld safe and exporter",
            "services": {
                "mysqld": {
                    "override": "replace",
                    "summary": "mysql daemon",
                    "command": " ".join(mysqld_cmd),
                    "startup": "enabled",
                    "user": "mysql",
                    "group": "mysql",
                    "kill-delay": "24h",
                    "environment": {"MYSQLD_PARENT_PID": "1"},
                    "requires": ["mysql"],
                    "after": ["mysql"],
                },
                "mysql": {
                    "override": "replace",
                    "summary": "tail log",
                    "command": "tail -F /var/log/mysql/error.log",
                    "startup": "enabled",
                },
                "mysqld_exporter": {
                    "override": "replace",
                    "summary": "mysqld exporter",
                    "command": "/start-mysqld-exporter.sh",
                    "startup": "enabled",
                    "user": "mysql",
                    "group": "mysql",
                    "environment": {
                        "EXPORTER_USER": "monitoring",
                        "EXPORTER_PASS": self.charm.get_secret("app", "monitoring-password"),
                    },
                },
                "mysql-pitr-helper-collector": {
                    "command": "/start-mysql-pitr-helper-collector.sh",
                    "group": "mysql",
                    "override": "replace",
                    "startup": "disabled",
                    "summary": "mysql-pitr-helper binlogs collector",
                    "user": "mysql",
                },
            },
        }

    def tearDown(self) -> None:
        self.patcher.stop()

    def test_mysqld_layer(self):
        # Test layer property
        # Comparing output dicts
        self.assertEqual(self.charm._pebble_layer.to_dict(), self.layer_dict())

    @pytest.mark.usefixtures("without_juju_secrets")
    def test_on_leader_elected(self):
        # Test leader election setting of
        # peer relation data
        self.harness.set_leader()
        peer_data = self.harness.get_relation_data(self.peer_relation_id, self.charm.app)
        # Test passwords in content and length
        for password in REQUIRED_PASSWORD_KEYS:
            self.assertTrue(
                peer_data[password].isalnum() and len(peer_data[password]) == PASSWORD_LENGTH
            )

    def test_on_leader_elected_secrets(self):
        # Test leader election setting of secret data
        self.harness.set_leader()

        # > 3.1.7 changed way last revision secret is accessed (peek)
        secret_data = self.harness.model.get_secret(
            label="database-peers.mysql-k8s.app"
        ).peek_content()

        # Test passwords in content and length
        for password in REQUIRED_PASSWORD_KEYS:
            self.assertTrue(
                secret_data[password].isalnum() and len(secret_data[password]) == PASSWORD_LENGTH
            )

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("mysql_k8s_helpers.MySQL.install_plugins")
    @patch("mysql_k8s_helpers.MySQL.cluster_metadata_exists", return_value=False)
    @patch("mysql_k8s_helpers.MySQL.rescan_cluster")
    @patch("charms.mysql.v0.mysql.MySQLCharmBase.active_status_message", return_value="")
    @patch("upgrade.MySQLK8sUpgrade.idle", return_value=True)
    @patch("mysql_k8s_helpers.MySQL.write_content_to_file")
    @patch("mysql_k8s_helpers.MySQL.is_data_dir_initialised", return_value=False)
    @patch("mysql_k8s_helpers.MySQL.create_cluster_set")
    @patch("mysql_k8s_helpers.MySQL.initialize_juju_units_operations_table")
    @patch("mysql_k8s_helpers.MySQL.get_mysql_version", return_value="8.0.0")
    @patch("mysql_k8s_helpers.MySQL.wait_until_mysql_connection")
    @patch("mysql_k8s_helpers.MySQL.configure_mysql_router_roles")
    @patch("mysql_k8s_helpers.MySQL.configure_mysql_system_roles")
    @patch("mysql_k8s_helpers.MySQL.configure_mysql_system_users")
    @patch("mysql_k8s_helpers.MySQL.configure_instance")
    @patch("mysql_k8s_helpers.MySQL.create_cluster")
    @patch("mysql_k8s_helpers.MySQL.initialise_mysqld")
    @patch("mysql_k8s_helpers.MySQL.fix_data_dir")
    @patch("mysql_k8s_helpers.MySQL.is_instance_in_cluster")
    @patch("mysql_k8s_helpers.MySQL.get_member_state", return_value="ONLINE")
    @patch("mysql_k8s_helpers.MySQL.get_member_role", return_value="PRIMARY")
    @patch(
        "mysql_k8s_helpers.MySQL.get_innodb_buffer_pool_parameters",
        return_value=(123456, None, None),
    )
    @patch("mysql_k8s_helpers.MySQL.get_max_connections", return_value=120)
    @patch("mysql_k8s_helpers.MySQL.setup_logrotate_config")
    @patch("mysql_k8s_helpers.MySQL.set_operator_user_and_start_mysqld")
    def test_mysql_pebble_ready(
        self,
        _,
        __,
        _get_max_connections,
        _get_innodb_buffer_pool_parameters,
        _get_member_role,
        _get_member_state,
        _is_instance_in_cluster,
        _initialise_mysqld,
        _fix_data_dir,
        _create_cluster,
        _configure_instance,
        _configure_mysql_router_roles,
        _configure_mysql_system_roles,
        _configure_mysql_system_users,
        _wait_until_mysql_connection,
        _get_mysql_version,
        _initialize_juju_units_operations_table,
        _create_cluster_set,
        _is_data_dir_initialised,
        _write_content_to_file,
        _upgrade_idle,
        _active_status_message,
        _rescan_cluster,
        _cluster_metadata_exists,
        _install_plugins,
        _get_unit_address,
    ):
        # Check if initial plan is empty
        self.harness.set_can_connect("mysql", True)
        initial_plan = self.harness.get_container_pebble_plan("mysql")
        self.assertEqual(initial_plan.to_yaml(), "{}\n")

        # Trigger pebble ready before leader election
        self.harness.container_pebble_ready("mysql")
        self.assertTrue(isinstance(self.charm.unit.status, WaitingStatus))

        self.harness.set_leader()
        # Trigger pebble ready after leader election
        self.harness.container_pebble_ready("mysql")
        self.assertTrue(isinstance(self.charm.unit.status, ActiveStatus))

        # After configuration run, plan should be populated
        plan = self.harness.get_container_pebble_plan("mysql")
        self.assertEqual(
            plan.to_dict()["services"],  # pyright: ignore[reportTypedDictNotRequiredAccess]
            self.layer_dict()["services"],
        )

    @patch("charm.MySQLOperatorCharm.unit_initialized")
    @patch("charm.MySQLOperatorCharm.cluster_initialized", new_callable=PropertyMock)
    @patch("charm.MySQLOperatorCharm.join_unit_to_cluster")
    @patch("charm.MySQLOperatorCharm._configure_instance")
    @patch("charm.MySQLOperatorCharm._write_mysqld_configuration")
    @patch("upgrade.MySQLK8sUpgrade.idle", return_value=True)
    @patch("charm.MySQLOperatorCharm._mysql")
    def test_pebble_ready_set_data(
        self,
        mock_mysql,
        mock_upgrade_idle,
        mock_write_conf,
        mock_conf,
        mock_join,
        _cluster_initialized,
        _unit_initialized,
    ):
        mock_mysql.is_data_dir_initialised.return_value = False
        mock_mysql.get_member_role.return_value = "PRIMARY"
        mock_mysql.get_member_state.return_value = "ONLINE"
        self.harness.set_can_connect("mysql", True)
        self.harness.set_leader()

        mock_mysql.cluster_metadata_exists.return_value = False
        _cluster_initialized.return_value = False
        _unit_initialized.return_value = False

        # test on leader
        self.harness.set_leader(is_leader=True)
        self.harness.container_pebble_ready("mysql")
        self.assertEqual(self.charm.unit_peer_data["member-state"], "online")
        self.assertEqual(self.charm.unit_peer_data["member-role"], "primary")

        _cluster_initialized.return_value = True

        # test on non leader
        self.harness.set_leader(is_leader=False)
        self.harness.container_pebble_ready("mysql")
        self.assertEqual(self.charm.unit_peer_data["member-role"], "secondary")
        self.assertEqual(self.charm.unit_peer_data["member-state"], "waiting")

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("charm.MySQLOperatorCharm._mysql", new_callable=PropertyMock)
    def test_mysql_pebble_ready_non_leader(self, _mysql_mock, mock_get_unit_address):
        # Test pebble ready when not leader
        # Expect unit to be in waiting status
        self.harness.update_relation_data(
            self.peer_relation_id, f"{APP_NAME}/1", {"configured": "True"}
        )
        _mysql_mock.get_mysql_version.return_value = "8.0.25"
        self.charm._mysql = _mysql_mock
        self.harness.container_pebble_ready("mysql")
        self.assertTrue(isinstance(self.charm.unit.status, WaitingStatus))

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("charm.MySQLOperatorCharm._mysql")
    def test_mysql_pebble_ready_exception(self, _mysql_mock, mock_get_unit_address):
        # Test exception raised in bootstrapping
        self.harness.set_leader()
        self.charm._mysql = _mysql_mock
        _mysql_mock.render_mysqld_configuration.return_value = ("content", {"config": "data"})
        _mysql_mock.get_innodb_buffer_pool_parameters.return_value = (123456, None, None)
        _mysql_mock.initialise_mysqld.side_effect = MySQLInitialiseMySQLDError
        # Trigger pebble ready after leader election
        self.harness.container_pebble_ready("mysql")

        self.assertFalse(isinstance(self.charm.unit.status, ActiveStatus))

    @patch("charm.MySQLOperatorCharm._mysql_pebble_ready_checks", return_value=False)
    @patch("upgrade.MySQLK8sUpgrade.idle", return_value=True)
    @patch("charm.MySQLOperatorCharm._write_mysqld_configuration")
    def test_mysql_pebble_ready_k8s_api_denied(
        self, _write_mysqld_configuration, _upgrade_idle, _checks
    ):
        """When k8s API access is denied (no trust), pebble-ready defers and blocks."""
        from ops.charm import PebbleReadyEvent

        _write_mysqld_configuration.side_effect = KubernetesClientError

        event = MagicMock(spec=PebbleReadyEvent)
        event.workload = self.harness.charm.unit.get_container("mysql")

        self.charm._on_mysql_pebble_ready(event)

        event.defer.assert_called_once()
        self.assertTrue(isinstance(self.charm.unit.status, BlockedStatus))

    def test_on_config_changed(self):
        self.harness.update_relation_data(
            self.peer_relation_id,
            "mysql-k8s",
            {"cluster-name": "", "cluster-set-domain-name": "test_cluster_set"},
        )
        # Test config changed set of cluster name
        self.assertEqual(self.charm.peers.data[self.charm.app].get("cluster-name"), None)
        self.harness.set_leader()
        self.charm.on.config_changed.emit()
        # Cluster name is `cluster-<hash>`
        self.assertNotEqual(
            self.charm.peers.data[self.charm.app]["cluster-name"], "not_valid_cluster_name"
        )

    @patch(
        "charm.get_k8s_fqdn",
        return_value="mysql-k8s-0.mysql-k8s-endpoints.default.svc.cluster.local",
    )
    def test_get_unit_address(self, mock_get_k8s_fqdn):
        self.assertEqual(
            self.charm.get_unit_address(self.charm.unit),
            "mysql-k8s-0.mysql-k8s-endpoints.default.svc.cluster.local",
        )
        mock_get_k8s_fqdn.assert_called_once_with("mysql-k8s-0.mysql-k8s-endpoints", "mysql-k8s-0")

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("mysql_k8s_helpers.MySQL.is_data_dir_initialised", return_value=False)
    def test_mysql_property(self, _, mock_get_unit_address):
        # Test mysql property instance of mysql_k8s_helpers.MySQL
        # set leader and populate peer relation data
        self.harness.set_leader()
        self.harness.update_relation_data(
            self.peer_relation_id,
            f"{APP_NAME}/1",
            {
                "cluster-name": "cluster-1",
                "root-password": "root-password",
                "server-config-password": "server-config-password",
                "cluster-admin-password": "cluster-admin-password",
            },
        )

        mysql = self.charm._mysql
        self.assertTrue(isinstance(mysql, MySQL))

    @patch("charm.MySQLOperatorCharm._on_leader_elected")
    def test_get_secret(self, _):
        self.harness.set_leader()

        # Test application scope.
        assert self.charm.get_secret("app", "password") is None
        self.harness.update_relation_data(
            self.peer_relation_id, self.charm.app.name, {"password": "test-password"}
        )
        assert self.charm.get_secret("app", "password") == "test-password"

        # Test unit scope.
        assert self.charm.get_secret("unit", "password") is None
        self.harness.update_relation_data(
            self.peer_relation_id, self.charm.unit.name, {"password": "test-password"}
        )
        assert self.charm.get_secret("unit", "password") == "test-password"

    @pytest.mark.usefixtures("without_juju_secrets")
    @patch("charm.MySQLOperatorCharm._on_leader_elected")
    def test_set_secret_databag(self, _):
        self.harness.set_leader()

        # Test application scope.
        assert "password" not in self.harness.get_relation_data(
            self.peer_relation_id, self.charm.app.name
        )
        self.charm.set_secret("app", "password", "test-password")
        assert (
            self.harness.get_relation_data(self.peer_relation_id, self.charm.app.name)["password"]
            == "test-password"
        )

        # Test unit scope.
        assert "password" not in self.harness.get_relation_data(
            self.peer_relation_id, self.charm.unit.name
        )
        self.charm.set_secret("unit", "password", "test-password")
        assert (
            self.harness.get_relation_data(self.peer_relation_id, self.charm.unit.name)["password"]
            == "test-password"
        )

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("charm.MySQLOperatorCharm.unit_initialized", return_value=True)
    @patch("mysql_k8s_helpers.MySQL.is_cluster_replica", return_value=False)
    @patch("mysql_k8s_helpers.MySQL.remove_instance")
    @patch("mysql_k8s_helpers.MySQL.get_primary_label")
    @patch("mysql_k8s_helpers.MySQL.is_instance_in_cluster", return_value=True)
    def test_database_storage_detaching(
        self,
        mock_is_instance_in_cluster,
        mock_get_primary_label,
        mock_remove_instance,
        mock_is_cluster_replica,
        mock_unit_initialized,
        mock_get_unit_address,
    ):
        self.harness.update_relation_data(
            self.peer_relation_id,
            self.charm.app.name,
            {"cluster-name": "cluster-1", "cluster-set-domain-name": "cluster-1"},
        )
        mock_get_primary_label.return_value = self.charm.unit_label

        self.charm._on_database_storage_detaching(None)
        mock_remove_instance.assert_called_once_with(self.charm.unit_label, from_instance=None)

    @patch("k8s_helpers.KubernetesHelpers.create_endpoint_services")
    def test_create_endpoint_services(self, _create_endpoint_services):
        """_create_endpoint_services creates the primary & replicas k8s services.

        Pod labeling (update_endpoints) and readiness wait live in the relation
        handler, not here — early creation only cares about surfacing k8s API errors.
        """
        result = self.charm._create_endpoint_services()

        self.assertTrue(result)
        _create_endpoint_services.assert_called_once_with(["primary", "replicas"])

    @patch(
        "k8s_helpers.KubernetesHelpers.create_endpoint_services",
        side_effect=KubernetesClientError,
    )
    def test_create_endpoint_services_permission_denied(self, _create_endpoint_services):
        """When k8s service creation is denied (juju trust), unit is Blocked and returns False."""
        result = self.charm._create_endpoint_services()

        self.assertFalse(result)
        _create_endpoint_services.assert_called_once_with(["primary", "replicas"])
        self.assertTrue(isinstance(self.charm.unit.status, BlockedStatus))

    @patch("charm.MySQLOperatorCharm._create_endpoint_services")
    def test_on_start_creates_endpoint_services(self, _create_endpoint_services):
        """On start, the leader creates k8s endpoint services early in the lifecycle."""
        _create_endpoint_services.return_value = True
        self.harness.set_leader()
        self.charm.on.start.emit()

        _create_endpoint_services.assert_called_once()

    @patch("charm.MySQLOperatorCharm._create_endpoint_services")
    def test_on_start_non_leader_skips(self, _create_endpoint_services):
        """Non-leader units do not create endpoint services on start."""
        self.charm.on.start.emit()

        _create_endpoint_services.assert_not_called()

    @patch("charm.MySQLOperatorCharm._create_endpoint_services")
    def test_on_start_defers_when_not_trusted(self, _create_endpoint_services):
        """When service creation fails (no trust), start event is deferred for auto-retry."""
        _create_endpoint_services.return_value = False
        self.harness.set_leader()

        with patch("ops.charm.StartEvent.defer") as _defer:
            self.charm.on.start.emit()
            _defer.assert_called_once()

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("mysql_k8s_helpers.MySQL.release_lock")
    @patch("mysql_k8s_helpers.MySQL.get_lock_owner")
    def test_get_blocking_lock_owner_live_peer(
        self, _get_lock_owner, _release_lock, _get_unit_address
    ):
        """A lock held by a live peer blocks and is left alone."""
        _get_lock_owner.return_value = f"{APP_NAME}-1"

        assert self.charm.get_blocking_lock_owner("1.1.1.1", "unit-add") == f"{APP_NAME}-1"
        _release_lock.assert_not_called()

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("mysql_k8s_helpers.MySQL.release_lock")
    @patch("mysql_k8s_helpers.MySQL.get_lock_owner")
    def test_get_blocking_lock_owner_self_held(
        self, _get_lock_owner, _release_lock, _get_unit_address
    ):
        """A lock left behind by this very unit is reclaimed, not waited on."""
        _get_lock_owner.return_value = f"{APP_NAME}-0"

        assert self.charm.get_blocking_lock_owner("1.1.1.1", "unit-add") is None
        _release_lock.assert_called_once_with("1.1.1.1", f"{APP_NAME}-0", "unit-add")

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("mysql_k8s_helpers.MySQL.release_lock")
    @patch("mysql_k8s_helpers.MySQL.get_lock_owner")
    def test_get_blocking_lock_owner_departed_unit(
        self, _get_lock_owner, _release_lock, _get_unit_address
    ):
        """A lock left behind by a unit that is no longer a peer is reclaimed."""
        _get_lock_owner.return_value = f"{APP_NAME}-9"

        assert self.charm.get_blocking_lock_owner("1.1.1.1", "unit-add") is None
        _release_lock.assert_called_once_with("1.1.1.1", f"{APP_NAME}-9", "unit-add")

    @patch("charm.sleep")
    @patch("mysql_k8s_helpers.MySQL.is_instance_in_cluster", return_value=False)
    @patch("charm.MySQLOperatorCharm._get_primary_from_online_peer", return_value="2.2.2.2")
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="1.1.1.1")
    @patch("mysql_k8s_helpers.MySQL.get_cluster_node_count", return_value=1)
    @patch("mysql_k8s_helpers.MySQL.is_cluster_replica", return_value=False)
    @patch("mysql_k8s_helpers.MySQL.get_lock_owner")
    @patch("mysql_k8s_helpers.MySQL.release_lock")
    @patch("mysql_k8s_helpers.MySQL.stop_group_replication")
    @patch(
        "mysql_k8s_helpers.MySQL.get_cluster_status",
        return_value={"defaultReplicaSet": {"topology": {}}},
    )
    @patch("mysql_k8s_helpers.MySQL.add_instance_to_cluster")
    def test_join_unit_to_cluster_reclaims_own_stale_lock(
        self,
        _add_instance_to_cluster,
        _get_cluster_status,
        _stop_group_replication,
        _release_lock,
        _get_lock_owner,
        _is_cluster_replica,
        _get_cluster_node_count,
        _get_unit_address,
        _get_primary_from_online_peer,
        _is_instance_in_cluster,
        _sleep,
    ):
        """A unit that died holding the unit-add lock reclaims it and joins."""
        _get_lock_owner.return_value = f"{APP_NAME}-0"

        self.charm.join_unit_to_cluster()

        _release_lock.assert_called_once_with("2.2.2.2", f"{APP_NAME}-0", "unit-add")
        _add_instance_to_cluster.assert_called_once()
        self.assertTrue(isinstance(self.charm.unit.status, ActiveStatus))

    @patch("charm.MySQLOperatorCharm._pod_address", new_callable=PropertyMock)
    @patch("charm.resolve_addresses")
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_wait_until_unit_address_is_local(
        self, _get_unit_address, _resolve_addresses, _pod_address
    ):
        """One local answer is enough when a single confirmation is asked for."""
        _pod_address.return_value = "10.1.1.173"
        _resolve_addresses.return_value = {"10.1.1.173"}

        self.assertTrue(self.charm.wait_until_unit_address_is_local(confirmations=1))
        _resolve_addresses.assert_called_once_with(UNIT_FQDN)

    @patch("charm.MySQLOperatorCharm._pod_address", new_callable=PropertyMock)
    @patch("charm.resolve_addresses")
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_wait_until_unit_address_is_local_needs_consecutive_answers(
        self, _get_unit_address, _resolve_addresses, _pod_address
    ):
        """A local answer followed by a stale one restarts the confirmation count.

        Independent caches across DNS server replicas mean one local answer does
        not imply the next is local, which is how mysqld binds `admin_address`
        from a fresh answer and then fails Group Replication on a stale one.
        """
        _pod_address.return_value = "10.1.1.173"
        _resolve_addresses.side_effect = [
            {"10.1.1.173"},  # replica that caught up
            {"10.1.1.113"},  # replica still serving the previous address
            {"10.1.1.173"},
            {"10.1.1.173"},
            {"10.1.1.173"},
        ]

        with patch("charm.wait_fixed", return_value=wait_fixed(0)):
            self.assertTrue(self.charm.wait_until_unit_address_is_local(confirmations=3))

        self.assertEqual(_resolve_addresses.call_count, 5)

    @patch("charm.MySQLOperatorCharm._pod_address", new_callable=PropertyMock)
    @patch("charm.resolve_addresses")
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_wait_until_unit_address_is_local_waits_for_stale_dns(
        self, _get_unit_address, _resolve_addresses, _pod_address
    ):
        """A stale DNS answer is retried until the new pod address shows up."""
        _pod_address.return_value = "10.1.1.173"
        # 10.1.1.113 is the previous pod address, as served from the DNS cache
        _resolve_addresses.side_effect = [set(), {"10.1.1.113"}, {"10.1.1.173"}]

        with patch("charm.wait_fixed", return_value=wait_fixed(0)):
            self.assertTrue(self.charm.wait_until_unit_address_is_local(confirmations=1))

        self.assertEqual(_resolve_addresses.call_count, 3)

    @patch("charm.MySQLOperatorCharm._pod_address", new_callable=PropertyMock)
    @patch("charm.resolve_addresses", return_value={"10.1.1.113"})
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_wait_until_unit_address_is_local_times_out(
        self, _get_unit_address, _resolve_addresses, _pod_address
    ):
        """A DNS record that never updates times out instead of raising."""
        _pod_address.return_value = "10.1.1.173"

        self.assertFalse(self.charm.wait_until_unit_address_is_local(timeout=0))

    @patch("charm.MySQLOperatorCharm._pod_address", new_callable=PropertyMock, return_value=None)
    @patch("charm.resolve_addresses")
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_wait_until_unit_address_is_local_without_pod_address(
        self, _get_unit_address, _resolve_addresses, _pod_address
    ):
        """Without an address to compare against, the check is skipped."""
        self.assertTrue(self.charm.wait_until_unit_address_is_local())
        _resolve_addresses.assert_not_called()

    @patch("charm.MySQLOperatorCharm._execute_manual_rejoin")
    @patch("mysql_k8s_helpers.MySQL.is_cluster_auto_rejoin_ongoing", return_value=False)
    @patch("mysql_k8s_helpers.MySQL.reset_applier_relay_log")
    @patch("mysql_k8s_helpers.MySQL.is_applier_relay_log_corrupted", return_value=True)
    @patch("mysql_k8s_helpers.MySQL.get_member_state", return_value="ERROR")
    @patch("mysql_k8s_helpers.MySQL.get_member_role", return_value="UNKNOWN")
    @patch("charm.MySQLOperatorCharm.cluster_initialized", new_callable=PropertyMock)
    @patch("mysql_k8s_helpers.MySQL.is_mysqld_running", return_value=True)
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_crash_scenario_resets_corrupted_applier_relay_log(
        self,
        _get_unit_address,
        _is_mysqld_running,
        _cluster_initialized,
        _get_member_role,
        _get_member_state,
        _is_applier_relay_log_corrupted,
        _reset_applier_relay_log,
        _is_cluster_auto_rejoin_ongoing,
        _execute_manual_rejoin,
    ):
        """A member stuck on a torn relay log is reset and reported as offline."""
        _cluster_initialized.return_value = True
        self.harness.update_relation_data(
            self.peer_relation_id, f"{APP_NAME}/0", {"member-role": "secondary"}
        )
        self.harness.update_relation_data(
            self.peer_relation_id, f"{APP_NAME}/1", {"member-state": "online"}
        )

        self.charm._handle_potential_cluster_crash_scenario()

        _reset_applier_relay_log.assert_called_once()
        self.assertEqual(self.charm.unit_peer_data["member-state"], "offline")

    @patch("mysql_k8s_helpers.MySQL.start_group_replication")
    @patch("mysql_k8s_helpers.MySQL.stop_group_replication")
    @patch("mysql_k8s_helpers.MySQL.get_member_state", return_value="OFFLINE")
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_restart_group_replication_if_stopped(
        self,
        _get_unit_address,
        _get_member_state,
        _stop_group_replication,
        _start_group_replication,
    ):
        """An offline member has Group Replication restarted."""
        self.charm._restart_group_replication_if_stopped()

        _stop_group_replication.assert_called_once()
        _start_group_replication.assert_called_once()

    @patch("mysql_k8s_helpers.MySQL.start_group_replication")
    @patch("mysql_k8s_helpers.MySQL.stop_group_replication")
    @patch("mysql_k8s_helpers.MySQL.get_member_state", return_value="ONLINE")
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_restart_group_replication_if_stopped_online_member(
        self,
        _get_unit_address,
        _get_member_state,
        _stop_group_replication,
        _start_group_replication,
    ):
        """An online member is left alone."""
        self.charm._restart_group_replication_if_stopped()

        _stop_group_replication.assert_not_called()
        _start_group_replication.assert_not_called()

    @patch("mysql_k8s_helpers.MySQL.start_group_replication")
    @patch("mysql_k8s_helpers.MySQL.stop_group_replication")
    @patch(
        "mysql_k8s_helpers.MySQL.get_member_state",
        side_effect=MySQLUnableToGetMemberStateError,
    )
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_restart_group_replication_if_stopped_unknown_state(
        self,
        _get_unit_address,
        _get_member_state,
        _stop_group_replication,
        _start_group_replication,
    ):
        """An instance whose state cannot be read is treated as stopped.

        This is the failed Group Replication initialisation case (MY-011735):
        the member belongs to no group, so its state is not readable.
        """
        self.charm._restart_group_replication_if_stopped()

        _stop_group_replication.assert_called_once()
        _start_group_replication.assert_called_once()

    @patch("charm.MySQLOperatorCharm._restart_group_replication_if_stopped")
    @patch("mysql_k8s_helpers.MySQL.is_instance_in_cluster", return_value=False)
    @patch("mysql_k8s_helpers.MySQL.hold_if_recovering")
    @patch("mysql_k8s_helpers.MySQL.get_cluster_instance_count", return_value=2)
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_recover_unit_after_restart_restarts_group_replication(
        self,
        _get_unit_address,
        _get_cluster_instance_count,
        _hold_if_recovering,
        _is_instance_in_cluster,
        _restart_group_replication_if_stopped,
    ):
        """Group Replication is restarted only from the configured attempt on.

        mysqld starts Group Replication itself on boot and needs a few seconds to
        leave OFFLINE, so restarting on the first poll would churn the group
        membership on every roll.
        """
        with (
            patch("charm.wait_fixed", return_value=wait_fixed(0)),
            patch("charm.stop_after_attempt", return_value=stop_after_attempt(4)),
            patch("charm.GROUP_REPLICATION_RESTART_AFTER_ATTEMPTS", 3),
            self.assertRaises(RetryError),
        ):
            self.charm.recover_unit_after_restart()

        # attempts 1 and 2 are left alone, 3 and 4 restart it
        self.assertEqual(_restart_group_replication_if_stopped.call_count, 2)

    @patch("charm.MySQLOperatorCharm._restart_group_replication_if_stopped")
    @patch("mysql_k8s_helpers.MySQL.is_instance_in_cluster", return_value=False)
    @patch("mysql_k8s_helpers.MySQL.hold_if_recovering")
    @patch("mysql_k8s_helpers.MySQL.get_cluster_instance_count", return_value=2)
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_recover_unit_after_restart_leaves_early_attempts_alone(
        self,
        _get_unit_address,
        _get_cluster_instance_count,
        _hold_if_recovering,
        _is_instance_in_cluster,
        _restart_group_replication_if_stopped,
    ):
        """Group Replication is left alone while it is still expected to come up."""
        with (
            patch("charm.wait_fixed", return_value=wait_fixed(0)),
            patch("charm.stop_after_attempt", return_value=stop_after_attempt(2)),
            patch("charm.GROUP_REPLICATION_RESTART_AFTER_ATTEMPTS", 3),
            self.assertRaises(RetryError),
        ):
            self.charm.recover_unit_after_restart()

        _restart_group_replication_if_stopped.assert_not_called()

    @patch("mysql_k8s_helpers.MySQL.is_instance_in_cluster")
    @patch("mysql_k8s_helpers.MySQL.reboot_from_complete_outage")
    @patch("mysql_k8s_helpers.MySQL.get_cluster_instance_count", return_value=1)
    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value=UNIT_FQDN)
    def test_recover_unit_after_restart_single_member_during_scale_up(
        self,
        _get_unit_address,
        _get_cluster_instance_count,
        _reboot_from_complete_outage,
        _is_instance_in_cluster,
    ):
        """A single member cluster is rebooted even when more units are planned.

        Juju counts planned units before the new units join the cluster, so a
        restart racing a scale-up must not wait for the sole member to rejoin
        a group that has no other member to rejoin.
        """
        self.harness.set_planned_units(3)

        self.charm.recover_unit_after_restart()

        _reboot_from_complete_outage.assert_called_once()
        _is_instance_in_cluster.assert_not_called()

    def test_restart_does_not_preemptively_switch_primary(self):
        """Restart leaves the primary election to Group Replication.

        _restart() used to preemptively switch the primary to
        ``self.peers.units.pop()`` before restarting mysqld. That crashed the
        restart hook with ``KeyError: 'pop from an empty set'`` in the
        scale-up window (planned units are counted before the new units
        appear on the database-peers relation), and the switchover was
        dropped in review: Group Replication elects a new primary on its own
        when the old one stops. The peers-present case is the strongest
        witness here, as it is where the old preemptive switch actually ran.
        """
        self.harness.set_planned_units(3)

        mock_container = MagicMock()
        mock_container.can_connect.return_value = True
        mock_mysql = MagicMock()
        mock_mysql.get_primary_label.return_value = self.charm.unit_label
        mock_mysql.cluster_metadata_exists.return_value = True
        peers = MagicMock()
        peers.units = {MagicMock()}

        with (
            patch.object(
                MySQLOperatorCharm, "_mysql", new_callable=PropertyMock, return_value=mock_mysql
            ),
            patch.object(
                MySQLOperatorCharm, "peers", new_callable=PropertyMock, return_value=peers
            ),
            patch.object(self.charm.unit, "get_container", return_value=mock_container),
            patch("charm.MySQLOperatorCharm.wait_until_unit_address_is_local"),
            patch("charm.MySQLOperatorCharm.recover_unit_after_restart"),
            patch("charm.sleep"),
        ):
            result = self.charm._restart()

        self.assertEqual(result, OperationResult.RELEASE)
        # no preemptive primary switchover
        mock_mysql.set_cluster_primary.assert_not_called()
        # but mysqld itself is still restarted
        mock_container.pebble.restart_services.assert_called_once_with(
            [MYSQLD_SERVICE], timeout=3600
        )

    def _start_mysqld_with_env(self, environment: dict) -> None:
        """Run the charm layer in the testing pebble, with a different mysqld env."""
        self.harness.set_can_connect("mysql", True)
        container = self.charm.unit.get_container("mysql")
        layer = self.charm._pebble_layer.to_dict()
        layer["services"][MYSQLD_SERVICE]["environment"] = environment
        container.add_layer(MYSQLD_SERVICE, Layer(layer), combine=True)  # pyright: ignore[reportArgumentType]
        container.replan()

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("charm.MySQLOperatorCharm.wait_until_unit_address_is_local")
    @patch("mysql_k8s_helpers.MySQL.wait_until_mysql_connection")
    def test_reconcile_pebble_layer_holds_running_mysqld_change(self, _, __, ___):
        stale_env = {"MYSQLD_PARENT_PID": "1", "NO_PROXY": "stale"}
        self._start_mysqld_with_env(stale_env)

        with patch.object(self.charm.restart, "request_async_lock") as request_lock:
            self.charm._reconcile_pebble_layer(self.charm.unit.get_container("mysql"))

        request_lock.assert_called_once_with(callback_id="restart")
        plan = self.harness.get_container_pebble_plan("mysql")
        self.assertEqual(plan.services[MYSQLD_SERVICE].environment, stale_env)

    @patch("charm.MySQLOperatorCharm.get_unit_address", return_value="mysql-k8s.somedomain")
    @patch("charm.MySQLOperatorCharm.wait_until_unit_address_is_local")
    @patch("mysql_k8s_helpers.MySQL.wait_until_mysql_connection")
    def test_reconcile_pebble_layer_applies_mysqld_change_when_stopped(self, _, __, ___):
        self._start_mysqld_with_env({"MYSQLD_PARENT_PID": "1", "NO_PROXY": "stale"})
        container = self.charm.unit.get_container("mysql")
        container.stop(MYSQLD_SERVICE)

        with patch.object(self.charm.restart, "request_async_lock") as request_lock:
            self.charm._reconcile_pebble_layer(container)

        request_lock.assert_not_called()
        plan = self.harness.get_container_pebble_plan("mysql")
        self.assertEqual(
            plan.services[MYSQLD_SERVICE].environment,
            self.charm._pebble_layer.services[MYSQLD_SERVICE].environment,
        )

    @patch("charm.MySQLOperatorCharm.unit_initialized", return_value=False)
    def test_restart_applies_held_mysqld_change(self, _):
        self._start_mysqld_with_env({"MYSQLD_PARENT_PID": "1", "NO_PROXY": "stale"})
        container = self.charm.unit.get_container("mysql")
        stale_user = "stale"
        layer = {
            "services": {
                MYSQLD_EXPORTER_SERVICE: {
                    "override": "merge",
                    "environment": {"EXPORTER_USER": stale_user},
                }
            }
        }
        container.add_layer("exporter", Layer(layer), combine=True)  # pyright: ignore[reportArgumentType]

        self.charm._restart()

        plan = self.harness.get_container_pebble_plan("mysql")
        # only mysqld is applied, other services are left to a replan
        self.assertEqual(
            plan.services[MYSQLD_EXPORTER_SERVICE].environment["EXPORTER_USER"], stale_user
        )
        self.assertEqual(
            plan.services[MYSQLD_SERVICE].environment,
            self.charm._pebble_layer.services[MYSQLD_SERVICE].environment,
        )
