# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import logging
import typing
from typing import Any

from ....managers import ConfigManager
from ....managers.managers.config import AuditFormat

if typing.TYPE_CHECKING:
    from ....charm import BaseCharm

logger = logging.getLogger(__name__)


class ConfigHelper:
    """Class to deal with the database config."""

    def __init__(self, charm: BaseCharm, manager: ConfigManager):
        """Initialize the class attributes."""
        self._charm = charm
        self._manager = manager

    def calculate_buffer_pool(self) -> int:
        """Calculate the instance buffer pool configuration."""
        return self._manager.calculate_buffer_pool()

    def check_ldap(self) -> bool:
        """Check whether LDAP is enabled."""
        return self._manager._ldap_enabled

    def check_restart(self, config_old: dict[str, Any], config_new: dict[str, Any]) -> bool:
        """Check whether the instance needs to be restarted."""
        config_diff = self._manager.compute_diff(config_old, config_new)
        static_diff = self._manager.check_static_key(config_diff)

        return static_diff

    def apply_config(self, config_old: dict[str, Any], config_new: dict[str, Any]) -> None:
        """Apply the instance configuration."""
        config_diff = self._manager.compute_diff(config_old, config_new)
        dynamic_diff = self._manager.filter_static_keys(config_diff)

        for key in dynamic_diff:
            self._manager.update_dynamic_var(
                key=key.removeprefix("loose-"),
                val=config_new[key],
            )

    def load_config(self) -> dict[str, Any]:
        """Load the instance configuration."""
        return self._manager.read_server_config()

    def save_config(self) -> dict[str, Any]:
        """Save the instance configuration, returning the new configuration."""
        self._manager.toggle_audit_plugin(self._charm.config.plugin_audit_enabled)

        unit_address = self._charm.get_unit_label(self._charm.unit)
        unit_hostname = self._charm.system.runtime.get_hostname(unit_address)

        logger.info("Building instance configuration")
        config = self._manager.build_server_config(
            audit_format=AuditFormat.JSON,
            audit_policy=self._charm.config.logs_audit_policy,
            audit_strategy=self._charm.config.plugin_audit_strategy,
            ldap_information=self._charm.ldap.get_ldap_information(),
            ldap_roles_map=self._charm.config.ldap_map,
            ldap_search_attribute=self._charm.config.ldap_search_attribute,
            binlog_retention_days=self._charm.config.binlog_retention_days,
            instance_address=unit_hostname,
            memory_profile=self._charm.config.profile,
            memory_limit=self._charm.config.profile_limit_memory,
            max_connections=self._charm.config.max_connections,
        )

        logger.info("Saving instance configuration")
        self._manager.write_server_config(config)

        # The returned configuration needs to be sanitized so that it can be compared
        # against the configuration that gets read from the persisted file. The latter
        # returns all its values as strings, due to Python's configparser library usage.
        return {key: str(val) for key, val in config.items()}

    def toggle_audit_plugin(self, enable: bool) -> None:
        """Toggle the audit plugin."""
        self._manager.toggle_audit_plugin(enable)

    def toggle_ldap_plugin(self, enable: bool) -> None:
        """Toggle the LDAP plugin."""
        self._manager.toggle_ldap_plugin(enable)
