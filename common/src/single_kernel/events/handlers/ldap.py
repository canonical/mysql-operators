# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import logging
import typing

from charmlibs.interfaces.certificate_transfer import (
    CertificatesAvailableEvent,
    CertificatesRemovedEvent,
    CertificateTransferRequires,
)
from charmlibs.interfaces.ldap import (
    LdapProviderData,
    LdapReadyEvent,
    LdapRequirer,
    LdapUnavailableEvent,
)
from ops.framework import Object
from ops.pebble import Error

from ...core import RELATION_LDAP, RELATION_LDAP_CERTS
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

        self._ldap_requirer = LdapRequirer(charm, RELATION_LDAP)
        self._ldap_certificates = CertificateTransferRequires(charm, RELATION_LDAP_CERTS)

        self.framework.observe(
            self._ldap_requirer.on.ldap_ready,
            self._on_ldap_ready,
        )
        self.framework.observe(
            self._ldap_requirer.on.ldap_unavailable,
            self._on_ldap_unavailable,
        )
        self.framework.observe(
            self._ldap_certificates.on.certificate_set_updated,
            self._on_ldap_certificate_available,
        )
        self.framework.observe(
            self._ldap_certificates.on.certificates_removed,
            self._on_ldap_certificate_removed,
        )

    def _get_tls_data(self) -> str | None:
        """Get the TLS data from the certificate provider ."""
        certificates = self._ldap_certificates.get_all_certificates()
        if not certificates:
            return None

        return "\n".join(sorted(certificates))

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

    def _on_ldap_certificate_available(self, event: CertificatesAvailableEvent) -> None:
        """Event handler for the ldap-certificate-available event."""
        ca = self._get_tls_data()

        try:
            self._manager.save_ca(ca)
        except Error as e:
            logger.error(f"Cannot write LDAP certificates: {e}")
            event.defer()
            return

        ldap_enabled = bool(self.get_ldap_information())
        self._helpers.config.toggle_ldap_plugin(ldap_enabled)
        self._helpers.apply_config()

    def _on_ldap_certificate_removed(self, event: CertificatesRemovedEvent) -> None:
        """Event handler for the ldap-certificate-removed event."""
        try:
            self._manager.prune_ca()
        except Error as e:
            logger.error(f"Cannot remove LDAP certificates: {e}")
            event.defer()
            return

        ldap_enabled = bool(self.get_ldap_information())
        self._helpers.config.toggle_ldap_plugin(ldap_enabled)
        self._helpers.apply_config()

    def get_ldap_ca_path(self) -> str | None:
        """Get the LDAP CA path from the TLS provider."""
        ca_path = self._manager.load_ca()
        if not ca_path:
            logger.debug(f"Skipping LDAP CA: relation {RELATION_LDAP_CERTS} missing")
            return

        return str(ca_path)

    def get_ldap_information(self) -> LdapProviderData | None:
        """Get the LDAP info from the LDAP provider."""
        ldap_relation = self._charm.model.get_relation(RELATION_LDAP)
        if not ldap_relation:
            logger.debug(f"Skipping LDAP info: relation {RELATION_LDAP} missing")
            return

        ldap_info = self._ldap_requirer.consume_ldap_relation_data(ldap_relation)
        if not ldap_info:
            logger.debug(f"Skipping LDAP info: provider returned empty data")
            return

        return ldap_info
