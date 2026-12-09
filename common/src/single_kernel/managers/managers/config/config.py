# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import configparser
import logging
from io import StringIO
from typing import Any

from charmlibs.interfaces.ldap import LdapProviderData

from ....workload import BaseSystem
from ...clients import Clients
from .config_audit import AuditConfigHelper, AuditFormat, AuditPolicy, AuditStrategy
from .config_ldap import LDAPConfigHelper
from .config_password import PasswordConfigHelper
from .config_profile import Profile, ProfileConfigHelper

logger = logging.getLogger(__name__)


class ConfigManager:
    """Class to deal with the MySQL server config."""

    static_keys = {
        "admin_address",
        "report_host",
        "log_error",
    }

    def __init__(self, state: None, system: BaseSystem, clients: Clients):
        """Initialize the class attributes."""
        self._state = state
        self._system = system
        self._clients = clients

        self._audit_enabled = True
        self._ldap_enabled = False

        self._audit_helper = AuditConfigHelper(system.paths)
        self._ldap_helper = LDAPConfigHelper()
        self._profile_helper = ProfileConfigHelper(system.paths)
        self._password_helper = PasswordConfigHelper()

    def build_server_config(
        self,
        audit_format: AuditFormat,
        audit_policy: AuditPolicy,
        audit_strategy: AuditStrategy,
        ldap_information: LdapProviderData | None,
        ldap_cert_path: str | None,
        ldap_roles_map: str | None,
        ldap_search_attribute: str,
        binlog_retention_days: int,
        instance_address: str,
        memory_profile: Profile,
        memory_limit: int | None = None,
        max_connections: int | None = None,
    ) -> dict:
        """Builds the MySQL server config."""
        memory = self._system.runtime.get_memory()
        if memory_limit:
            memory = min(memory, memory_limit)

        profile_config = self._profile_helper.get_config(memory_profile, memory, max_connections)
        password_config = self._password_helper.get_config()

        config = {
            "activate_all_roles_on_login": "ON",
            "binlog_expire_logs_seconds": binlog_retention_days * 24 * 60 * 60,
            "datadir": str(self._system.paths.mysql_data),
            "bind_address": "0.0.0.0",
            "admin_address": instance_address,
            "report_host": instance_address,
            "enforce_gtid_consistency": "ON",
            "gtid_mode": "ON",
            "general_log": "OFF",
            "general_log_file": str(self._system.paths.mysql_logs / "general.log"),
            "log_bin": str(self._system.paths.mysql_logs / "binlog"),
            "log_bin_index": str(self._system.paths.mysql_logs / "binlog.index"),
            "log_error": str(self._system.paths.mysql_logs / "error.log"),
            "log_error_services": "log_filter_internal;log_sink_internal",
            "slow_query_log_file": str(self._system.paths.mysql_logs / "slow.log"),
            "max_connect_errors": 10000,
            **profile_config,
            **password_config,
        }

        if self._audit_enabled:
            config.update(
                self._audit_helper.get_config(
                    fmt=audit_format,
                    policy=audit_policy,
                    strategy=audit_strategy,
                ),
            )
        if self._ldap_enabled:
            config.update(
                self._ldap_helper.get_config(
                    base_dn=ldap_information.base_dn,
                    bind_user=ldap_information.bind_dn,
                    bind_pass=ldap_information.bind_password,
                    conn_url=ldap_information.urls[0],
                    cert_path=ldap_cert_path,
                    roles_map=ldap_roles_map,
                    search_attr=ldap_search_attribute,
                ),
            )

        return config

    def calculate_buffer_pool(self) -> int:
        """Calculate the MySQL server buffer pool."""
        memory = self._system.runtime.get_memory()
        params = self._profile_helper.calculate_buffer_pool(memory)

        return params[0]

    def read_server_config(self) -> dict:
        """Reads the MySQL server config."""
        string = self._system.paths.mysql_config_custom.read_text()
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(string)

        return dict(parser["mysqld"])

    def write_server_config(self, config: dict) -> None:
        """Writes the MySQL server config."""
        parser = configparser.ConfigParser(interpolation=None)
        parser["mysqld"] = config

        with StringIO() as string:
            parser.write(string)
            self._system.paths.mysql_config_custom.write_text(string.getvalue())

    def compute_diff(self, config_1: dict, config_2: dict) -> set[str]:
        """Computes the set of different keys between the two configurations."""
        similar_keys = config_1.keys() & config_2.keys()
        distinct_keys = config_1.keys() ^ config_2.keys()

        for key in similar_keys:
            if config_1[key] != config_2[key]:
                distinct_keys.add(key)

        return distinct_keys

    def check_static_key(self, keys: set[str]) -> bool:
        """Return whether any static key is present."""
        all_static_keys = (
            self.static_keys
            | self._audit_helper.static_keys
            | self._ldap_helper.static_keys
            | self._profile_helper.static_keys
            | self._password_helper.static_keys
        )

        return bool(keys & all_static_keys)

    def filter_static_keys(self, keys: set[str]) -> set[str]:
        """Return the set of filtered our static keys."""
        all_static_keys = (
            self.static_keys
            | self._audit_helper.static_keys
            | self._ldap_helper.static_keys
            | self._profile_helper.static_keys
            | self._password_helper.static_keys
        )

        return set(keys - all_static_keys)

    def update_dynamic_var(self, key: str, val: Any) -> None:
        """Update a MySQL server dynamic variable."""
        self._clients.instance.update_variable(key, val)

    def toggle_audit_plugin(self, enable: bool) -> None:
        """Toggle the audit plugin."""
        self._audit_enabled = enable

    def toggle_ldap_plugin(self, enable: bool) -> None:
        """Toggle the LDAP plugin."""
        self._ldap_enabled = enable
