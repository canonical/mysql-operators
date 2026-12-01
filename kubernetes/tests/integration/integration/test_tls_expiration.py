# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import logging
import time
from pathlib import Path

import jubilant
from cryptography import x509
from jubilant import Juju
from tenacity import Retrying, stop_after_delay, wait_fixed

from ..constants import TLS_CLIENT_RELATION
from ..helpers import is_connection_possible
from ..helpers_ha import (
    CHARM_METADATA,
    MINUTE_SECS,
    get_app_units,
    get_mysql_server_credentials,
    get_unit_address,
    insert_mysql_test_data,
    verify_mysql_test_data,
    wait_for_apps_status,
)

logger = logging.getLogger(__name__)

MYSQL_APP_NAME = "mysql-k8s"
TLS_APP_NAME = "self-signed-certificates"
TABLE_NAME = "tls_expiration"

# The provider renews its CA once it is `certificate-validity` away from expiring,
# and the CA validity must be at least twice the certificate one
CERTIFICATE_VALIDITY_SECS = 10 * MINUTE_SECS
CA_VALIDITY_SECS = 25 * MINUTE_SECS

CA_FILE = "custom-ca.pem"
CERT_FILE = "custom-server-cert.pem"
KEY_FILE = "custom-server-key.pem"
PREVIOUS_CA_FILE = "custom-ca-previous.pem"


def test_build_and_deploy(juju: Juju, charm: str) -> None:
    """Simple test to ensure that the MySQL charm gets deployed."""
    logging.info("Deploying MySQL cluster")
    juju.deploy(
        charm=charm,
        app=MYSQL_APP_NAME,
        base="ubuntu@26.04",
        config={"profile": "testing"},
        resources={"mysql-image": CHARM_METADATA["resources"]["mysql-image"]["upstream-source"]},
        storage={"data": "500M", "archive": "250M", "logs": "250M", "temp": "250M"},
        num_units=3,
        trust=True,
    )

    logging.info("Wait for applications to become active")
    juju.wait(
        ready=wait_for_apps_status(jubilant.all_active, MYSQL_APP_NAME),
        timeout=20 * MINUTE_SECS,
    )


def test_certificate_expiration(juju: Juju) -> None:
    """Test the TLS certificate expiration and renewal on a running cluster."""
    app_units = get_app_units(juju, MYSQL_APP_NAME)

    logger.info("Deploy TLS operator")
    juju.deploy(
        TLS_APP_NAME,
        channel="1/stable",
        config={
            "ca-common-name": "Test CA",
            "certificate-validity": f"{CERTIFICATE_VALIDITY_SECS // MINUTE_SECS}m",
            "root-ca-validity": f"{CA_VALIDITY_SECS // MINUTE_SECS}m",
        },
        base="ubuntu@24.04",
    )

    logger.info("Relate to TLS operator")
    juju.integrate(f"{MYSQL_APP_NAME}:{TLS_CLIENT_RELATION}", f"{TLS_APP_NAME}:certificates")
    juju.wait(
        ready=wait_for_apps_status(jubilant.all_active, MYSQL_APP_NAME, TLS_APP_NAME),
        timeout=5 * MINUTE_SECS,
        delay=5,
    )

    credentials = get_mysql_server_credentials(juju, app_units[0])
    config = {
        "username": credentials["username"],
        "password": credentials["password"],
    }

    # After relating only encrypted connection should be possible
    logger.info("Asserting connections after relation")
    for unit_name in app_units:
        config["host"] = get_unit_address(juju, MYSQL_APP_NAME, unit_name)
        assert is_connection_possible(config, **{"ssl_disabled": False}) is True
        assert is_connection_possible(config, **{"ssl_disabled": True}) is False

    logger.info("Downloading TLS certificate from deployed app")
    download_client_certificate(juju, f"{MYSQL_APP_NAME}/0")

    logger.info("Asserting verified connections with the current certificate")
    assert is_verified_connection_possible(juju, CA_FILE)

    logger.info("Asserting data access with the current certificate")
    insert_mysql_test_data(juju, MYSQL_APP_NAME, TABLE_NAME, "before-renewal")
    verify_mysql_test_data(juju, MYSQL_APP_NAME, TABLE_NAME, "before-renewal")

    logger.info("Storing current certificate before expiration")
    old_certificate = Path(CERT_FILE).read_text()
    assert old_certificate

    logger.info("Waiting for certificate to expire")
    old_certificate_expiry = get_certificate_expiry(old_certificate)
    time.sleep(max(0.0, old_certificate_expiry - time.time()))

    # The units renew their certificates shortly before they expire,
    # poll the cluster rather than guessing how long that takes
    for attempt in Retrying(
        stop=stop_after_delay(CERTIFICATE_VALIDITY_SECS),
        wait=wait_fixed(15),
        reraise=True,
    ):
        with attempt:
            logger.info("Checking verified connections after expiration")
            assert is_verified_connection_possible(juju, CA_FILE)

    logger.info("Storing new certificate after renewal")
    download_client_certificate(juju, f"{MYSQL_APP_NAME}/0")
    new_certificate = Path(CERT_FILE).read_text()
    assert new_certificate
    assert new_certificate != old_certificate

    logger.info("Asserting data access with the updated certificate")
    insert_mysql_test_data(juju, MYSQL_APP_NAME, TABLE_NAME, "after-renewal")
    verify_mysql_test_data(juju, MYSQL_APP_NAME, TABLE_NAME, "after-renewal")

    juju.wait(
        ready=wait_for_apps_status(jubilant.all_active, MYSQL_APP_NAME, TLS_APP_NAME),
        timeout=5 * MINUTE_SECS,
    )


def test_ca_rotation_by_expiration(juju: Juju) -> None:
    """Test the CA rotation triggered by the expiration of the CA on the TLS provider side."""
    logger.info("Storing current CA and certificate")

    download_client_certificate(juju, f"{MYSQL_APP_NAME}/0")
    old_ca = Path(CA_FILE).read_text()
    assert old_ca

    old_certificate = Path(CERT_FILE).read_text()
    assert old_certificate
    Path(PREVIOUS_CA_FILE).write_text(old_ca)

    logger.info("Asserting verified connections with the current CA")
    assert is_verified_connection_possible(juju, PREVIOUS_CA_FILE)

    logger.info("Asserting data access with the current CA")
    insert_mysql_test_data(juju, MYSQL_APP_NAME, TABLE_NAME, "before-rotation")
    verify_mysql_test_data(juju, MYSQL_APP_NAME, TABLE_NAME, "before-rotation")

    logger.info("Waiting for CA to be rotated")
    old_ca_expiry = get_certificate_expiry(old_ca)
    rotation_timeout = max(0.0, old_ca_expiry - time.time()) + CERTIFICATE_VALIDITY_SECS

    # The units pick the renewed CA up at their next certificate renewal,
    # poll the downloaded material rather than guessing how long that takes
    for attempt in Retrying(
        stop=stop_after_delay(rotation_timeout),
        wait=wait_fixed(15),
        reraise=True,
    ):
        with attempt:
            download_client_certificate(juju, f"{MYSQL_APP_NAME}/0")
            assert Path(CA_FILE).read_text() != old_ca
            assert Path(CERT_FILE).read_text() != old_certificate

    # The rotation may still be rolling through the units at this point
    for attempt in Retrying(
        stop=stop_after_delay(CERTIFICATE_VALIDITY_SECS),
        wait=wait_fixed(15),
        reraise=True,
    ):
        with attempt:
            logger.info("Checking verified connections after rotation")
            assert is_verified_connection_possible(juju, CA_FILE) is True
            assert is_verified_connection_possible(juju, PREVIOUS_CA_FILE, any_unit=True) is False

    logger.info("Asserting data access with the new CA")
    insert_mysql_test_data(juju, MYSQL_APP_NAME, TABLE_NAME, "after-rotation")
    verify_mysql_test_data(juju, MYSQL_APP_NAME, TABLE_NAME, "after-rotation")

    juju.wait(
        ready=wait_for_apps_status(jubilant.all_active, MYSQL_APP_NAME, TLS_APP_NAME),
        timeout=5 * MINUTE_SECS,
    )


def download_client_certificate(juju: Juju, unit_name: str) -> None:
    """Copy the client certificate files from a unit to the host's filesystem."""
    juju.scp(
        source=f"{unit_name}:/var/lib/mysql/data/client_{CA_FILE}",
        destination=CA_FILE,
        container="mysql",
    )
    juju.scp(
        source=f"{unit_name}:/var/lib/mysql/data/client_{CERT_FILE}",
        destination=CERT_FILE,
        container="mysql",
    )
    juju.scp(
        source=f"{unit_name}:/var/lib/mysql/data/client_{KEY_FILE}",
        destination=KEY_FILE,
        container="mysql",
    )


def get_certificate_expiry(certificate: str) -> float:
    """Return the expiry of a PEM certificate as a UNIX timestamp."""
    return x509.load_pem_x509_certificate(certificate.encode()).not_valid_after_utc.timestamp()


def is_verified_connection_possible(juju: Juju, ca_path: str, any_unit: bool = False) -> bool:
    """Check whether the units server certificates can be verified using a given CA.

    Args:
        juju: The Juju instance
        ca_path: The path to the CA file to verify the server certificates with
        any_unit: Whether a single verified unit is enough (instead of all of them)
    """
    app_units = get_app_units(juju, MYSQL_APP_NAME)
    credentials = get_mysql_server_credentials(juju, app_units[0])
    config = {
        "username": credentials["username"],
        "password": credentials["password"],
    }

    # The certificates only include the unit name as the common name,
    # so the CA chain is verified, but not the server identity
    results = []
    for unit_name in app_units:
        config["host"] = get_unit_address(juju, MYSQL_APP_NAME, unit_name)
        results.append(is_connection_possible(config, ssl_ca=ca_path, ssl_verify_cert=True))

    return any(results) if any_unit else all(results)
