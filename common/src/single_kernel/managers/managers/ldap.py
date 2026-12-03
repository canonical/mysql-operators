# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import logging

from ...state import PeerState
from ...workload import BaseSystem
from ..clients import Clients

logger = logging.getLogger(__name__)


class LDAPManager:
    """Class to deal with the operator LDAP."""

    def __init__(self, state: PeerState, system: BaseSystem, clients: Clients):
        """Initialize the class attributes."""
        self._state = state
        self._system = system
        self._clients = clients
