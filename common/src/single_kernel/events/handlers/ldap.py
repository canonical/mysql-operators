# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import logging
import typing

from charmlibs.interfaces.ldap import (
    LdapProviderData,
    LdapReadyEvent,
    LdapRequirer,
    LdapUnavailableEvent,
)
from ops.framework import Object

from ...core import RELATION_LDAP
from ...managers import LDAPManager
from ..helpers import EventHelpers

if typing.TYPE_CHECKING:
    from ...charm import BaseCharm

logger = logging.getLogger(__name__)


class LDAPEventHandler(Object):
    """Class to deal with the LDAP requirer events."""

    def __init__(self, charm: BaseCharm, helpers: EventHelpers, manager: LDAPManager):
        """Initialize the class attributes."""
        super().__init__(charm, "LDAP")
        self._charm = charm
        self._helpers = helpers
        self._manager = manager

        self._requirer = LdapRequirer(charm, RELATION_LDAP)

        self.framework.observe(self._requirer.on.ldap_ready, self._on_ldap_ready)
        self.framework.observe(self._requirer.on.ldap_unavailable, self._on_ldap_unavailable)

    def _on_ldap_ready(self, _: LdapReadyEvent) -> None:
        """Event handler for the ldap-ready event."""
        logging.info("Enabling LDAP connection")
        self._helpers.config.toggle_ldap_plugin(True)
        self._helpers.apply_config()

    def _on_ldap_unavailable(self, _: LdapUnavailableEvent) -> None:
        """Event handler for the ldap-unavailable event."""
        logging.info("Disabling LDAP connection")
        self._helpers.config.toggle_ldap_plugin(False)
        self._helpers.apply_config()

    def get_ldap_information(self) -> LdapProviderData | None:
        """Get the LDAP info from the LDAP provider."""
        ldap_relation = self._charm.model.get_relation(RELATION_LDAP)
        if not ldap_relation:
            logger.debug(f"Skipping LDAP info: relation {RELATION_LDAP} missing")
            return

        ldap_info = self._requirer.consume_ldap_relation_data(ldap_relation)
        if not ldap_info:
            logger.debug(f"Skipping LDAP info: provider returned empty data")
            return

        return ldap_info
