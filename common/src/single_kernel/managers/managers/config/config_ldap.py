# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

from urllib import parse


class LDAPConfigHelper:
    """Class to deal with the MySQL server LDAP plugin config."""

    static_keys = {
        "authentication_ldap_simple_bind_root_dn",
        "authentication_ldap_simple_bind_root_pwd",
        "authentication_ldap_simple_ca_path",
        "authentication_ldap_simple_server_host",
        "authentication_ldap_simple_server_port",
        "authentication_ldap_simple_tls",
    }

    def __init__(self):
        """Initialize the class attributes."""
        pass

    def get_config(
        self,
        base_dn: str,
        bind_user: str,
        bind_pass: str,
        conn_url: str,
        cert_path: str | None,
        roles_map: str | None,
        search_attr: str,
    ) -> dict:
        """Return the operator LDAP specific config."""
        if not cert_path:
            cert_path = ""
        if not roles_map:
            roles_map = ""

        conn_url = parse.urlparse(conn_url)

        return {
            "authentication_ldap_simple_bind_base_dn": base_dn,
            "authentication_ldap_simple_bind_root_dn": bind_user,
            "authentication_ldap_simple_bind_root_pwd": bind_pass,
            "authentication_ldap_simple_ca_path": cert_path,
            "authentication_ldap_simple_group_role_mapping": roles_map,
            "authentication_ldap_simple_user_search_attr": search_attr,
            "authentication_ldap_simple_server_host": conn_url.hostname,
            "authentication_ldap_simple_server_port": conn_url.port,
            "authentication_ldap_simple_tls": "ON",
        }
