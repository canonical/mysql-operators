# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

from unittest.mock import create_autospec

import pytest

from single_kernel.managers.clients import Clients
from single_kernel.managers.clients.mysql_server import (
    MySQLClusterClient,
    MySQLClusterSetClient,
    MySQLInstanceClient,
)


@pytest.fixture()
def clients() -> Clients:
    """Return the MySQL clients, with all their methods mocked."""
    return Clients(
        instance_client=create_autospec(MySQLInstanceClient, instance=True),
        cluster_client=create_autospec(MySQLClusterClient, instance=True),
        cluster_set_client=create_autospec(MySQLClusterSetClient, instance=True),
    )
