# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import pytest
from mysql_shell.models import ClusterStatus

HEALTHY_CLUSTER_STATUSES = [
    ClusterStatus.OK,
    ClusterStatus.OK_PARTIAL,
    ClusterStatus.OK_NO_TOLERANCE,
]
UNHEALTHY_CLUSTER_STATUSES = [
    ClusterStatus.OK_NO_TOLERANCE_PARTIAL,
    ClusterStatus.NO_QUORUM,
    ClusterStatus.OFFLINE,
    ClusterStatus.ERROR,
    ClusterStatus.UNKNOWN,
    ClusterStatus.UNREACHABLE,
    ClusterStatus.INVALIDATED,
]

# Instance entries, as reported by MySQL Shell 8.4 `cluster.status()`
REGULAR_INSTANCE = {
    "address": "mysql-1.local:3306",
    "memberRole": "SECONDARY",
    "mode": "R/O",
    "role": "HA",
    "status": "ONLINE",
    "version": "8.4.8",
}
HIDDEN_INSTANCE = {
    **REGULAR_INSTANCE,
    "hiddenFromRouter": True,
}
OFFLINE_INSTANCE = {
    **REGULAR_INSTANCE,
    "instanceErrors": ["WARNING: Instance has 'offline_mode' enabled."],
}
ISOLATED_INSTANCE = {
    **OFFLINE_INSTANCE,
    "hiddenFromRouter": True,
}


@pytest.mark.parametrize("status", HEALTHY_CLUSTER_STATUSES)
def test_check_cluster_healthy(manager, clients, status):
    """Test that healthy clusters pass the check."""
    clients.cluster.fetch_instances.return_value = {"mysql-0": REGULAR_INSTANCE}
    clients.cluster.fetch_state.return_value = status

    manager.check_cluster()


@pytest.mark.parametrize("status", UNHEALTHY_CLUSTER_STATUSES)
def test_check_cluster_unhealthy(manager, clients, status):
    """Test that unhealthy clusters fail the check."""
    clients.cluster.fetch_instances.return_value = {"mysql-0": REGULAR_INSTANCE}
    clients.cluster.fetch_state.return_value = status

    with pytest.raises(RuntimeError, match="not in a healthy state"):
        manager.check_cluster()


def test_check_cluster_backup_in_progress(manager, clients):
    """Test that clusters with an isolated instance fail the check."""
    clients.cluster.fetch_state.return_value = ClusterStatus.OK
    clients.cluster.fetch_instances.return_value = {
        "mysql-0": REGULAR_INSTANCE,
        "mysql-1": ISOLATED_INSTANCE,
    }

    with pytest.raises(RuntimeError, match="in progress in instance mysql-1"):
        manager.check_cluster()


@pytest.mark.parametrize("info", [HIDDEN_INSTANCE, OFFLINE_INSTANCE])
def test_check_cluster_partially_isolated(manager, clients, info):
    """Test that instances need to be both offline and hidden to be considered isolated."""
    clients.cluster.fetch_state.return_value = ClusterStatus.OK
    clients.cluster.fetch_instances.return_value = {"mysql-0": info}

    manager.check_cluster()


def test_check_cluster_status_failure(manager, clients):
    """Test that clusters whose status cannot be fetched fail the check."""
    # The MySQL clients return these values when the status cannot be fetched
    clients.cluster.fetch_instances.return_value = {}
    clients.cluster.fetch_state.return_value = None

    with pytest.raises(RuntimeError, match="not in a healthy state"):
        manager.check_cluster()
