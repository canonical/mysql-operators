#!/usr/bin/env python3
# Copyright 2021 Canonical Ltd.
# See LICENSE file for licensing details.

"""Charm for MySQL."""

from charms.mysql.v0.architecture import WrongArchitectureWarningCharm, is_wrong_architecture
from ops.main import main
from tenacity import wait_fixed

from log_rotation_setup import LogRotationSetup

if is_wrong_architecture() and __name__ == "__main__":
    main(WrongArchitectureWarningCharm)

import logging
import random
import socket
from time import sleep

import ops
from charmlibs.pathops import LocalPath
from charmlibs.rollingops import OperationResult, RollingOpsManager
from charms.data_platform_libs.v0.s3 import S3Requirer
from charms.data_platform_libs.v1.data_models import TypedCharmBase
from charms.grafana_k8s.v0.grafana_dashboard import GrafanaDashboardProvider
from charms.loki_k8s.v0.loki_push_api import LogProxyConsumer
from charms.mysql.v0.async_replication import (
    MySQLAsyncReplicationConsumer,
    MySQLAsyncReplicationOffer,
)
from charms.mysql.v0.backups import S3_INTEGRATOR_RELATION_NAME, MySQLBackups
from charms.mysql.v0.mysql import (
    BYTES_1MB,
    UNIT_ADD_LOCKNAME,
    InstanceState,
    MySQLAddInstanceToClusterError,
    MySQLCharmBase,
    MySQLConfigureInstanceError,
    MySQLConfigureMySQLRolesError,
    MySQLConfigureMySQLUsersError,
    MySQLCreateClusterError,
    MySQLCreateClusterSetError,
    MySQLFetchLockError,
    MySQLGetClusterPrimaryAddressError,
    MySQLInitializeJujuOperationsTableError,
    MySQLLockAcquisitionError,
    MySQLRebootFromCompleteOutageError,
    MySQLRejoinInstanceToClusterError,
    MySQLResetApplierRelayLogError,
    MySQLServiceNotRunningError,
    MySQLSetClusterPrimaryError,
    MySQLUnableToGetMemberStateError,
)
from charms.mysql.v0.tls import MySQLTLS
from charms.prometheus_k8s.v0.prometheus_scrape import MetricsEndpointProvider
from ops import EventBase, ModelError
from ops.charm import RelationChangedEvent, RelationDepartedEvent, UpdateStatusEvent
from ops.model import (
    ActiveStatus,
    BlockedStatus,
    Container,
    MaintenanceStatus,
    Unit,
    WaitingStatus,
)
from ops.pebble import ChangeError, Layer
from ops_tracing import Tracing
from tenacity import RetryError, Retrying, stop_after_attempt, stop_after_delay

from config import CharmConfig, MySQLConfig
from constants import (
    BACKUPS_PASSWORD_KEY,
    BACKUPS_USERNAME,
    CLUSTER_ADMIN_PASSWORD_KEY,
    CLUSTER_ADMIN_USERNAME,
    CONTAINER_NAME,
    GR_MAX_MEMBERS,
    GROUP_REPLICATION_RESTART_AFTER_ATTEMPTS,
    LOCAL_ADDRESS_RESOLUTION_CONFIRMATIONS,
    LOCAL_ADDRESS_RESOLUTION_TIMEOUT,
    MONITORING_PASSWORD_KEY,
    MONITORING_USERNAME,
    MYSQL_BINLOGS_COLLECTOR_SERVICE,
    MYSQL_LOG_ERROR,
    MYSQL_LOG_FILES,
    MYSQL_LOG_SERVICE,
    MYSQL_SYSTEM_GROUP,
    MYSQL_SYSTEM_USER,
    MYSQLD_CONFIG_FILE,
    MYSQLD_EXPORTER_PORT,
    MYSQLD_EXPORTER_SERVICE,
    MYSQLD_LOCATION,
    MYSQLD_SERVICE,
    PASSWORD_LENGTH,
    PEER,
    ROOT_PASSWORD_KEY,
    SERVER_CONFIG_PASSWORD_KEY,
    SERVER_CONFIG_USERNAME,
)
from k8s_helpers import KubernetesClientError, KubernetesHelpers
from mysql_k8s_helpers import MySQL, MySQLInitialiseMySQLDError
from relations.mysql import MySQLRelation
from relations.mysql_provider import MySQLProvider
from relations.mysql_root import MySQLRootRelation
from services.events import CharmServicesEvents
from services.managers import LogRotateManager, SelfHealingManager
from services.observers import RotateMySQLLogsObserver, SelfHealingMySQLObserver
from upgrade import MySQLK8sUpgrade, get_mysql_k8s_dependencies_model
from utils import (
    compare_dictionaries,
    generate_pebble_layer_env,
    generate_random_password,
    get_k8s_fqdn,
    resolve_addresses,
)

logger = logging.getLogger(__name__)


class DNSAddressMismatchError(Exception):
    """Raised to retry while the unit FQDN does not resolve to this pod's address."""


class MySQLOperatorCharm(MySQLCharmBase, TypedCharmBase[CharmConfig]):
    """Operator framework charm for MySQL."""

    config_type = CharmConfig
    on = CharmServicesEvents()

    def __init__(self, *args):
        super().__init__(*args)

        # Lifecycle events
        self.framework.observe(self.on.mysql_pebble_ready, self._on_mysql_pebble_ready)
        self.framework.observe(self.on.leader_elected, self._on_leader_elected)
        self.framework.observe(self.on.start, self._on_start)
        self.framework.observe(self.on.config_changed, self._on_config_changed)
        self.framework.observe(self.on.update_status, self._on_update_status)
        self.framework.observe(
            self.on.database_storage_detaching, self._on_database_storage_detaching
        )

        self.framework.observe(self.on[PEER].relation_joined, self._on_peer_relation_joined)
        self.framework.observe(self.on[PEER].relation_changed, self._on_peer_relation_changed)
        self.framework.observe(self.on[PEER].relation_departed, self._on_peer_relation_departed)

        self.mysql_config = MySQLConfig()
        self.k8s_helpers = KubernetesHelpers(self)
        self.mysql_relation = MySQLRelation(self)
        self.database_relation = MySQLProvider(self)
        self.mysql_root_relation = MySQLRootRelation(self)
        self.tls = MySQLTLS(self)
        self.s3_integrator = S3Requirer(self, S3_INTEGRATOR_RELATION_NAME)
        self.backups = MySQLBackups(self, self.s3_integrator)
        self.upgrade = MySQLK8sUpgrade(
            self,
            dependency_model=get_mysql_k8s_dependencies_model(),
            relation_name="upgrade",
            substrate="k8s",
        )
        self.grafana_dashboards = GrafanaDashboardProvider(self)
        self.metrics_endpoint = MetricsEndpointProvider(
            self,
            jobs=[{"static_configs": [{"targets": [f"*:{MYSQLD_EXPORTER_PORT}"]}]}],
            alert_rules_path="./src/alert_rules/prometheus",
            refresh_event=self.on.start,
        )
        self.loki_push = LogProxyConsumer(
            self,
            log_files=MYSQL_LOG_FILES,
            relation_name="logging",
            container_name="mysql",
        )

        self.restart = RollingOpsManager(
            charm=self,
            base_dir=LocalPath("/var/lib/juju/rollingops"),
            peer_relation_name="restart",
            callback_targets={"restart": self._restart},
        )

        self.log_rotate_manager = LogRotateManager(self)
        self.log_rotate_manager.start_log_rotate_manager()
        self.self_healing_manager = SelfHealingManager(self)
        self.self_healing_manager.start_self_healing_manager()

        self.log_rotate_setup = LogRotationSetup(self)
        self.log_rotate_observer = RotateMySQLLogsObserver(self)
        self.self_healing_observer = SelfHealingMySQLObserver(self)

        self.replication_offer = MySQLAsyncReplicationOffer(self)
        self.replication_consumer = MySQLAsyncReplicationConsumer(self)

        self.tracing = Tracing(self, tracing_relation_name="tracing")

    @property
    def _mysql(self) -> MySQL:
        """Returns an instance of the MySQL object from mysql_k8s_helpers."""
        return MySQL(
            self.unit_address,
            self.app_peer_data["cluster-name"],
            self.app_peer_data["cluster-set-domain-name"],
            self.get_secret("app", ROOT_PASSWORD_KEY),  # pyright: ignore [reportArgumentType]
            SERVER_CONFIG_USERNAME,
            self.get_secret("app", SERVER_CONFIG_PASSWORD_KEY),  # pyright: ignore [reportArgumentType]
            CLUSTER_ADMIN_USERNAME,
            self.get_secret("app", CLUSTER_ADMIN_PASSWORD_KEY),  # pyright: ignore [reportArgumentType]
            MONITORING_USERNAME,
            self.get_secret("app", MONITORING_PASSWORD_KEY),  # pyright: ignore [reportArgumentType]
            BACKUPS_USERNAME,
            self.get_secret("app", BACKUPS_PASSWORD_KEY),  # pyright: ignore [reportArgumentType]
            self.unit.get_container(CONTAINER_NAME),
            self.k8s_helpers,
            self,
        )

    @property
    def _pebble_layer(self) -> Layer:
        """Return a layer for the mysqld pebble service."""
        mysqld_cmd = [
            MYSQLD_LOCATION,
            "--basedir=/usr",
            "--datadir=/var/lib/mysql",
            "--plugin-dir=/usr/lib/mysql/plugin",
            f"--log-error={MYSQL_LOG_ERROR}",
            f"--pid-file={self.unit_label}.pid",
        ]

        layer = {
            "summary": "mysqld services layer",
            "description": "pebble config layer for mysqld safe and exporter",
            "services": {
                MYSQLD_SERVICE: {
                    "override": "replace",
                    "summary": "mysql daemon",
                    "command": " ".join(mysqld_cmd),
                    "startup": "enabled",
                    "user": MYSQL_SYSTEM_USER,
                    "group": MYSQL_SYSTEM_GROUP,
                    "kill-delay": "24h",
                    "environment": {
                        "MYSQLD_PARENT_PID": "1",
                        **generate_pebble_layer_env(),
                    },
                    "requires": [MYSQL_LOG_SERVICE],
                    "after": [MYSQL_LOG_SERVICE],
                },
                MYSQL_LOG_SERVICE: {
                    "override": "replace",
                    "summary": "tail log",
                    "command": f"tail -F {MYSQL_LOG_ERROR}",
                    "startup": "enabled",
                },
                MYSQLD_EXPORTER_SERVICE: {
                    "override": "replace",
                    "summary": "mysqld exporter",
                    "command": "/start-mysqld-exporter.sh",
                    "startup": "enabled",
                    "user": MYSQL_SYSTEM_USER,
                    "group": MYSQL_SYSTEM_GROUP,
                    "environment": {
                        "EXPORTER_USER": MONITORING_USERNAME,
                        "EXPORTER_PASS": self.get_secret("app", MONITORING_PASSWORD_KEY),
                    },
                },
                MYSQL_BINLOGS_COLLECTOR_SERVICE: {
                    "override": "replace",
                    "summary": "mysql-pitr-helper binlogs collector",
                    "command": "/start-mysql-pitr-helper-collector.sh",
                    "startup": "enabled"
                    if ("binlogs-collecting" in self.app_peer_data and self.unit.is_leader())
                    else "disabled",
                    "user": MYSQL_SYSTEM_USER,
                    "group": MYSQL_SYSTEM_GROUP,
                    "environment": self.backups.get_binlogs_collector_config()
                    if ("binlogs-collecting" in self.app_peer_data and self.unit.is_leader())
                    else {},
                },
            },
        }
        return Layer(layer)  # pyright: ignore [reportArgumentType]

    @property
    def unit_address(self) -> str:
        """Return the address of this unit."""
        return self.get_unit_address(self.unit)

    @property
    def _pod_address(self) -> str | None:
        """Return this pod's own IP address, None when Juju does not report one."""
        try:
            binding = self.model.get_binding(PEER)
        except ModelError:
            return None

        if not binding or not binding.network.bind_address:
            return None

        return str(binding.network.bind_address)

    @property
    def is_unit_primary(self) -> bool:
        """Return True if this unit is a primary unit."""
        return self._mysql.get_primary_label() == self.unit_label

    @property
    def is_new_unit(self) -> bool:
        """Return whether the unit is a clean state.

        e.g. scaling from zero units
        """
        _default_unit_data_keys = {
            "egress-subnets",
            "ingress-address",
            "private-address",
        }
        return self.unit_peer_data.keys() == _default_unit_data_keys

    @property
    def text_logs(self) -> list:
        """Enabled text logs."""
        # slow logs isn't enabled by default
        text_logs = ["error"]

        if self.config.plugin_audit_enabled:
            text_logs.append("audit")

        return text_logs

    def unit_initialized(self, raise_exceptions: bool = False) -> bool:
        """Return whether a unit is started.

        Override parent class method to include container accessibility check.
        """
        container = self.unit.get_container(CONTAINER_NAME)
        if container.can_connect():
            return super().unit_initialized(raise_exceptions)
        else:
            return False

    def get_unit_hostname(self, unit_name: str | None = None) -> str:
        """Get the hostname.localdomain for a unit.

        Translate juju unit name to hostname.localdomain, necessary
        for correct name resolution under k8s.

        Args:
            unit_name: unit name
        Returns:
            A string representing the hostname.localdomain of the unit.
        """
        unit_name = unit_name or self.unit.name
        return f"{unit_name.replace('/', '-')}.{self.app.name}-endpoints"

    def get_unit_address(self, unit: Unit, relation_name: str = PEER) -> str:
        """Get fqdn/address for a unit.

        Translate juju unit name to resolvable hostname.
        """
        return get_k8s_fqdn(self.get_unit_hostname(unit.name), self.unit_label)

    def _all_peers_reachable(self) -> bool:
        """Return True if all peer units respond on MySQL port 3306.

        Quorum recovery must not run when peers are unreachable — that scenario
        indicates a network partition where the remote side may still be healthy.
        """
        for unit in self.peers.units:
            address = self.get_unit_address(unit)
            try:
                with socket.create_connection((address, 3306), timeout=2):
                    pass
            except OSError:
                return False
        return True

    def is_unit_busy(self) -> bool:
        """Returns whether the unit is busy."""
        return self._is_cluster_blocked()

    def _create_cluster(self) -> None:
        juju_version = ops.JujuVersion.from_environ()

        try:
            # Create the cluster when is the leader unit
            logger.info(f"Creating cluster {self.app_peer_data['cluster-name']}")
            self.create_cluster()
            self.unit.set_ports(3306, 33060) if juju_version.supports_open_port_on_k8s else None
            self.unit.status = ops.ActiveStatus(self.active_status_message)
        except (
            MySQLCreateClusterError,
            MySQLCreateClusterSetError,
            MySQLInitializeJujuOperationsTableError,
            MySQLUnableToGetMemberStateError,
        ):
            logger.exception("Failed to initialize primary")
            raise

    def _on_start(self, event: EventBase) -> None:
        """Handle the start event.

        Create the k8s endpoint services as early as possible in the charm lifecycle
        so that k8s API issues (e.g. a missing `juju trust`) surface before the
        workload is initialized.

        If the app is not trusted, it enters blocked state with appropriate message
        and the event is deferred so that Juju retries the event later
        """
        if not self.unit.is_leader():
            return
        if not self._create_endpoint_services():
            event.defer()

    def _create_endpoint_services(self) -> bool:
        """Create the k8s endpoint services (primary & replicas) for the application.

        Only the k8s `create` call is performed here; pod labeling and readiness
        checks live in the database-requested relation handler.

        Returns:
            True if the services were created (or already exist), False if k8s API
            access was denied (e.g. missing `juju trust`).
        """
        try:
            self.k8s_helpers.create_endpoint_services(["primary", "replicas"])
            return True
        except KubernetesClientError:
            logger.exception("Failed to create k8s services for endpoints")
            self.unit.status = BlockedStatus(
                "Permission to create k8s services denied. Run `juju trust mysql-k8s --scope=cluster`"
            )
            return False

    def _get_primary_from_online_peer(self) -> str | None:
        """Get the primary address from an online peer."""
        for unit in self.peers.units:
            if self.peers.data[unit].get("member-state") == InstanceState.ONLINE.lower():
                try:
                    return self._mysql.get_cluster_primary_address(
                        from_instance=self.get_unit_address(unit),
                    )
                except MySQLGetClusterPrimaryAddressError:
                    # try next unit
                    continue

    def _is_unit_waiting_to_join_cluster(self) -> bool:
        """Return if the unit is waiting to join the cluster."""
        # check base conditions for join a unit to the cluster
        # - workload accessible
        # - unit waiting flag set
        # - unit configured (users created/unit set to be a cluster node)
        # - unit not node of this cluster or cluster does not report this unit as member
        # - cluster is initialized on any unit
        return (
            self.unit.get_container(CONTAINER_NAME).can_connect()
            and self.unit_peer_data.get("member-state") == "waiting"
            and self.unit_configured
            and (
                not self.unit_initialized()
                or not self._mysql.is_instance_in_cluster(self.unit_label)
            )
            and self.cluster_initialized
        )

    def join_unit_to_cluster(self) -> None:
        """Join the unit to the cluster.

        Try to join the unit from the primary unit.
        """
        instance_label = self.get_unit_label(self.unit)
        instance_address = self.get_unit_address(self.unit)

        if not self._mysql.is_instance_in_cluster(instance_label):
            # Add new instance to the cluster
            try:
                cluster_primary = self._get_primary_from_online_peer()
                if not cluster_primary:
                    self.unit.status = WaitingStatus("waiting to get cluster primary from peers")
                    logger.info("waiting: unable to retrieve the cluster primary from peers")
                    return

                from_instance = cluster_primary
                lock_instance = cluster_primary

                if self._mysql.get_cluster_node_count(from_instance) == GR_MAX_MEMBERS:
                    self.unit.status = WaitingStatus(
                        f"Cluster reached max size of {GR_MAX_MEMBERS} units. Standby."
                    )
                    logger.warning(
                        f"Cluster reached max size of {GR_MAX_MEMBERS} units. This unit will stay as standby."
                    )
                    return

                # If instance is part of a replica cluster, locks are managed by
                # the primary cluster primary (i.e. cluster set global primary)
                if self._mysql.is_cluster_replica(from_instance):
                    lock_instance = self._mysql.get_cluster_global_primary_address(from_instance)

                # add random delay to mitigate collisions when multiple units are joining
                # due the difference between the time we test for locks and acquire them
                # Not used for cryptographic purpose
                sleep(random.uniform(0, 1.5))  # noqa: S311

                try:
                    lock_owner = self.get_blocking_lock_owner(lock_instance, UNIT_ADD_LOCKNAME)
                except MySQLFetchLockError:
                    self.unit.status = WaitingStatus("waiting to join the cluster")
                    logger.info("waiting: unable to read the cluster lock state")
                    return

                if lock_owner:
                    self.unit.status = WaitingStatus("waiting to join the cluster")
                    logger.info(f"waiting: cluster lock is held by {lock_owner}")
                    return

                self.unit.status = MaintenanceStatus("joining the cluster")

                # Stop GR for cases where the instance was previously part of the cluster
                # harmless otherwise
                self._mysql.stop_group_replication()

                # If instance already in cluster, before adding instance to cluster,
                # remove the instance from the cluster and call rescan_cluster()
                # without adding/removing instances to clean up stale users
                cluster_status = self._mysql.get_cluster_status(from_instance)
                if instance_label in cluster_status["defaultReplicaSet"]["topology"]:
                    self._mysql.remove_instance(
                        unit_label=instance_label,
                        from_instance=from_instance,
                        auto_dissolve=False,
                    )
                    self._mysql.rescan_cluster(
                        from_instance=from_instance,
                    )

                self._mysql.add_instance_to_cluster(
                    instance_address=instance_address,
                    instance_unit_label=instance_label,
                    from_instance=from_instance,
                    lock_instance=lock_instance,
                )
            except MySQLAddInstanceToClusterError:
                logger.info(f"Unable to add instance {instance_address} to cluster.")
                return
            except MySQLLockAcquisitionError:
                self.unit.status = WaitingStatus("waiting to join the cluster")
                logger.info("waiting: failed to acquire lock when adding instance to cluster")
                return

        self.unit_peer_data["member-state"] = InstanceState.ONLINE.lower()
        self.unit.status = ActiveStatus(self.active_status_message)
        logger.info(f"Instance {instance_label} added to cluster")

    def _reconcile_pebble_layer(self, container: Container) -> None:
        """Reconcile pebble layer."""
        current_services = container.get_plan().services
        new_layer = self._pebble_layer

        if new_layer.services != current_services:
            logger.info("Reconciling the pebble layer")

            if self._is_mysqld_restart_required(container, new_layer, current_services):
                # A replan would restart mysqld in place on every unit handling the
                # same event at once, risking quorum loss. Keep the running mysqld
                # definition and let the rolling restart apply the new one.
                logger.info("mysqld service definition changed, requesting rolling restart")
                new_layer = self._layer_with_current_mysqld(new_layer, current_services)
                self.restart.request_async_lock(callback_id="restart")

            # mysqld is started by the replan below, and Group Replication only
            # resolves its local address once, when it initialises
            self.wait_until_unit_address_is_local()
            container.add_layer(MYSQLD_SERVICE, new_layer, combine=True)
            # Do not wait for all services to successfully start as binlogs collector may restart several times
            # (pebble failure restart) until MySQL is ready
            container._pebble.replan_services(timeout=0)
            self._mysql.wait_until_mysql_connection()

    @staticmethod
    def _is_mysqld_restart_required(
        container: Container, new_layer: Layer, current_services: dict
    ) -> bool:
        """Whether applying the layer would restart an already running mysqld."""
        current = current_services.get(MYSQLD_SERVICE)
        if current is None or new_layer.services.get(MYSQLD_SERVICE) == current:
            return False

        service = container.get_services(MYSQLD_SERVICE).get(MYSQLD_SERVICE)
        return service is not None and service.is_running()

    @staticmethod
    def _layer_with_current_mysqld(new_layer: Layer, current_services: dict) -> Layer:
        """Return the layer with the mysqld service replaced by its current definition."""
        layer = new_layer.to_dict()
        layer["services"][MYSQLD_SERVICE] = {
            **current_services[MYSQLD_SERVICE].to_dict(),
            "override": "replace",
        }
        return Layer(layer)  # pyright: ignore [reportArgumentType]

    def wait_until_unit_address_is_local(
        self,
        timeout: int = LOCAL_ADDRESS_RESOLUTION_TIMEOUT,
        confirmations: int = LOCAL_ADDRESS_RESOLUTION_CONFIRMATIONS,
    ) -> bool:
        """Wait until this unit's FQDN resolves to this pod's own address.

        A rolled pod gets a new IP while DNS may still serve the previous one
        from cache, and mysqld resolves its own FQDN twice at startup, for
        `admin_address` and for `group_replication_local_address`. A stale
        answer breaks both:

        - the `admin_address` bind fails ("Cannot assign requested address",
          MY-010262) and mysqld aborts, leaving pebble to restart it until the
          cache expires
        - Group Replication refuses to initialise when the address does not
          match a local interface (MY-011735) and never retries, so mysqld
          keeps running with the member permanently outside the group

        Block until the record caught up, so mysqld starts only once its own
        name resolves to this pod.

        Returns:
            True when the FQDN resolves locally, False when it timed out.
        """
        pod_address = self._pod_address
        if not pod_address:
            logger.warning("Pod address unknown. Skipping local address resolution check")
            return True

        fqdn = self.unit_address
        confirmed = 0
        try:
            for attempt in Retrying(stop=stop_after_delay(timeout), wait=wait_fixed(1)):
                with attempt:
                    resolved = resolve_addresses(fqdn)
                    if pod_address not in resolved:
                        confirmed = 0
                        logger.debug(
                            f"{fqdn} resolves to {resolved or 'nothing'}, not {pod_address}"
                        )
                        raise DNSAddressMismatchError

                    confirmed += 1
                    if confirmed < confirmations:
                        logger.debug(
                            f"{fqdn} resolved to {pod_address} {confirmed}/{confirmations} times"
                        )
                        raise DNSAddressMismatchError
        except RetryError:
            # Not fatal on its own: mysqld still starts, and the Group
            # Replication restart in recover_unit_after_restart repairs the
            # unit once DNS catches up.
            logger.warning(f"{fqdn} did not resolve to {pod_address} within {timeout}s")
            return False

        return True

    def recover_unit_after_restart(self) -> None:
        """Wait for unit recovery/rejoin after restart."""
        recovery_attempts = 30
        logger.info("Recovering unit")
        if self._mysql.get_cluster_instance_count() == 1:
            self._mysql.reboot_from_complete_outage()
        else:
            try:
                for attempt in Retrying(
                    stop=stop_after_attempt(recovery_attempts), wait=wait_fixed(15)
                ):
                    with attempt:
                        self._mysql.hold_if_recovering()
                        if not self._mysql.is_instance_in_cluster(self.unit_label):
                            logger.debug(
                                "Instance not yet back in the cluster."
                                f" Retry {attempt.retry_state.attempt_number}/{recovery_attempts}"
                            )
                            if (
                                attempt.retry_state.attempt_number
                                >= GROUP_REPLICATION_RESTART_AFTER_ATTEMPTS
                            ):
                                self._restart_group_replication_if_stopped()
                            raise Exception
            except RetryError:
                raise

    def _restart_group_replication_if_stopped(self) -> None:
        """Restart Group Replication when it is not running on the instance.

        Group Replication never retries a failed initialisation, so an instance
        whose plugin gave up at boot can not rejoin on its own and polling for it
        can only ever time out. Issue START GROUP_REPLICATION so the local
        address is resolved again and the member rejoins the group.
        """
        try:
            state = self._mysql.get_member_state()
        except MySQLUnableToGetMemberStateError:
            state = "UNKNOWN"

        if state in (InstanceState.ONLINE, InstanceState.RECOVERING):
            return

        logger.warning(f"Group Replication not running ({state=}). Restarting it")
        # a member in ERROR state refuses to start before it is stopped
        self._mysql.stop_group_replication()
        self._mysql.start_group_replication()

    def _restart(self) -> OperationResult:
        """Restart the service."""
        container = self.unit.get_container(CONTAINER_NAME)
        if not container.can_connect():
            return OperationResult.RETRY_HOLD

        # Apply the mysqld definition change held back by _reconcile_pebble_layer.
        # Only mysqld is added, the other services are applied by a replan, and
        # adding a layer does not restart services by itself
        mysqld_layer = Layer({
            "services": {
                MYSQLD_SERVICE: self._pebble_layer.services[MYSQLD_SERVICE].to_dict(),
            }
        })
        container.add_layer(MYSQLD_SERVICE, mysqld_layer, combine=True)

        if not self.unit_initialized():
            logger.debug("Restarting standalone mysqld")
            container.restart(MYSQLD_SERVICE)
            return OperationResult.RETRY_HOLD

        logger.debug("Restarting mysqld")
        self.unit.status = MaintenanceStatus("restarting MySQL")
        # Group Replication only resolves its local address when it initialises
        self.wait_until_unit_address_is_local()
        container.pebble.restart_services([MYSQLD_SERVICE], timeout=3600)
        self.unit.status = MaintenanceStatus("recovering unit after restart")
        sleep(10)
        self.recover_unit_after_restart()

        self._on_update_status(None)
        return OperationResult.RELEASE

    # =========================================================================
    # Charm event handlers
    # =========================================================================

    def _on_peer_relation_joined(self, _) -> None:
        """Handle the peer relation joined event."""
        # set some initial unit data
        self.unit_peer_data.setdefault("member-role", "unknown")
        self.unit_peer_data.setdefault("member-state", "waiting")

    def _on_config_changed(self, _: EventBase) -> None:
        """Handle the config changed event."""
        container = self.unit.get_container(CONTAINER_NAME)
        if not container.can_connect():
            # configuration also take places on pebble ready handler
            return

        if not self._is_peer_data_set:
            # skip when not initialized
            return

        if not self.upgrade.idle:
            # skip when upgrade is in progress
            # the upgrade already restart the daemon
            return

        config_content = self._mysql.read_file_content(MYSQLD_CONFIG_FILE)
        if not config_content:
            # empty config means not initialized, skipping
            return

        previous_config_dict = self.mysql_config.custom_config(config_content)

        # always setup log rotation
        self.log_rotate_setup.setup()

        logger.info("Persisting configuration changes to file")
        new_config_dict = self._write_mysqld_configuration()
        # flatten new_config_dict to match previous_config_dict format (all values as strings)
        new_config_dict_flat = {k: str(v) for k, v in new_config_dict.items()}
        changed_config = compare_dictionaries(previous_config_dict, new_config_dict_flat)

        if (
            self.mysql_config.keys_requires_restart(changed_config)
            and self._mysql.is_mysqld_running()
        ):
            logger.info("Configuration change requires restart")
            if "loose-audit_log_format" in changed_config:
                # plugins are manipulated running daemon
                if self.config.plugin_audit_enabled:
                    self._mysql.install_plugins(["audit_log"])
                else:
                    self._mysql.uninstall_plugins(["audit_log"])

            # restart the service
            self.restart.request_async_lock(callback_id="restart")
            return

        if dynamic_config := self.mysql_config.filter_static_keys(changed_config):
            # if only dynamic config changed, apply it
            logger.info("Configuration does not requires restart")
            for config in dynamic_config:
                self._mysql.set_dynamic_variable(
                    config.removeprefix("loose-"), new_config_dict[config]
                )

    def _on_leader_elected(self, _) -> None:
        """Handle the leader elected event.

        Set config values in the peer relation databag if not already set.
        """
        # Set required passwords if not already set
        required_passwords = [
            ROOT_PASSWORD_KEY,
            SERVER_CONFIG_PASSWORD_KEY,
            CLUSTER_ADMIN_PASSWORD_KEY,
            MONITORING_PASSWORD_KEY,
            BACKUPS_PASSWORD_KEY,
        ]

        logger.info("Generating internal user credentials")
        for required_password in required_passwords:
            if not self.get_secret("app", required_password):
                self.set_secret(
                    "app", required_password, generate_random_password(PASSWORD_LENGTH)
                )

        # Create and set cluster and cluster-set names in the peer relation databag
        common_hash = self.generate_random_hash()
        self.app_peer_data.setdefault(
            "cluster-name", self.config.cluster_name or f"cluster-{common_hash}"
        )
        self.app_peer_data.setdefault(
            "cluster-set-domain-name", self.config.cluster_set_name or f"cluster-set-{common_hash}"
        )

    def _write_mysqld_configuration(self) -> dict:
        """Write the mysqld configuration to the file."""
        memory_limit_bytes = (self.config.profile_limit_memory or 0) * BYTES_1MB
        new_config_content, new_config_dict = self._mysql.render_mysqld_configuration(
            profile=self.config.profile,
            audit_log_enabled=self.config.plugin_audit_enabled,
            audit_log_strategy=self.config.plugin_audit_strategy,
            audit_log_policy=self.config.logs_audit_policy,
            memory_limit=memory_limit_bytes,
            experimental_max_connections=self.config.experimental_max_connections,
            binlog_retention_days=self.config.binlog_retention_days,
        )
        self._mysql.write_content_to_file(path=MYSQLD_CONFIG_FILE, content=new_config_content)
        return new_config_dict

    def _configure_instance(self, container) -> None:
        """Configure the instance for use in Group Replication."""
        # Run mysqld for the first time to
        # bootstrap the data directory and users
        logger.info("Initializing mysqld")
        try:
            self._mysql.fix_data_dir(container)
            self._mysql.initialise_mysqld()

            # Add the pebble layer
            logger.info("Adding pebble layer")
            container.add_layer(MYSQLD_SERVICE, self._pebble_layer, combine=True)
            container.restart(MYSQLD_SERVICE)

            logger.info("Waiting for instance to be ready")
            self._mysql.wait_until_mysql_connection(check_port=False)

            logger.info("Set operator user and restart mysqld")
            self._mysql.set_operator_user_and_start_mysqld()

            logger.info("Configuring initialized mysqld")
            # Configure all base users and revoke privileges from the root users
            self._mysql.configure_mysql_router_roles()
            self._mysql.configure_mysql_system_roles()
            self._mysql.configure_mysql_system_users()

            if self.config.plugin_audit_enabled:
                # Enable the audit plugin
                self._mysql.install_plugins(["audit_log"])
            self._mysql.install_plugins(["binlog_utils_udf"])

            # Configure instance as a cluster node
            self._mysql.configure_instance()
            self._mysql.wait_until_mysql_connection()
        except (
            MySQLInitialiseMySQLDError,
            MySQLServiceNotRunningError,
            MySQLConfigureMySQLRolesError,
            MySQLConfigureMySQLUsersError,
            MySQLConfigureInstanceError,
            ChangeError,
            TimeoutError,
            ModelError,
        ):
            # On any error, reset the data directory so hook is retried
            # on empty data directory
            # https://github.com/canonical/mysql-k8s-operator/issues/447
            self._mysql.reset_data_dir()
            raise

        if container.get_services(MYSQLD_EXPORTER_SERVICE)[MYSQLD_EXPORTER_SERVICE].is_running():
            # Restart exporter service after configuration
            container.restart(MYSQLD_EXPORTER_SERVICE)
        else:
            container.start(MYSQLD_EXPORTER_SERVICE)

        # Set workload version
        if workload_version := self._mysql.get_mysql_version():
            self.unit.set_workload_version(workload_version)

    def _mysql_pebble_ready_checks(self, event) -> bool:
        """Executes some checks to see if it is safe to execute the pebble ready handler."""
        if not self._is_peer_data_set:
            self.unit.status = WaitingStatus("Waiting for leader election.")
            logger.debug("Leader not ready yet, waiting...")
            return True

        container = event.workload
        if not container.can_connect():
            logger.debug("Pebble in container not ready, waiting...")
            return True

        return False

    def _on_mysql_pebble_ready(self, event) -> None:
        """Pebble ready handler.

        Define and start a pebble service and bootstrap instance.
        """
        if self._mysql_pebble_ready_checks(event):
            event.defer()
            return

        if not self.upgrade.idle:
            # when upgrading pebble ready is
            # task delegated to upgrade code
            return

        try:
            self._write_mysqld_configuration()
        except KubernetesClientError as e:
            # KubernetesClientError: without `juju trust` the k8s API denies reads
            # Catch + defer so Juju can re-emit them after `juju trust` is applied
            logger.exception("Failed to write mysqld configuration: %s", e)
            self.unit.status = BlockedStatus(
                "Permission to access k8s API denied. Run `juju trust mysql-k8s --scope=cluster`"
            )
            event.defer()
            return

        container = event.workload

        self.log_rotate_setup.setup()

        if self._mysql.is_data_dir_initialised():
            # Data directory is already initialised, skip configuration
            self.unit.status = MaintenanceStatus("Starting mysqld")
            logger.info("Data directory is already initialised, skipping configuration")
            self._reconcile_pebble_layer(container)
            if self.is_new_unit:
                # when unit is new and has data, it means the app is scaling out
                # from zero units
                logger.info("Scaling out from zero units")
                if self.unit.is_leader():
                    # create the cluster due it being dissolved on scale-down
                    self.create_cluster()
                    self._on_update_status(None)
                else:
                    # Non-leader units try to join cluster
                    self.unit.status = WaitingStatus("Waiting for instance to join the cluster")
                    self.unit_peer_data.update({
                        "member-role": "secondary",
                        "member-state": "waiting",
                    })
            return

        self.unit.status = MaintenanceStatus("Initialising mysqld")

        # First run setup
        self._configure_instance(container)

        # We consider cluster initialized only if a primary already exists
        # (as there can be metadata in the database but no primary if pod
        # crashes while cluster is being created)
        if not self.unit.is_leader() or (
            self.cluster_initialized and self._get_primary_from_online_peer()
        ):
            # Non-leader units try to join cluster
            self.unit.status = WaitingStatus("Waiting for instance to join the cluster")
            self.unit_peer_data.update({"member-role": "secondary", "member-state": "waiting"})
            self.join_unit_to_cluster()
            return

        self._create_cluster()
        self._mysql.reconcile_binlogs_collection(force_restart=True)

    def _handle_potential_cluster_crash_scenario(self) -> bool:  # noqa: C901
        """Handle potential full cluster crash scenarios.

        Returns:
            bool indicating whether the caller should return
        """
        if not self._mysql.is_mysqld_running():
            return True

        if (
            not self.cluster_initialized and not self.only_one_cluster_node_thats_uninitialized
        ) or not self.unit_peer_data.get("member-role"):
            return True

        # retrieve and persist state for every unit
        try:
            role = self._mysql.get_member_role()
            state = self._mysql.get_member_state()
        except MySQLUnableToGetMemberStateError:
            logger.error("Error getting member state. Avoiding potential cluster crash recovery")
            self.unit.status = MaintenanceStatus("Unable to get member state")
            return True

        # A torn relay log (e.g. after power loss) makes the applier abort on
        # every join attempt, so neither rejoin nor reboot can ever succeed.
        if (
            state in (InstanceState.OFFLINE, InstanceState.ERROR)
            and self._mysql.is_applier_relay_log_corrupted()
        ):
            logger.warning("Group replication applier relay log is corrupted. Resetting it")
            try:
                self._mysql.reset_applier_relay_log()
            except MySQLResetApplierRelayLogError:
                logger.error("Failed to reset the group replication applier relay log")
                return True
            state = InstanceState.OFFLINE.value

        logger.info(f"Unit workload member-state is {state} with member-role {role}")

        self.unit_peer_data["member-state"] = state.lower()
        self.unit_peer_data["member-role"] = role.lower()

        # A surviving member can stay ONLINE in its local view while the
        # cluster has lost quorum (majority UNREACHABLE). The reboot-from-
        # complete-outage path below only fires on state == OFFLINE, so
        # without this the leader stays stuck and the cluster never recovers.
        if state == InstanceState.ONLINE and self._mysql.is_cluster_in_no_quorum():
            logger.warning("Cluster has no quorum")
            if self.peers.units and not self._all_peers_reachable():
                logger.warning("Skipping quorum recovery: not all peers reachable")
                return True
            try:
                # reboot_cluster_from_complete_outage rejects an instance whose
                # GR is still running; drop it to OFFLINE first.
                self._mysql.stop_group_replication()
                if self.unit.is_leader():
                    # run on leader only for coordinate recovery
                    logger.warning("Attempting reboot from complete outage")
                    self._mysql.reboot_from_complete_outage()
                    return False
            except MySQLRebootFromCompleteOutageError:
                logger.error("Failed to reboot cluster from complete outage")
                self.unit.status = BlockedStatus("failed to recover cluster")
            return True

        # set unit status based on member-{state,role}
        self.unit.status = (
            ActiveStatus(self.active_status_message)
            if state == InstanceState.ONLINE
            else MaintenanceStatus(state)
        )

        if state == InstanceState.RECOVERING:
            return True

        if state == InstanceState.OFFLINE:
            # Group Replication is active but the member does not belong to any group
            all_states = {
                self.peers.data[unit].get("member-state", "unknown") for unit in self.peers.units
            }

            peers_waiting_offline = all_states <= {"waiting", "offline"}
            # Add state 'offline' for this unit (self.peers.unit does not include this unit)
            all_offline = all_states | {"offline"} == {"offline"}

            if (all_offline and self.unit.is_leader()) or peers_waiting_offline:
                # All instance are off or this instance if offline, and others waiting
                # reboot cluster from outage
                logger.info("Attempting reboot from complete outage.")
                try:
                    # Need condition to avoid rebooting on all units of application
                    if self.unit.is_leader() or peers_waiting_offline:
                        self._mysql.reboot_from_complete_outage()
                except MySQLRebootFromCompleteOutageError:
                    logger.error("Failed to reboot cluster from complete outage.")

                    if all_states == {"waiting"}:
                        logger.info(
                            "All units are in waiting state, likely due to crash during cluster creation. Recreating cluster."
                        )
                        self._mysql.drop_group_replication_metadata_schema()
                        self.create_cluster()
                        self.unit.status = ActiveStatus(self.active_status_message)
                    else:
                        self.unit.status = BlockedStatus("failed to recover cluster.")
                return True

            if self._mysql.is_cluster_auto_rejoin_ongoing():
                logger.info("Cluster auto-rejoin attempts are still ongoing.")
            else:
                logger.info("Cluster auto-rejoin attempts are exhausted. Attempting manual rejoin")
                self._execute_manual_rejoin()

            return True

        if state in ("UNKNOWN", InstanceState.ERROR):
            # instance in unknown/error state that has cluster metadata
            # got expelled from the group (e.g. when being unreachable for too long)
            # try manual rejoin
            logger.info("Unit is expelled from the group. Attempting manual rejoin")
            self._execute_manual_rejoin()
            return True

        return False

    def _execute_manual_rejoin(self) -> None:
        """Executes an instance manual rejoin.

        It is supposed to be called when the MySQL 8.0.21+ auto-rejoin attempts have been exhausted,
        on an OFFLINE replica that still belongs to the cluster
        """
        cluster_primary = self._get_primary_from_online_peer()
        if not cluster_primary:
            logger.warning("Instance does not have ONLINE peers. Cannot perform manual rejoin")
            return

        if not self._mysql.instance_belongs_to_cluster(
            unit_label=self.unit_label,
            from_instance=cluster_primary,
        ):
            logger.warning("Instance does not belong to the cluster. Cannot perform manual rejoin")
            return

        # add random delay to mitigate collisions when multiple units are rejoining
        # due the difference between the time we test for locks and acquire them
        # Not used for cryptographic purpose
        sleep(random.uniform(0, 1.5))  # noqa: S311

        try:
            lock_owner = self.get_blocking_lock_owner(cluster_primary, UNIT_ADD_LOCKNAME)
        except MySQLFetchLockError:
            logger.info("waiting: unable to read the cluster lock state")
            return

        if lock_owner:
            logger.info(f"waiting: cluster lock is held by {lock_owner}")
            return

        try:
            self._mysql.rejoin_instance_to_cluster(
                unit_address=self.unit_address,
                unit_label=self.unit_label,
                from_instance=cluster_primary,
            )
            return
        except MySQLRejoinInstanceToClusterError:
            logger.warning("Can't rejoin instance to cluster. Falling back to remove and add.")

        self._mysql.remove_instance(
            unit_label=self.unit_label,
            from_instance=cluster_primary,
            auto_dissolve=False,
        )
        self._mysql.add_instance_to_cluster(
            instance_address=self.unit_address,
            instance_unit_label=self.unit_label,
            from_instance=cluster_primary,
        )

    def update_endpoints(self) -> None:
        """Update the endpoints for the database relation."""
        self.database_relation._configure_endpoints(None)
        self._on_update_status(None)

    def _is_cluster_blocked(self) -> bool:
        """Performs cluster state checks for the update-status handler.

        Returns: a boolean indicating whether the update-status (caller) should
            no-op and return.
        """
        # We need to query member state from the server since member state would
        # be 'offline' if pod rescheduled during cluster creation, however
        # member-state in the unit peer databag will be 'waiting'
        try:
            member_state = self._mysql.get_member_state()
        except MySQLUnableToGetMemberStateError:
            logger.error("Error getting member state while checking if cluster is blocked")
            self.unit.status = MaintenanceStatus("Unable to get member state")
            return True

        if member_state == InstanceState.RECOVERING:
            # Block operations while unit is recovering
            logger.info(f"Unit {member_state=}")
            self.unit.status = MaintenanceStatus(member_state)
            return True

        # only assert for async replication state when online
        if member_state == InstanceState.ONLINE and not (
            self.replication_consumer.idle and self.replication_offer.idle
        ):
            logger.info("Skip status update when setting async replication")
            return True

        return False

    def _on_update_status(self, _: UpdateStatusEvent | None) -> None:
        """Handle the update status event."""
        if not self.upgrade.idle:
            # avoid changing status while upgrade is in progress
            logger.info("Application is upgrading. Skipping.")
            return
        if not self.unit.is_leader() and self._is_unit_waiting_to_join_cluster():
            # join cluster test takes precedence over blocked test
            # due to matching criteria
            logger.info("Attempting to join cluster")
            self.join_unit_to_cluster()
            return

        if self._is_cluster_blocked():
            logger.info("Cluster is blocked. Skipping.")
            return

        container = self.unit.get_container(CONTAINER_NAME)
        if not container.can_connect():
            logger.info("Cannot connect to pebble in the mysql container")
            return

        if self._handle_potential_cluster_crash_scenario():
            return

        if not self.unit.is_leader():
            return

        self._set_app_status()

    def _set_app_status(self) -> None:
        """Set the application status based on the cluster state."""
        try:
            primary_address = self._mysql.get_cluster_primary_address()
        except MySQLGetClusterPrimaryAddressError:
            return

        if not primary_address:
            logger.error("Cluster has no primary. Check cluster status on online units.")
            self.app.status = MaintenanceStatus("Cluster has no primary.")
            return

        if "s3-block-message" in self.app_peer_data:
            self.app.status = BlockedStatus(self.app_peer_data["s3-block-message"])
            return

        # Set active status when primary is known
        self.app.status = ActiveStatus()

    def _on_peer_relation_changed(self, event: RelationChangedEvent) -> None:
        """Handle the relation changed event."""
        # This handler is only taking care of setting
        # active status for secondary units
        if not self._is_peer_data_set:
            # Avoid running too early
            event.defer()
            return

        if self._is_unit_waiting_to_join_cluster():
            self.join_unit_to_cluster()

        if not self._mysql.reconcile_binlogs_collection(force_restart=True):
            logger.error("Failed to reconcile binlogs collection during peer relation event")

    def _on_peer_relation_departed(self, event: RelationDepartedEvent) -> None:
        """Handle the relation departed event."""
        if not self._mysql.reconcile_binlogs_collection(force_restart=True):
            logger.error("Failed to reconcile binlogs collection during peer departed event")

    def _on_database_storage_detaching(self, _) -> None:
        """Handle the database storage detaching event."""
        # Only executes if the unit was initialised
        if not self.unit_initialized():
            return

        # No need to remove the instance from the cluster if it is not a member of the cluster
        if not self._mysql.is_instance_in_cluster(self.unit_label):
            return

        if self.is_unit_primary and self.unit.name.split("/")[1] != "0":
            # Preemptively switch primary to unit 0
            logger.info("Switching primary to unit 0")
            try:
                self._mysql.set_cluster_primary(
                    new_primary_address=get_k8s_fqdn(
                        self.get_unit_hostname(f"{self.app.name}/0"), self.unit_label
                    )
                )
            except MySQLSetClusterPrimaryError:
                logger.warning("Failed to switch primary to unit 0")

        # If instance is part of a replica cluster, locks are managed by
        # the primary cluster primary (i.e. cluster set global primary)
        from_instance = None
        if self._mysql.is_cluster_replica():
            from_instance = self._mysql.get_cluster_global_primary_address()

        # The following operation uses locks to ensure that only one instance is removed
        # from the cluster at a time (to avoid split-brain or lack of majority issues)
        self._mysql.remove_instance(self.unit_label, from_instance=from_instance)


if __name__ == "__main__":
    main(MySQLOperatorCharm)
