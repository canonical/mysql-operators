# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import logging

from charmlibs.pathops import PathProtocol

from ...state import PeerState
from ...workload import BaseSystem
from ..clients import Clients

logger = logging.getLogger(__name__)


class LDAPManager:
    """Class to deal with the operator LDAP."""

    ca_file_name = "custom-ca.pem"

    def __init__(self, state: PeerState, system: BaseSystem, clients: Clients):
        """Initialize the class attributes."""
        self._state = state
        self._system = system
        self._clients = clients

    @property
    def type(self) -> str:
        """Return the type of the TLS manager."""
        return "ldap"

    def load_ca(self) -> PathProtocol | None:
        """Load the LDAP CA path."""
        path = self._system.paths.mysql_data / f"{self.type}_{self.ca_file_name}"
        if not path.exists():
            return

        return path

    def save_ca(self, ca: str | None) -> PathProtocol | None:
        """Save the LDAP CA into the filesystem."""
        if not ca:
            return

        path = self._system.paths.mysql_data / f"{self.type}_{self.ca_file_name}"
        path.write_text(data=ca, mode=0o400, user=self._system.user, group=self._system.group)
        return path

    def prune_ca(self) -> None:
        """Prune the LDAP CA from the filesystem."""
        path = self._system.paths.mysql_data / f"{self.type}_{self.ca_file_name}"
        path.unlink(missing_ok=True)
