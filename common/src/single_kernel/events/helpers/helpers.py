# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import logging
import socket
import typing

from mysql_shell.executors.errors import ExecutionError
from mysql_shell.models import ClusterRole, ClusterStatus, InstanceRole, InstanceState
from ops.model import ActiveStatus, BlockedStatus, MaintenanceStatus, StatusBase

from ...core import RELATION_DATABASE
from ...managers.clients import Clients
from ...managers.managers import ConfigManager, RollingManager
from ...managers.models import MachineHost
from .events import ConfigHelper, RollingHelper

if typing.TYPE_CHECKING:
    from ...charm import BaseCharm

logger = logging.getLogger(__name__)


class EventHelpers:
    """Class to wrap all the event helpers."""

    def __init__(self, charm: BaseCharm, clients: Clients):
        """Initialize the class attributes."""
        self._charm = charm
        self._clients = clients

        self._config = ConfigHelper(charm, ConfigManager(None, charm.system, clients))
        self._rolling = RollingHelper(charm, RollingManager(None, charm.system, clients))

    @property
    def config(self) -> ConfigHelper:
        """Return the config helper."""
        return self._config

    @property
    def rolling(self) -> RollingHelper:
        """Return the rolling helper."""
        return self._rolling

    @property
    def cluster_initialized(self) -> bool:
        """Return whether the operator is initialized."""
        if not self._charm.service_server.running:
            logger.debug(f"Failed to connect to MySQL Server: server is not running")
            return False

        try:
            cluster_labels = self._clients.instance.fetch_cluster_labels()
        except ExecutionError as e:
            logger.debug(f"Failed to fetch the cluster labels: {e}")
            return False

        return self._charm.cluster_name in cluster_labels

    @property
    def ldap_enabled(self) -> bool:
        """Return whether LDAP is enabled."""
        return self._config.check_ldap()

    def apply_config(self) -> None:
        """Apply the MySQL instance config."""
        try:
            config_old = self._config.load_config()
            config_new = self._config.save_config()
        except FileNotFoundError as e:
            logger.debug(f"Skipping configuration: {e}")
            return

        _______ = self._config.apply_config(config_old, config_new)
        restart = self._config.check_restart(config_old, config_new)

        if self.cluster_initialized and restart:
            logger.info("Configuration change requires restart")
            self._rolling.callbacks.request_async_lock(callback_id="restart")

    def build_cluster_endpoints(self, relation: str) -> tuple[list, list, list]:
        """Return the MySQL cluster endpoints."""
        cluster_instances = self._clients.cluster.fetch_instances()

        unit_labels = {self._charm.get_unit_label(unit): unit for unit in self._charm.units}

        primary_addresses = []
        replica_addresses = []
        offline_addresses = []

        for label, info in cluster_instances.items():
            # When the instance is still catching up with the primary instance,
            # the label assigned by the operator may not be applied yet.
            if info["status"] == InstanceState.RECOVERING:
                continue

            # When the unit is still joining the peer-to-peer relation
            if label not in unit_labels:
                continue

            # When the unit address is not yet available (DNS / databag persistence),
            # so it will be filled in by the next event calling this function.
            unit_address = self._charm.get_unit_address(unit_labels[label], relation)
            if not unit_address:
                continue

            if info["status"] != InstanceState.ONLINE:
                offline_addresses.append(unit_address)
            if info["status"] == InstanceState.ONLINE and info["memberRole"] == "SECONDARY":
                replica_addresses.append(unit_address)
            if info["status"] == InstanceState.ONLINE and info["memberRole"] == "PRIMARY":
                primary_addresses.append(unit_address)

        return (
            [f"{address}:{self._charm.service_server.port}" for address in primary_addresses],
            [f"{address}:{self._charm.service_server.port}" for address in replica_addresses],
            [f"{address}:{self._charm.service_server.port}" for address in offline_addresses],
        )

    def build_app_status(self) -> StatusBase:
        """Build the MySQL cluster application status."""
        units = self._clients.cluster.fetch_instances()
        state = self._clients.cluster.fetch_state()

        match state:
            case ClusterStatus.OK | ClusterStatus.OK_PARTIAL:
                return ActiveStatus("Healthy")
            case ClusterStatus.OK_NO_TOLERANCE | ClusterStatus.OK_NO_TOLERANCE_PARTIAL:
                return ActiveStatus("Healthy") if len(units) < 3 else ActiveStatus("Degraded")
            case ClusterStatus.NO_QUORUM:
                return BlockedStatus("No quorum")
            case ClusterStatus.OFFLINE | ClusterStatus.ERROR:
                return BlockedStatus("No online members")
            case ClusterStatus.UNREACHABLE:
                return BlockedStatus("No connectivity")

        return MaintenanceStatus("Unknown")

    def build_unit_status(self) -> StatusBase:
        """Build the MySQL cluster unit status."""
        role = self._clients.instance.fetch_role()
        state = self._clients.instance.fetch_state()

        if state != InstanceState.ONLINE:
            return MaintenanceStatus()
        if role != InstanceRole.PRIMARY:
            return ActiveStatus()

        cluster_role = self._clients.cluster.fetch_role()
        cluster_state = self._clients.cluster.fetch_state()

        if cluster_state and cluster_role == ClusterRole.PRIMARY:
            return ActiveStatus(f"Primary")
        if cluster_state and cluster_role == ClusterRole.REPLICA:
            return ActiveStatus(f"Standby ({cluster_state.value})")

        return MaintenanceStatus("Unknown")

    def build_unit_hostname(self) -> MachineHost:
        """Build the MySQL cluster unit hostname."""
        return MachineHost(
            address=self._charm.get_unit_address(self._charm.unit),
            names=[
                socket.gethostname(),
                socket.getfqdn(),
            ],
        )

    def update_database_endpoints(self) -> None:
        """Update the endpoints for the database-provider consumers.

        This is a work-around to quickly react upon topology changes when
        there is no good detection mechanism. It targets the situation when
        there are scale-up / scale-down / self-healing operations on a `database`
        related application, and only the leader can update certain fields.
        """
        if not self.cluster_initialized:
            return
        if not self._charm.unit.is_leader():
            return
        if self._charm.refreshing:
            return

        database_relations = self._charm.model.relations[RELATION_DATABASE]
        if not database_relations:
            logger.debug(f"Skipping endpoints update: relation {RELATION_DATABASE} missing")
            return

        self._charm.update_app_labels()

        for relation in database_relations:
            if not relation.units:
                logger.debug(f"Skipping endpoints update: relation-joined event did not run")
                continue

            logger.info("Updating database endpoints")
            self._charm.database.update_database_endpoints(relation.id)
