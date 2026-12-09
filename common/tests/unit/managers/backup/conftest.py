# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

from unittest.mock import MagicMock

import pytest

from single_kernel.managers.managers.backup import S3BackupManager


@pytest.fixture()
def manager(clients) -> S3BackupManager:
    """Return an S3 backup manager."""
    return S3BackupManager(state=MagicMock(), system=MagicMock(), clients=clients)
