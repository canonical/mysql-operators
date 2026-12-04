#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Out-of-place migration of a Charmed MySQL 8.0 cluster to Charmed MySQL 8.4.

There is no in-place `juju refresh` path between the 8.0 and 8.4 charm tracks, and
cluster-to-cluster (ClusterSet) replication between them is rejected by both charms
(exact MySQL version match is enforced on the async replication relation). This
script therefore performs a side-by-side migration within the same Juju model:

  1. preflight  - inspect the 8.0 application and its integrations, refuse unsupported setups
  2. deploy     - deploy the 8.4 application next to the 8.0 one
  3. prepare    - integrate the 8.4 app with non-client apps (TLS, S3, COS, tracing) and
                  let the 8.4 charm create every user database (temporary data-integrator apps),
                  so that the charm-managed per-database roles exist on the target
  4. freeze     - disable all writes on the 8.0 cluster (locks client accounts, kills their
                  sessions, enables offline_mode and super_read_only)  <-- downtime starts
  5. transfer   - copy all user schemas 8.0 -> 8.4 with MySQL Shell `util.copy_instance`
  6. verify     - compare exact row counts of every table (optionally CHECKSUM TABLE)
  7. switch     - move every `database` (mysql_client) integration from 8.0 to 8.4  <-- downtime ends

Progress is recorded in a JSON state file, so the script can be re-run to resume after a
failure. `rollback` re-opens the 8.0 cluster for writes and moves client integrations back.

Requirements: Python >= 3.10, `jubilant`, a logged-in `juju` CLI.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import jubilant

logger = logging.getLogger("mysql-migrate")

DEFAULT_SOURCE = "mysql-k8s"

STEPS = ("preflight", "deploy", "prepare", "freeze", "transfer", "verify", "switch")

RESULT_MARKER = "@@MIGRATION-RESULT@@"

# Schemas never copied: MySQL internal + InnoDB Cluster metadata (each cluster owns its own)
SYSTEM_SCHEMAS = (
    "information_schema",
    "mysql",
    "mysql_innodb_cluster_metadata",
    "performance_schema",
    "sys",
)

# Accounts managed by the 8.0 charm or by MySQL itself. They are never locked nor copied.
SOURCE_SYSTEM_USERS = ("root", "serverconfig", "clusteradmin", "monitoring", "backups")
SOURCE_SYSTEM_USER_PREFIXES = ("mysql.", "mysql_innodb_cluster_", "mysql_innodb_cs_")
# Accounts created by the charms for integrations (recreated by the 8.4 charm), and charm
# roles (the 8.4 charm has its own). Never copied with --copy-users.
SOURCE_CHARM_ACCOUNT_PREFIXES = ("relation-", "mysql_router", "charmed_")
SOURCE_CHARM_ACCOUNTS = ("mysqlrouter",)

# System user -> field of the app peer secret (label `database-peers.<app>.app`) holding its
# password: `serverconfig` on the 8.0 charm, `charmed-operator` on the 8.4 charm
SECRET_PASSWORD_FIELDS = {
    "serverconfig": "server-config-password",
    "charmed-operator": "operator-password",
}

# 8.0 endpoint -> 8.4 endpoint(s), for integrations moved BEFORE the downtime window
PREPARE_ENDPOINT_MAP = {
    "certificates": ("client-certificates", "peer-certificates"),
    "s3-parameters": ("s3-parameters",),
    "metrics-endpoint": ("metrics-endpoint",),
    "grafana-dashboard": ("grafana-dashboard",),
    "logging": ("logging",),
    "tracing": ("tracing",),
}
# 8.0 endpoint -> 8.4 endpoint, for client integrations moved DURING the downtime window
SWITCH_ENDPOINT_MAP = {"database": "database"}
# 8.0 endpoints with no 8.4 equivalent
LEGACY_ENDPOINTS = ("mysql", "mysql-root")
# ClusterSet endpoints: the 8.0 cluster must be standalone
ASYNC_ENDPOINTS = ("replication", "replication-offer")
# MySQL Router endpoints that are not mirrored onto the replacement 8.4 router
ROUTER_SKIP_ENDPOINTS = ("database", "backend-database", "juju-info", "ha")

# 8.0 config option -> 8.4 config option (None: not carried over)
CONFIG_MAP: dict[str, str | None] = {
    "profile": "profile",
    "profile-limit-memory": "profile-limit-memory",
    "plugin-audit-enabled": "plugin-audit-enabled",
    "plugin-audit-strategy": "plugin-audit-strategy",
    "binlog_retention_days": "binlog-retention-days",
    "logs_audit_policy": "logs-audit-policy",
    "logs_retention_period": "logs-retention-period",
    "experimental-max-connections": "max-connections",
    "cluster-name": None,
    "cluster-set-name": None,
    "mysql-interface-user": None,
    "mysql-interface-database": None,
    "mysql-root-interface-user": None,
    "mysql-root-interface-database": None,
}


def _track(channel: str | None) -> str:
    """'8.4/stable' -> '8.4'."""
    return (channel or "").split("/")[0]


def _letters(i: int) -> str:
    """0 -> a, 25 -> z, 26 -> ba: Juju app names can not end with a number."""
    out = ""
    while True:
        out = chr(97 + i % 26) + out
        i //= 26
        if not i:
            return out


class MigrationError(Exception):
    """Unrecoverable migration error."""


# Errors of the Juju CLI that are caused by the controller/API connection, not by the command
TRANSIENT_ERRORS = (
    "connection is shut down",
    "connection is shutdown",
    "cannot connect to api",
    "unable to connect to api",
    "api connection",
    "i/o timeout",
    "connection reset by peer",
    "connection refused",
    "broken pipe",
    "unexpected eof",
    "context deadline exceeded",
    "tls handshake timeout",
    "temporary failure in name resolution",
    "try again",
    "server is not ready",
    "upgrade in progress",
    "too many requests",
    "service unavailable",
    "bad gateway",
)
# Commands that change the model: on a retry, their effect may already have been applied
_IDEMPOTENT_ON_RETRY = {
    "deploy": "already exists",
    "integrate": "already exists",
    "remove-relation": "not found",
    "remove-application": "not found",
}


class ResilientJuju(jubilant.Juju):
    """jubilant.Juju retrying CLI calls that fail because of the controller connection.

    A controller under load, restarting or failing over makes the `juju` CLI fail with errors
    such as "connection is shut down" or hang; those calls are retried with a backoff.
    `juju ssh` (which runs MySQL Shell scripts that may change data) is only retried when the
    failure clearly happened before the remote command produced anything.
    """

    def __init__(self, *args: Any, retries: int = 8, cli_timeout: float = 300,
                 **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.retries = retries
        self.cli_timeout = cli_timeout

    @staticmethod
    def _transient(command: str, stdout: str, stderr: str) -> bool:
        text = stderr.lower()
        if not any(p in text for p in TRANSIENT_ERRORS):
            return False
        if command == "ssh":
            # the remote mysqlsh ran (and may have changed data): do not replay it
            return not stdout.strip() and "traceback" not in text and "mysqlsh" not in text
        return True

    def _cli(self, *args: str, include_model: bool = True, stdin: str | None = None,
             log: bool = True, timeout: float | None = None) -> tuple[str, str]:
        command = args[0] if args else ""
        # `juju ssh` runs the data copy, which can take hours: no CLI timeout for it
        if timeout is None and command != "ssh":
            timeout = self.cli_timeout
        delay = 5.0
        for attempt in range(1, self.retries + 1):
            try:
                return super()._cli(*args, include_model=include_model, stdin=stdin,
                                    log=log, timeout=timeout)
            except subprocess.TimeoutExpired:
                if attempt == self.retries:
                    raise MigrationError(
                        f"`juju {command}` did not complete in {timeout}s "
                        f"({self.retries} attempts)") from None
                logger.warning("`juju %s` timed out after %ss (attempt %d/%d), retrying",
                               command, timeout, attempt, self.retries)
            except jubilant.CLIError as e:
                if attempt > 1 and command in _IDEMPOTENT_ON_RETRY \
                        and _IDEMPOTENT_ON_RETRY[command] in e.stderr:
                    logger.info("`juju %s` already applied by a previous attempt", command)
                    return e.stdout, e.stderr
                if attempt == self.retries or not self._transient(command, e.stdout, e.stderr):
                    raise
                logger.warning("`juju %s` failed (attempt %d/%d), retrying in %.0fs: %s",
                               command, attempt, self.retries, delay,
                               e.stderr.strip().splitlines()[-1] if e.stderr.strip() else "")
            time.sleep(delay)
            delay = min(delay * 2, 60)
        raise AssertionError("unreachable")


@dataclass
class Relation:
    """An integration of the source application with another application."""

    endpoint: str
    remote_app: str
    remote_endpoint: str
    interface: str = ""


@dataclass
class State:
    """Persisted migration progress."""

    model: str
    source: str
    target: str
    completed: list[str] = field(default_factory=list)
    relations: list[dict] = field(default_factory=list)
    databases: list[str] = field(default_factory=list)
    precreate_apps: list[str] = field(default_factory=list)
    locked_accounts: list[list[str]] = field(default_factory=list)
    frozen_gtid_executed: str = ""
    switched: list[dict] = field(default_factory=list)
    routers: list[dict] = field(default_factory=list)
    router_switched: list[dict] = field(default_factory=list)
    target_deployed: bool = False
    transfer_started: bool = False

    @classmethod
    def load(cls, path: Path, model: str, source: str, target: str) -> State:
        if not path.exists():
            return cls(model=model, source=source, target=target)
        state = cls(**json.loads(path.read_text()))
        if (state.model, state.source, state.target) != (model, source, target):
            raise MigrationError(
                f"State file {path} belongs to a different migration "
                f"({state.model}: {state.source} -> {state.target})"
            )
        return state

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        tmp.replace(path)


# ---------------------------------------------------------------------------------------
# Remote MySQL Shell execution
# ---------------------------------------------------------------------------------------

# Prelude prepended to every MySQL Shell (Python mode) script run on a unit.
# Credentials travel through stdin only, never through the command line.
_MYSQLSH_PRELUDE = f"""
import json

def _result(obj):
    print({RESULT_MARKER!r} + json.dumps(obj, default=str))

def _open(conn):
    return shell.open_session(dict(conn, port=conn.get("port", 3306)))

def _rows(session, sql, args=None):
    res = session.run_sql(sql, args) if args else session.run_sql(sql)
    return [list(row) for row in res.fetch_all()]

def _uri(conn):
    return "{{user}}@{{host}}:{{port}}".format(port=conn.get("port", 3306), **conn)
"""


class Migration:
    """Orchestrates the 8.0 -> 8.4 migration."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.state_path = self._find_state_file(args)
        if args.command in ("rollback", "terraform-reconcile") and not self.state_path.exists():
            raise MigrationError(
                f"migration state file {self.state_path} not found: run this command from the "
                "directory where `migrate` was run, or pass --state-file")
        saved = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        # model, source and target default to the ones of an existing migration
        model_name = args.model or saved.get("model")
        self.source: str = args.source or saved.get("source") or DEFAULT_SOURCE
        self.target: str = args.target or saved.get("target") or f"{self.source}-new"
        if not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]*[a-z][a-z0-9]*)*", self.target):
            raise MigrationError(f"invalid Juju application name: {self.target}")
        self.juju = ResilientJuju(model=model_name, retries=args.cli_retries,
                                  cli_timeout=args.cli_timeout)
        self.juju.wait_timeout = args.timeout
        model_name = model_name or self.juju.show_model().short_name
        logger.info("migration state file: %s (model %s: %s -> %s)", self.state_path,
                    model_name, self.source, self.target)
        self.state = State.load(self.state_path, model_name, self.source, self.target)
        self._k8s: bool | None = None
        self._passwords: dict[tuple[str, str], str] = {}

    # ----------------------------------------------------------------- helpers

    @staticmethod
    def _find_state_file(args: argparse.Namespace) -> Path:
        """--state-file, else ./mysql-migration-<model>-<source>.json.

        Without --source (or without --model), the single matching state file of the current
        directory is used, so that later commands need no other argument than `migrate` had.
        """
        if args.state_file:
            return Path(args.state_file).expanduser().resolve()
        model = args.model or ResilientJuju(retries=args.cli_retries,
                                            cli_timeout=args.cli_timeout).show_model().short_name
        if args.source:
            return Path(f"mysql-migration-{model}-{args.source}.json").resolve()
        found = sorted(Path.cwd().glob(f"mysql-migration-{model}-*.json"))
        if len(found) > 1:
            raise MigrationError(f"several migration state files for model {model} in "
                                 f"{Path.cwd()}: {[f.name for f in found]}; pass --source or "
                                 "--state-file")
        return found[0].resolve() if found else \
            Path(f"mysql-migration-{model}-{DEFAULT_SOURCE}.json").resolve()

    @property
    def k8s(self) -> bool:
        if self._k8s is None:
            self._k8s = self.juju.show_model().type == "kubernetes"
        return self._k8s

    def _done(self, step: str) -> None:
        if step not in self.state.completed:
            self.state.completed.append(step)
        self.state.save(self.state_path)
        logger.info("step '%s' completed", step)

    def _leader(self, app: str) -> str:
        status = self.juju.status()
        for name, unit in status.apps[app].units.items():
            if unit.leader:
                return name
        raise MigrationError(f"No leader unit found for {app}")

    def _password(self, app: str, username: str) -> str:
        """System user password, read from the charm's app peer secret.

        `juju show-secret --reveal` is much faster than the `get-password` action, which can
        time out on a busy unit; the action is only used as a fallback.
        """
        key = (app, username)
        if key not in self._passwords:
            self._passwords[key] = (self._password_from_secret(app, username)
                                    or self._password_from_action(app, username))
        return self._passwords[key]

    def _password_from_secret(self, app: str, username: str) -> str | None:
        label = f"database-peers.{app}.app"
        field = SECRET_PASSWORD_FIELDS.get(username)
        if field is None:
            return None
        try:
            out = self.juju.cli("show-secret", "--reveal", label, "--format", "json")
        except jubilant.CLIError as e:
            logger.debug("show-secret %s failed: %s", label, e.stderr.strip())
            return None
        for secret in json.loads(out).values():
            content = secret.get("content", {})
            data = content.get("Data", content)
            if field in data:
                return data[field]
        logger.debug("secret %s has no %s field", label, field)
        return None

    def _password_from_action(self, app: str, username: str) -> str:
        logger.info("reading %s password of %s through the get-password action", username, app)
        task = self.juju.run(self._leader(app), "get-password", {"username": username},
                             wait=self.args.timeout)
        return task.results["password"]

    def _source_conn(self, host: str) -> dict[str, Any]:
        return {"host": host, "user": "serverconfig",
                "password": self._password(self.source, "serverconfig")}

    def _target_conn(self, host: str) -> dict[str, Any]:
        return {"host": host, "user": "charmed-operator",
                "password": self._password(self.target, "charmed-operator")}

    def mysqlsh(self, unit: str, script: str, timeout: float | None = None) -> Any:
        """Run a MySQL Shell python script on a unit and return what it passed to _result()."""
        mysqlsh_bin = "mysqlsh" if self.k8s else "charmed-mysql.mysqlsh"
        # mysqlsh can not read --file from a pipe; feed a single base64 exec() line on stdin
        command = f"{mysqlsh_bin} --no-wizard --py"
        ssh_args = ["ssh"]
        if self.k8s:
            ssh_args += ["--container", "mysql"]
        else:
            command = f"sudo {command}"
        ssh_args += [unit, command]
        try:
            payload = base64.b64encode((_MYSQLSH_PRELUDE + script).encode()).decode()
            stdin = f"exec(__import__('base64').b64decode('{payload}').decode())\n"
            output = self.juju.cli(*ssh_args, stdin=stdin)
        except jubilant.CLIError as e:
            raise MigrationError(
                f"mysqlsh on {unit} failed:\n{e.stdout}\n{e.stderr}"
            ) from e
        for line in reversed(output.splitlines()):
            if line.startswith(RESULT_MARKER):
                return json.loads(line[len(RESULT_MARKER):])
        raise MigrationError(f"mysqlsh on {unit} produced no result:\n{output}")

    def _wait_app(self, app: str, timeout: float | None = None) -> None:
        # The 8.4 charm runs `juju exec` periodically, so agents are never idle for long:
        # require the workload to be active for several consecutive polls instead.
        logger.info("waiting for %s to be active", app)
        self.juju.wait(
            lambda s: jubilant.all_active(s, app),
            error=lambda s: jubilant.any_error(s, app),
            delay=10,
            successes=6,
            timeout=timeout or self.args.timeout,
        )

    def _source_members(self) -> list[dict[str, str]]:
        script = f"""
s = _open({self._source_conn('127.0.0.1')!r})
_result([dict(host=r[0], port=r[1], role=r[2], state=r[3]) for r in _rows(s,
  "SELECT MEMBER_HOST, MEMBER_PORT, MEMBER_ROLE, MEMBER_STATE "
  "FROM performance_schema.replication_group_members")])
"""
        return self.mysqlsh(self._leader(self.source), script)

    def _primary_host(self, app: str) -> str:
        conn = (self._source_conn if app == self.source else self._target_conn)("127.0.0.1")
        script = f"""
s = _open({conn!r})
_result(_rows(s, "SELECT MEMBER_HOST FROM performance_schema.replication_group_members "
                 "WHERE MEMBER_ROLE='PRIMARY' AND MEMBER_STATE='ONLINE'"))
"""
        rows = self.mysqlsh(self._leader(app), script)
        if len(rows) != 1:
            raise MigrationError(f"Could not determine a single ONLINE primary for {app}: {rows}")
        return rows[0][0]

    @staticmethod
    def _is_system_user(user: str) -> bool:
        return user in SOURCE_SYSTEM_USERS or user.startswith(SOURCE_SYSTEM_USER_PREFIXES)

    def _app_relations(self, app: str) -> list[Relation]:
        """List non-peer integrations of an app, with the remote endpoint names."""
        status = self.juju.status()
        app_status = status.apps[app]
        if not app_status.units:
            raise MigrationError(f"{app} has no units")
        unit = next(iter(app_status.units))
        info = json.loads(self.juju.cli("show-unit", unit, "--format", "json"))[unit]
        # (endpoint, remote app) -> remote endpoint, from one unit's view of its relations
        remote_eps: dict[tuple[str, str], str] = {}
        for rel in info.get("relation-info", []):
            for remote_unit in rel.get("related-units") or {}:
                remote_app = remote_unit.rsplit("/", 1)[0]
                remote_eps[(rel["endpoint"], remote_app)] = rel["related-endpoint"]
        relations = []
        for endpoint, rels in app_status.relations.items():
            for r in rels:
                if r.related_app == app:  # peer relation
                    continue
                relations.append(Relation(endpoint, r.related_app,
                                          remote_eps.get((endpoint, r.related_app), ""),
                                          r.interface))
        return relations

    def _routers_to_replace(self, status: jubilant.Status, relations: list[Relation]) -> list[str]:
        if self.args.keep_routers:
            return []
        names = []
        for rel in relations:
            app = status.apps.get(rel.remote_app)
            if (rel.endpoint == "database" and app is not None
                    and app.charm_name.startswith("mysql-router")
                    and not app.charm_channel.startswith("8.4/")):
                names.append(rel.remote_app)
        return names

    def _replaced_routers(self) -> set[str]:
        return {r["old"] for r in self.state.routers}

    # -------------------------------------------------------------------- steps

    def preflight(self) -> None:
        status = self.juju.status()
        if self.source not in status.apps:
            raise MigrationError(f"Application {self.source} not found in model")
        app = status.apps[self.source]
        if not app.charm_channel.startswith("8.0/") and not self.args.force:
            raise MigrationError(
                f"{self.source} tracks {app.charm_channel}, expected an 8.0/* channel"
            )
        if not (jubilant.all_active(status, self.source)):
            raise MigrationError(f"{self.source} is not active: {app.app_status}")
        if self.target in status.apps and not self.state.target_deployed:
            raise MigrationError(
                f"Application {self.target} already exists; choose another --target"
            )

        relations = self._app_relations(self.source)
        problems: list[str] = []
        for rel in relations:
            if rel.endpoint in ASYNC_ENDPOINTS:
                problems.append(
                    f"{self.source}:{rel.endpoint} <-> {rel.remote_app}: async (ClusterSet) "
                    "replication must be removed before migrating"
                )
            elif rel.endpoint in LEGACY_ENDPOINTS and not self.args.drop_legacy_relations:
                problems.append(
                    f"{self.source}:{rel.endpoint} <-> {rel.remote_app}: legacy `mysql` "
                    "interface is not available in 8.4 (use --drop-legacy-relations to "
                    "leave it on the 8.0 app)"
                )
            elif (rel.endpoint not in PREPARE_ENDPOINT_MAP
                  and rel.endpoint not in SWITCH_ENDPOINT_MAP
                  and rel.endpoint not in LEGACY_ENDPOINTS):
                problems.append(f"{self.source}:{rel.endpoint}: unknown endpoint")
            elif rel.endpoint in SWITCH_ENDPOINT_MAP and not rel.remote_endpoint:
                problems.append(f"{self.source}:{rel.endpoint} <-> {rel.remote_app}: "
                                "could not resolve remote endpoint")

        offers = [name for name, o in status.offers.items() if o.app == self.source]
        if offers and not self.args.ignore_offers:
            problems.append(
                f"{self.source} is offered ({', '.join(offers)}); cross-model consumers must "
                "be re-pointed manually (use --ignore-offers to continue)"
            )

        members = self._source_members()
        if len(members) == 0 or any(m["state"] != "ONLINE" for m in members):
            problems.append(f"not all cluster members are ONLINE: {members}")

        # mysqlsh/charm compatibility checks on source data
        script = f"""
s = _open({self._source_conn('127.0.0.1')!r})
excl = {list(SYSTEM_SCHEMAS)!r}
ph = ",".join(["?"] * len(excl))
dbs = [r[0] for r in _rows(s, "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
                              "WHERE SCHEMA_NAME NOT IN (" + ph + ")", excl)]
native = _rows(s, "SELECT user, host FROM mysql.user WHERE plugin='mysql_native_password'")
engines = _rows(s, "SELECT TABLE_SCHEMA, TABLE_NAME, ENGINE FROM information_schema.TABLES "
                   "WHERE TABLE_TYPE='BASE TABLE' AND ENGINE <> 'InnoDB' AND TABLE_SCHEMA NOT IN (" + ph + ")", excl)
definers = _rows(s, "SELECT DISTINCT DEFINER FROM ("
  "SELECT DEFINER FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA NOT IN (" + ph + ") UNION "
  "SELECT DEFINER FROM information_schema.VIEWS WHERE TABLE_SCHEMA NOT IN (" + ph + ") UNION "
  "SELECT DEFINER FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA NOT IN (" + ph + ") UNION "
  "SELECT DEFINER FROM information_schema.EVENTS WHERE EVENT_SCHEMA NOT IN (" + ph + ")) d", excl * 4)
size = _rows(s, "SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA NOT IN (" + ph + ")", excl)[0][0]
_result(dict(databases=dbs, native=native, engines=engines, size=int(size),
             definers=[r[0] for r in definers]))
"""
        info = self.mysqlsh(self._leader(self.source), script)
        if info["engines"]:
            problems.append(f"non-InnoDB tables are not supported by Group Replication: "
                            f"{info['engines']}")
        if self.args.copy_users:
            native = [u for u in info["native"] if not self._is_system_user(u[0])]
            if native:
                problems.append(
                    f"accounts using mysql_native_password cannot be copied to 8.4 "
                    f"(plugin disabled by default): {native}"
                )

        logger.info("source cluster members: %s", members)
        logger.info("user databases (%d): %s", len(info["databases"]), info["databases"])
        logger.info("approximate data size: %.1f MiB", info["size"] / 2**20)
        if info["definers"]:
            logger.info("stored objects definers: %s (%s)", info["definers"],
                        "kept" if self.args.keep_definers else "replaced by the 8.4 operator "
                        "account, views/routines become SQL SECURITY INVOKER")
        for rel in relations:
            if rel.endpoint in SWITCH_ENDPOINT_MAP:
                plan = "switch during downtime"
            elif rel.endpoint in PREPARE_ENDPOINT_MAP:
                plan = "integrate before downtime"
            else:
                plan = "left on 8.0 app"
            logger.info("relation %s:%s <-> %s:%s -> %s", self.source, rel.endpoint,
                        rel.remote_app, rel.remote_endpoint or "?", plan)
        routers = []
        for name in self._routers_to_replace(status, relations):
            app = status.apps[name]
            in_place = self.args.reuse_router_names
            new = name if in_place else f"{name}-new"
            router_rels = self._app_relations(name)
            for r in router_rels:
                if r.endpoint == "database" and not r.remote_endpoint:
                    problems.append(f"{name}:database <-> {r.remote_app}: could not resolve "
                                    "remote endpoint")
            routers.append(dict(
                old=name, new=new, in_place=in_place, charm=app.charm_name,
                units=len(app.units), subordinate=bool(app.subordinate_to),
                relations=[asdict(r) for r in router_rels],
                # to redeploy the 8.0 router on rollback, when replaced in place
                old_channel=app.charm_channel, old_revision=app.charm_rev,
                old_base=f"{app.base.name}@{app.base.channel}" if app.base else None,
            ))
            clients = [r.remote_app for r in router_rels if r.endpoint == "database"]
            if in_place:
                logger.info("router %s (%s) will be removed and redeployed with the same name "
                            "from %s during the downtime window; clients: %s",
                            name, app.charm_channel, self.args.router_channel, clients)
            else:
                logger.info("router %s (%s) will be replaced by %s (%s); clients moved: %s",
                            name, app.charm_channel, new, self.args.router_channel, clients)
        if self.args.keep_routers:
            for rel in relations:
                app = status.apps.get(rel.remote_app)
                if app and app.charm_name.startswith("mysql-router"):
                    logger.warning("%s is MySQL Router from %s, which can not use the 8.4 "
                                   "charm (--keep-routers)", rel.remote_app, app.charm_channel)
        for rel in relations:
            if rel.endpoint == "s3-parameters":
                logger.warning(
                    "8.0 backups can not be restored by the 8.4 charm; consider pointing "
                    "%s to a different bucket/path for the 8.4 application", rel.remote_app)

        if problems:
            for p in problems:
                logger.error("preflight: %s", p)
            raise MigrationError("preflight failed")

        if "freeze" not in self.state.completed:
            self.state.relations = [asdict(r) for r in relations]
            if (info["databases"] != self.state.databases or routers != self.state.routers
                    or [asdict(r) for r in relations] != self.state.relations) \
                    and "prepare" in self.state.completed:
                logger.info("integrations, databases or routers changed since 'prepare'; "
                            "it will run again")
                self.state.completed.remove("prepare")
            self.state.databases = info["databases"]
            self.state.routers = routers
        self._done("preflight")

    def deploy(self) -> None:
        status = self.juju.status()
        if self.target in status.apps:
            logger.info("%s already deployed", self.target)
        else:
            src = status.apps[self.source]
            config_json = json.loads(self.juju.cli("config", self.source, "--format", "json"))
            config: dict[str, Any] = {}
            for key, meta in config_json.get("settings", {}).items():
                if meta.get("source") != "user":
                    continue
                new_key = CONFIG_MAP.get(key, key)
                if new_key is None:
                    logger.info("not carrying over config %s", key)
                    continue
                config[new_key] = meta["value"]
            config.update(dict(kv.split("=", 1) for kv in self.args.config))
            logger.info("deploying %s (%s, %s) with config %s", self.target,
                        src.charm_name, self.args.channel, config)
            self._deploy(
                src.charm_name,
                self.target,
                channel=self.args.channel,
                revision=self.args.revision,
                num_units=self.args.units or len(src.units),
                config=config,
                constraints=dict(c.split("=", 1) for c in self.args.constraints) or None,
                storage=dict(s.split("=", 1) for s in self.args.storage) or None,
                base=self.args.base,
                trust=True,
            )
            self.state.target_deployed = True
            self.state.save(self.state_path)
        self._wait_app(self.target)
        self._done("deploy")

    def prepare(self) -> None:
        # 1. non-client integrations, to have TLS/S3/COS ready before the downtime window
        for rel in map(lambda r: Relation(**r), self.state.relations):
            remote = f"{rel.remote_app}:{rel.remote_endpoint}" if rel.remote_endpoint \
                else rel.remote_app
            for new_ep in PREPARE_ENDPOINT_MAP.get(rel.endpoint, ()):
                self._integrate(f"{self.target}:{new_ep}", remote)
        self._wait_app(self.target)
        self._prepare_routers()

        # 2. pre-create every user database through the 8.4 charm, so that the charm-managed
        #    roles (charmed_read / charmed_dml / charmed_dba_<db>) are granted on it. The 8.4
        #    charm skips this when a requested database already exists.
        if self.args.skip_precreate or not self.state.databases:
            self._done("prepare")
            return
        existing = set(self._target_databases())
        status = self.juju.status()
        todo = []
        for i, db in enumerate(self.state.databases):
            if db in existing:
                continue
            app = f"{self.target}-precreate-{_letters(i)}"
            if app not in status.apps:
                logger.info("pre-creating database %s through %s", db, app)
                self._deploy("data-integrator", app, channel=self.args.data_integrator_channel,
                                 config={"database-name": db})
            if app not in self.state.precreate_apps:
                self.state.precreate_apps.append(app)
            todo.append(app)
        self.state.save(self.state_path)
        for app in todo:
            self.juju.wait(lambda s, app=app: app in s.apps, timeout=self.args.timeout)
            self._integrate(f"{self.target}:database", app)
        if todo:
            self.juju.wait(lambda s: all(jubilant.all_active(s, a) for a in todo),
                           error=lambda s: any(jubilant.any_error(s, a) for a in todo),
                           delay=5, timeout=self.args.timeout)
        missing = set(self.state.databases) - set(self._target_databases())
        if missing:
            raise MigrationError(f"target is missing pre-created databases: {missing}")
        self._remove_precreate_apps()
        self._done("prepare")

    def _deploy_router(self, router: dict, name: str, backend: str, channel: str,
                       revision: int | None = None, base: str | None = None) -> None:
        """Deploy a router app (if missing), attach it to `backend`, mirror its integrations."""
        if name not in self.juju.status().apps:
            logger.info("deploying %s (%s, %s)", name, router["charm"], channel)
            self._deploy(
                router["charm"], name, channel=channel, revision=revision, base=base,
                trust=True, num_units=1 if router["subordinate"] else router["units"],
            )
        self._integrate(f"{name}:backend-database", f"{backend}:database")
        for rel in map(lambda r: Relation(**r), router["relations"]):
            if rel.endpoint in ROUTER_SKIP_ENDPOINTS:
                if rel.endpoint not in ("database", "backend-database"):
                    logger.warning("not mirroring %s:%s <-> %s; do it manually",
                                   router["old"], rel.endpoint, rel.remote_app)
                continue
            try:
                self._integrate(f"{name}:{rel.endpoint}",
                                f"{rel.remote_app}:{rel.remote_endpoint}"
                                if rel.remote_endpoint else rel.remote_app)
            except jubilant.CLIError as e:
                logger.warning("could not integrate %s:%s <-> %s: %s", name, rel.endpoint,
                               rel.remote_app, e.stderr.strip())

    def _router_clients(self, router: dict) -> list[Relation]:
        return [r for r in map(lambda r: Relation(**r), router["relations"])
                if r.endpoint == "database"]

    def _prepare_routers(self) -> None:
        """Deploy an 8.4 MySQL Router next to each 8.0 one, connected to the 8.4 cluster.

        Routers replaced in place (--reuse-router-names) can only be deployed once the 8.0
        app is removed, during the `switch` step.
        """
        side_by_side = [r for r in self.state.routers if not r.get("in_place")]
        for router in side_by_side:
            self._deploy_router(router, router["new"], self.target, self.args.router_channel)
        if side_by_side:
            self._wait_app(self.target)
            news = [r["new"] for r in side_by_side]
            self.juju.wait(lambda s: all(n in s.apps for n in news)
                           and all(jubilant.all_agents_idle(s, n) for n in news),
                           error=lambda s: any(jubilant.any_error(s, n) for n in news),
                           delay=5, timeout=self.args.timeout)

    def _remove_app(self, app: str, skip_errors: bool = False) -> None:
        """Remove an application and wait until it is gone."""
        if app in self.juju.status().apps:
            logger.info("removing application %s", app)
            self.juju.remove_application(app, destroy_storage=True)

        def gone(s: jubilant.Status) -> bool:
            if skip_errors:
                self._skip_failed_hooks(s, {app})
            return app not in s.apps

        self.juju.wait(gone, delay=5, timeout=self.args.timeout)

    def _replace_router_in_place(self, router: dict, backend: str, channel: str,
                                 old_backend: str, revision: int | None = None,
                                 base: str | None = None) -> None:
        """Replace a router app by one deployed with the same name (resumable).

        The current app is detached from `old_backend` first (hooks needing the backend would
        fail otherwise), removed, then redeployed from `channel`, attached to `backend`, and
        integrated with the same applications as before.
        """
        name = router["old"]
        app = self.juju.status().apps.get(name)
        if app is not None and _track(app.charm_channel) != _track(channel):
            self._remove_relations([(f"{name}:backend-database", old_backend, "database")],
                                   skip_errors={name})
            # the old router units are discarded: skip hooks failing while tearing down
            self._remove_app(name, skip_errors=True)
        self._deploy_router(router, name, backend, channel, revision=revision, base=base)
        for rel in self._router_clients(router):
            self._integrate(f"{name}:database", f"{rel.remote_app}:{rel.remote_endpoint}")

    def _remove_precreate_apps(self, wait_target: bool = True) -> None:
        status = self.juju.status()
        for app in self.state.precreate_apps:
            if app in status.apps:
                logger.info("removing %s", app)
                self.juju.remove_application(app, destroy_storage=True)
        self.juju.wait(lambda s: not any(a in s.apps for a in self.state.precreate_apps),
                       delay=5, timeout=self.args.timeout)
        if wait_target:
            self._wait_app(self.target)

    def _target_databases(self) -> list[str]:
        script = f"""
s = _open({self._target_conn('127.0.0.1')!r})
_result([r[0] for r in _rows(s, "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA")])
"""
        return self.mysqlsh(self._leader(self.target), script)

    def _deploy(self, *args: Any, **kwargs: Any) -> None:
        """juju deploy, retried on transient (e.g. Charmhub network) errors."""
        for attempt in range(1, 4):
            try:
                self.juju.deploy(*args, **kwargs)
                return
            except jubilant.CLIError as e:
                if attempt > 1 and "already exists" in e.stderr:
                    return  # a previous attempt went through
                if "already exists" in e.stderr or attempt == 3:
                    raise
                logger.warning("deploy failed (attempt %d/3), retrying: %s", attempt,
                               e.stderr.strip())
                time.sleep(15 * attempt)

    def _integrate(self, a: str, b: str) -> None:
        try:
            self.juju.integrate(a, b)
            logger.info("integrated %s <-> %s", a, b)
        except jubilant.CLIError as e:
            if "already exists" in e.stderr:
                logger.info("%s <-> %s already integrated", a, b)
            else:
                raise

    def freeze(self) -> None:
        """Disable every write path into the 8.0 cluster.

        1. lock every non-system account (ALTER USER is replicated through the group, and
           survives restarts and primary failovers, unlike the global variables below)
        2. kill all sessions of those accounts
        3. offline_mode=ON on all members (drops any other non-privileged session)
        4. super_read_only=ON on the primary (rejects writes even from privileged accounts)
        5. check that GTID_EXECUTED stops moving
        """
        members = self._source_members()
        if any(m["state"] != "ONLINE" for m in members):
            raise MigrationError(f"not all source members are ONLINE: {members}")
        primary = [m["host"] for m in members if m["role"] == "PRIMARY"]
        if len(primary) != 1:
            raise MigrationError(f"expected one primary: {members}")
        hosts = [m["host"] for m in members]
        conn = self._source_conn(primary[0])
        member_conns = [self._source_conn(h) for h in hosts]
        # record the accounts to lock BEFORE locking them, so that an interrupted freeze can
        # still be rolled back (a re-run would not see them as unlocked any more)
        script = f"""
p = _open({conn!r})
_result([[u, h] for u, h in _rows(p, "SELECT user, host FROM mysql.user WHERE account_locked='N'")])
"""
        for account in self.mysqlsh(self._leader(self.source), script):
            if not self._is_system_user(account[0]) and account not in self.state.locked_accounts:
                self.state.locked_accounts.append(account)
        self.state.save(self.state_path)
        script = f"""
import time
p = _open({conn!r})
locked = {self.state.locked_accounts!r}
if _rows(p, "SELECT @@GLOBAL.super_read_only")[0][0] == 0:
    for u, h in locked:
        if _rows(p, "SELECT COUNT(*) FROM mysql.user WHERE user=? AND host=? AND account_locked='N'", [u, h])[0][0]:
            p.run_sql("ALTER USER ?@? ACCOUNT LOCK", [u, h])
locked_names = sorted(set(u for u, _ in locked))
killed = 0
for c in {member_conns!r}:
    m = _open(c)
    m.run_sql("SET GLOBAL offline_mode=ON")
    if locked_names:
        ph = ",".join(["?"] * len(locked_names))
        for (pid,) in _rows(m, "SELECT ID FROM information_schema.PROCESSLIST WHERE USER IN (" + ph + ")", locked_names):
            try:
                m.run_sql("KILL " + str(int(pid))); killed += 1
            except Exception as e:  # session may have ended meanwhile
                print("KILL", pid, "failed:", e)
    m.close()
p.run_sql("SET GLOBAL super_read_only=ON")
g1 = _rows(p, "SELECT @@GLOBAL.gtid_executed")[0][0]
time.sleep({self.args.quiesce_seconds})
g2 = _rows(p, "SELECT @@GLOBAL.gtid_executed")[0][0]
ro = []
for c in {member_conns!r}:
    m = _open(c)
    ro.append(_rows(m, "SELECT @@hostname, @@GLOBAL.super_read_only, @@GLOBAL.offline_mode")[0])
    m.close()
_result(dict(locked=locked, killed=killed, gtid_before=g1, gtid_after=g2, ro=ro))
"""
        res = self.mysqlsh(self._leader(self.source), script)
        logger.info("locked %d accounts, killed %d sessions", len(res["locked"]), res["killed"])
        for host, sro, off in res["ro"]:
            logger.info("member %s: super_read_only=%s offline_mode=%s", host, sro, off)
            if not (sro and off):
                raise MigrationError(f"member {host} is not read-only/offline")
        if res["gtid_before"] != res["gtid_after"]:
            raise MigrationError(
                "GTID_EXECUTED still moving after freeze: "
                f"{res['gtid_before']} -> {res['gtid_after']}"
            )
        self.state.frozen_gtid_executed = res["gtid_after"]
        logger.info("writes disabled; frozen at GTID set %s", res["gtid_after"])
        self._done("freeze")

    def _assert_frozen(self) -> None:
        """Re-check the source is still frozen (primary may have failed over)."""
        primary = self._primary_host(self.source)
        script = f"""
p = _open({self._source_conn(primary)!r})
_result(_rows(p, "SELECT @@GLOBAL.super_read_only, @@GLOBAL.gtid_executed")[0])
"""
        sro, gtid = self.mysqlsh(self._leader(self.source), script)
        if gtid != self.state.frozen_gtid_executed:
            raise MigrationError(
                f"source GTID_EXECUTED changed since freeze ({gtid}); re-run `rollback` then "
                "`migrate`, or re-run freeze"
            )
        if not sro:
            logger.warning("source primary %s is writable again (failover?); re-freezing",
                           primary)
            self.state.completed.remove("freeze")
            self.freeze()

    def transfer(self) -> None:
        if self.state.transfer_started:
            raise MigrationError(
                "a previous transfer did not complete: the target holds partial data. Run "
                "`rollback`, remove the target application(s) and migrate again"
            )
        self._assert_frozen()
        src_primary = self._primary_host(self.source)
        tgt_primary = self._primary_host(self.target)
        options: dict[str, Any] = {
            "threads": self.args.threads,
            "excludeSchemas": list(SYSTEM_SCHEMAS),
            "users": self.args.copy_users,
            # the source is frozen (super_read_only) so no locking is required for consistency
            "consistent": True,
            "ignoreExistingObjects": not self.args.skip_precreate,
            "showProgress": False,
        }
        if self.args.copy_users:
            options["excludeUsers"] = []
        if not self.args.keep_definers:
            # DEFINERs are 8.0 charm/relation accounts that do not exist on 8.4 (relation
            # accounts are recreated with new names): reset them to the loading account and
            # switch views/routines to SQL SECURITY INVOKER
            options["compatibility"] = ["strip_definers"]
        src = self._source_conn(src_primary)
        tgt = self._target_conn(tgt_primary)
        # copy_instance runs on a target unit (MySQL Shell 8.4) reading from the source primary
        script = f"""
src = {src!r}
tgt = {tgt!r}
opts = {options!r}
if opts.get("users"):
    s = _open(src)
    prefixes = tuple({list(SOURCE_SYSTEM_USER_PREFIXES + SOURCE_CHARM_ACCOUNT_PREFIXES)!r})
    names = {list(SOURCE_SYSTEM_USERS + SOURCE_CHARM_ACCOUNTS)!r}
    for u, h in _rows(s, "SELECT user, host FROM mysql.user"):
        if u in names or u.startswith(prefixes):
            opts["excludeUsers"].append("'" + u + "'@'" + h + "'")
    s.close()
t = _open(tgt)
local_infile = _rows(t, "SELECT @@GLOBAL.local_infile")[0][0]
t.run_sql("SET GLOBAL local_infile=ON")
try:
    shell.connect(dict(src, port=3306))
    util.copy_instance(dict(tgt, port=3306), opts)
finally:
    t.run_sql("SET GLOBAL local_infile=?", [local_infile])
# copied accounts carry the lock set by the freeze: unlock them on the target
unlocked = []
for u, h in {self.state.locked_accounts!r}:
    if _rows(t, "SELECT COUNT(*) FROM mysql.user WHERE user=? AND host=?", [u, h])[0][0]:
        t.run_sql("ALTER USER ?@? ACCOUNT UNLOCK", [u, h])
        unlocked.append([u, h])
_result(unlocked)
"""
        logger.info("copying data %s -> %s (%d threads) ...", src_primary, tgt_primary,
                    self.args.threads)
        start = time.monotonic()
        self.state.transfer_started = True
        self.state.save(self.state_path)
        unlocked = self.mysqlsh(self._leader(self.target), script)
        logger.info("data copied in %.0fs", time.monotonic() - start)
        if unlocked:
            logger.info("unlocked copied accounts on target: %s", unlocked)
        self._done("transfer")

    def verify(self) -> None:
        src_primary = self._primary_host(self.source)
        tgt_primary = self._primary_host(self.target)

        def snapshot(conn: dict, app: str) -> dict:
            script = f"""
s = _open({conn!r})
excl = {list(SYSTEM_SCHEMAS)!r}
ph = ",".join(["?"] * len(excl))
out = {{}}
tables = _rows(s, "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.TABLES "
                  "WHERE TABLE_TYPE='BASE TABLE' AND TABLE_SCHEMA NOT IN (" + ph + ")", excl)
for db, tb in tables:
    q = "`" + db.replace("`", "``") + "`.`" + tb.replace("`", "``") + "`"
    cnt = _rows(s, "SELECT COUNT(*) FROM " + q)[0][0]
    chk = _rows(s, "CHECKSUM TABLE " + q)[0][1] if {self.args.checksum!r} else None
    out[db + "." + tb] = [cnt, chk]
for kind, sql in (("view", "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.VIEWS"),
                  ("routine", "SELECT ROUTINE_SCHEMA, ROUTINE_NAME FROM information_schema.ROUTINES"),
                  ("trigger", "SELECT TRIGGER_SCHEMA, TRIGGER_NAME FROM information_schema.TRIGGERS"),
                  ("event", "SELECT EVENT_SCHEMA, EVENT_NAME FROM information_schema.EVENTS")):
    for db, name in _rows(s, sql + " WHERE 1=1"):
        if db not in excl:
            out[kind + ":" + db + "." + name] = [1, None]
_result(out)
"""
            return self.mysqlsh(self._leader(app), script)

        src = snapshot(self._source_conn(src_primary), self.source)
        tgt = snapshot(self._target_conn(tgt_primary), self.target)
        errors = []
        for obj, (cnt, chk) in sorted(src.items()):
            if obj not in tgt:
                errors.append(f"{obj}: missing on target")
            elif tgt[obj][0] != cnt:
                errors.append(f"{obj}: {cnt} rows on source, {tgt[obj][0]} on target")
            elif chk is not None and tgt[obj][1] != chk:
                errors.append(f"{obj}: checksum mismatch ({chk} != {tgt[obj][1]})")
        logger.info("verified %d objects, %d rows", len(src), sum(v[0] for v in src.values()))
        if errors:
            for e in errors:
                logger.error("verify: %s", e)
            raise MigrationError("verification failed")
        self._done("verify")

    def _has_relation(self, status: jubilant.Status, app: str, endpoint: str,
                      remote_app: str) -> bool:
        return app in status.apps and any(
            r.related_app == remote_app for r in status.apps[app].relations.get(endpoint, [])
        )

    def _skip_failed_hooks(self, status: jubilant.Status, apps: set[str]) -> None:
        """Skip failed hooks on units of discarded apps (8.0 routers detached from 8.0)."""
        for app in apps:
            for name, unit in getattr(status.apps.get(app), "units", {}).items():
                if unit.workload_status.current == "error":
                    logger.warning("skipping failed hook on %s (%s)", name,
                                   unit.workload_status.message)
                    try:
                        self.juju.cli("resolve", "--no-retry", name)
                    except jubilant.CLIError as e:
                        logger.debug("resolve %s: %s", name, e.stderr)

    def _remove_relations(self, rels: list[tuple[str, str, str]],
                          skip_errors: set[str] = frozenset()) -> None:
        """Remove integrations (app:endpoint, remote_app, remote_ep) and wait until gone."""
        status = self.juju.status()
        for local, remote_app, remote_ep in rels:
            if self._has_relation(status, *local.split(":"), remote_app):
                logger.info("removing %s <-> %s:%s", local, remote_app, remote_ep)
                self.juju.remove_relation(local, f"{remote_app}:{remote_ep}")

        def gone(s: jubilant.Status) -> bool:
            self._skip_failed_hooks(s, skip_errors)
            return not any(self._has_relation(s, *local.split(":"), remote_app)
                           for local, remote_app, _ in rels)

        self.juju.wait(gone, delay=5, timeout=self.args.timeout)

    def _move(self, moves: list[tuple[str, str, str, str]],
              skip_errors: set[str] = frozenset()) -> None:
        """Move integrations: (old_app:endpoint, new_app:endpoint, remote_app, remote_ep)."""
        self._remove_relations([(old, ra, re_) for old, _, ra, re_ in moves], skip_errors)
        for _, new, remote_app, remote_ep in moves:
            self._integrate(new, f"{remote_app}:{remote_ep}")

    def _settle(self, apps: list[str], clients: list[str]) -> None:
        """Wait for apps to be active, for a while, and report clients that are not."""
        apps = [a for a in apps if a in self.juju.status().apps]
        logger.info("waiting for %s to settle", ", ".join(apps))
        blocked_since: dict[str, float] = {}

        def failed(s: jubilant.Status) -> bool:
            # blocked is often transient right after an integration; fail if it persists
            now = time.monotonic()
            for a in apps:
                if jubilant.any_blocked(s, a):
                    blocked_since.setdefault(a, now)
                else:
                    blocked_since.pop(a, None)
            return any(jubilant.any_error(s, a) for a in apps) or any(
                now - t > 180 for t in blocked_since.values())

        self.juju.wait(
            lambda s: all(jubilant.all_active(s, a) for a in apps),
            error=failed, delay=10, successes=6, timeout=self.args.timeout,
        )
        status = self.juju.status()
        for client in clients:
            app = status.apps.get(client)
            if app is None:
                continue
            for name, unit in app.units.items():
                if unit.workload_status.current != "active":
                    logger.warning("client unit %s is %s: %s", name,
                                   unit.workload_status.current, unit.workload_status.message)

    def switch(self) -> None:
        self._assert_frozen()
        routers = self._replaced_routers()
        clients = [Relation(**r) for r in self.state.relations
                   if r["endpoint"] in SWITCH_ENDPOINT_MAP]
        moves = []
        for rel in clients:
            if rel.remote_app in routers:
                continue  # replaced router: its clients are moved instead
            moves.append((f"{self.source}:{rel.endpoint}",
                          f"{self.target}:{SWITCH_ENDPOINT_MAP[rel.endpoint]}",
                          rel.remote_app, rel.remote_endpoint))
            if asdict(rel) not in self.state.switched:
                self.state.switched.append(asdict(rel))
        side_by_side = [r for r in self.state.routers if not r.get("in_place")]
        in_place = [r for r in self.state.routers if r.get("in_place")]
        for router in side_by_side:
            for rel in self._router_clients(router):
                moves.append((f"{router['old']}:database", f"{router['new']}:database",
                              rel.remote_app, rel.remote_endpoint))
                entry = dict(old=router["old"], new=router["new"],
                             remote_app=rel.remote_app, remote_endpoint=rel.remote_endpoint)
                if entry not in self.state.router_switched:
                    self.state.router_switched.append(entry)
        self.state.save(self.state_path)
        # Detach the 8.0 routers from the frozen 8.0 cluster first: their accounts are locked,
        # so any hook that needs the backend (e.g. cleaning up a departing client) would fail.
        old_routers = {r["old"] for r in side_by_side}
        self._remove_relations(
            [(f"{r['old']}:backend-database", self.source, "database") for r in side_by_side],
            skip_errors=old_routers,
        )
        self._move(moves, skip_errors=old_routers)
        for router in in_place:
            self._replace_router_in_place(router, self.target, self.args.router_channel,
                                          old_backend=self.source)
        self._settle([self.target, *[r["new"] for r in self.state.routers]],
                     [m[2] for m in moves]
                     + [c.remote_app for r in in_place for c in self._router_clients(r)])
        self._done("switch")

    # ----------------------------------------------------------------- commands

    def migrate(self) -> None:
        until = self.args.until or STEPS[-1]
        for step in STEPS[: STEPS.index(until) + 1]:
            if step in self.state.completed and step != "preflight":
                logger.info("step '%s' already done, skipping", step)
                continue
            if step == "freeze" and not self.args.yes:
                answer = input(
                    f"About to disable ALL writes on {self.source} (downtime starts). "
                    "Continue? [y/N] "
                )
                if answer.strip().lower() not in ("y", "yes"):
                    raise MigrationError("aborted by user")
            logger.info("==== step: %s", step)
            getattr(self, step)()
        if until == STEPS[-1]:
            # routers replaced in place (--reuse-router-names) no longer exist in their 8.0 form
            kept = [self.source] + sorted(r["old"] for r in self.state.routers
                                          if not r.get("in_place"))
            logger.info("migration complete: clients now use %s. Kept for rollback: %s; "
                        "remove once satisfied", self.target, ", ".join(kept))

    def rollback(self) -> None:
        """Re-open the 8.0 cluster and move client integrations back to it."""
        status = self.juju.status()
        for rel in map(lambda r: Relation(**r), self.state.switched):
            if self._has_relation(status, self.target, rel.endpoint, rel.remote_app):
                logger.info("removing %s:%s <-> %s", self.target, rel.endpoint, rel.remote_app)
                self.juju.remove_relation(f"{self.target}:{SWITCH_ENDPOINT_MAP[rel.endpoint]}",
                                          f"{rel.remote_app}:{rel.remote_endpoint}")
        self.juju.wait(
            lambda s: not any(self._has_relation(s, self.target, c["endpoint"], c["remote_app"])
                              for c in self.state.switched),
            delay=5, timeout=self.args.timeout,
        )

        members = self._source_members()
        primary = [m["host"] for m in members if m["role"] == "PRIMARY"]
        if len(primary) != 1:
            raise MigrationError(f"expected one primary: {members}")
        # offline_mode is not persisted: members that are not ONLINE come back without it
        member_conns = [self._source_conn(m["host"]) for m in members if m["state"] == "ONLINE"]
        script = f"""
p = _open({self._source_conn(primary[0])!r})
# super_read_only=ON implicitly enabled read_only, which is not reverted by disabling it
p.run_sql("SET GLOBAL super_read_only=OFF")
p.run_sql("SET GLOBAL read_only=OFF")
for u, h in {self.state.locked_accounts!r}:
    if _rows(p, "SELECT COUNT(*) FROM mysql.user WHERE user=? AND host=?", [u, h])[0][0]:
        p.run_sql("ALTER USER ?@? ACCOUNT UNLOCK", [u, h])
for c in {member_conns!r}:
    m = _open(c)
    m.run_sql("SET GLOBAL offline_mode=OFF")
    m.close()
_result("ok")
"""
        self.mysqlsh(self._leader(self.source), script)
        check = f"""
p = _open({self._source_conn(primary[0])!r})
_result(_rows(p, "SELECT @@GLOBAL.read_only, @@GLOBAL.super_read_only, @@GLOBAL.offline_mode")[0])
"""
        if any(self.mysqlsh(self._leader(self.source), check)):
            raise MigrationError(f"{self.source} primary {primary[0]} is still read-only/offline")
        logger.info("%s re-opened for writes (%d accounts unlocked)", self.source,
                    len(self.state.locked_accounts))
        for rel in map(lambda r: Relation(**r), self.state.switched):
            self._integrate(f"{self.source}:{rel.endpoint}",
                            f"{rel.remote_app}:{rel.remote_endpoint}")
        for router in self.state.routers:
            if not router.get("in_place") and router["old"] in status.apps:
                self._integrate(f"{router['old']}:backend-database", f"{self.source}:database")
        self._move([(f"{r['new']}:database", f"{r['old']}:database",
                     r["remote_app"], r["remote_endpoint"]) for r in self.state.router_switched])
        for router in self.state.routers:
            app = status.apps.get(router["old"])
            if router.get("in_place") and (
                    app is None or _track(app.charm_channel) != _track(router["old_channel"])):
                logger.info("redeploying 8.0 router %s (%s, revision %s)", router["old"],
                            router["old_channel"], router["old_revision"])
                self._replace_router_in_place(
                    router, self.source, router["old_channel"], old_backend=self.target,
                    revision=router["old_revision"], base=router["old_base"])
        self._settle([self.source, *self._replaced_routers()],
                     [r["remote_app"] for r in self.state.router_switched]
                     + [c.remote_app for r in self.state.routers if r.get("in_place")
                        for c in self._router_clients(r)])
        self._remove_precreate_apps(wait_target=False)
        # the target holds partial data: a new migration must start from a fresh target
        self.state.completed = []
        self.state.precreate_apps = []
        self.state.target_deployed = False
        self.state.transfer_started = False
        self.state.locked_accounts = []
        self.state.switched = []
        self.state.router_switched = []
        self.state.frozen_gtid_executed = ""
        self.state.save(self.state_path)
        logger.warning(
            "rollback complete. %s holds a (partial) copy of the data: remove it, and the new "
            "routers (%s), with `juju remove-application <app> --destroy-storage` before "
            "migrating again",
            self.target,
            [r["new"] for r in self.state.routers if not r.get("in_place")] or "none",
        )


# ---------------------------------------------------------------------------------------
# Terraform reconciliation
# ---------------------------------------------------------------------------------------

OVERRIDE_BASENAME = "mysql_8_4_migration_override.tf"
TFVARS_BASENAME = "mysql_8_4_migration.auto.tfvars.json"
IMPORTS_BASENAME = "mysql_8_4_migration_imports.tf"
PLAN_BASENAME = "mysql_8_4_migration.tfplan"


def _strip_hcl_comments(text: str) -> str:
    return re.sub(r"(?m)^\s*(#|//).*$", "", text)


def _hcl_block_body(text: str, header_regex: str) -> str | None:
    """Return the body of the first block whose header matches (brace-balanced)."""
    m = re.search(header_regex + r"\s*\{", text, re.M)
    if not m:
        return None
    depth, i = 0, m.end() - 1
    in_str = False
    while i < len(text):
        c = text[i]
        if c == '"' and text[i - 1] != "\\":
            in_str = not in_str
        elif not in_str and c == "{":
            depth += 1
        elif not in_str and c == "}":
            depth -= 1
            if depth == 0:
                return text[m.end():i]
        i += 1
    return None


def _hcl_top_attr(body: str, attr: str) -> str | None:
    """Single-line attribute `attr = expr` at the top level of a block body."""
    depth = 0
    for line in body.splitlines():
        stripped = line.strip()
        if depth == 0:
            m = re.match(rf"{re.escape(attr)}\s*=\s*(.+?)\s*$", stripped)
            if m:
                return m.group(1)
        depth += stripped.count("{") - stripped.count("}")
    return None


class TerraformReconciler:
    """Re-point a Terraform plan/state at the applications created by the migration.

    The Terraform configuration is not modified: Terraform override files and an
    `.auto.tfvars.json` file are generated so that it resolves to the new application names,
    charm channels/bases and configuration. The Terraform state is then updated with
    `terraform state rm` + `terraform import` for every renamed application and integration.
    """

    def __init__(self, migration: Migration, args: argparse.Namespace) -> None:
        self.m = migration
        self.args = args
        self.dir = Path(args.tf_dir).resolve()
        self.tf_args = list(args.tf_arg)
        self.overrides: dict[Path, dict[tuple, dict[str, str]]] = {}
        self.tfvars: dict[str, Any] = {}
        self.problems: list[str] = []

    # ------------------------------------------------------------------- terraform

    def tf(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.args.terraform, *args]
        logger.debug("running %s", " ".join(cmd))
        proc = subprocess.run(cmd, cwd=self.dir, capture_output=True, text=True)
        if check and proc.returncode != 0:
            raise MigrationError(f"`{' '.join(cmd)}` failed:\n{proc.stdout}\n{proc.stderr}")
        return proc

    def _resources(self) -> list[dict]:
        data = json.loads(self.tf("show", "-json").stdout or "{}")

        def walk(module: dict):
            yield from module.get("resources", [])
            for child in module.get("child_modules", []):
                yield from walk(child)

        return list(walk(data.get("values", {}).get("root_module", {})))

    # --------------------------------------------------------------- configuration

    def _module_dirs(self) -> dict[str, Path]:
        """Module key ('a.b') -> directory, from `terraform init`'s modules.json."""
        path = self.dir / ".terraform" / "modules" / "modules.json"
        if not path.exists():
            raise MigrationError(f"{path} not found: run `terraform init` in {self.dir}")
        return {m["Key"]: (self.dir / m["Dir"]).resolve()
                for m in json.loads(path.read_text())["Modules"]}

    @staticmethod
    def _module_key(address: str) -> str:
        """'module.a[0].module.b.juju_application.x[1]' -> 'a.b'."""
        return ".".join(re.findall(r"module\.([^.\[]+)", address))

    @staticmethod
    def _read_dir(path: Path) -> str:
        return "\n".join(_strip_hcl_comments(f.read_text()) for f in sorted(path.glob("*.tf"))
                         if not f.name.endswith("_override.tf") and f.name != "override.tf")

    def _set_override(self, directory: Path, block: tuple, attr: str, expr: str) -> None:
        current = self.overrides.setdefault(directory, {}).setdefault(block, {})
        if attr in current and current[attr] != expr:
            self.problems.append(f"conflicting overrides for {block} {attr} in {directory}: "
                                 f"{current[attr]} / {expr}")
        current[attr] = expr

    def _set_tfvar(self, name: str, value: Any) -> None:
        if name in self.tfvars and self.tfvars[name] != value:
            self.problems.append(f"conflicting values for variable {name}: "
                                 f"{self.tfvars[name]!r} / {value!r}")
        self.tfvars[name] = value

    @staticmethod
    def _rewrite_string(expr: str, old: str, new: str) -> str | None:
        """New HCL string expression evaluating to `new` where `expr` evaluates to `old`."""
        if not (expr.startswith('"') and expr.endswith('"')):
            return None
        inner = expr[1:-1]
        if "${" not in inner:
            return json.dumps(new) if inner == old else None
        # template, e.g. "${var.name}-mysql-router": only a constant suffix can be added
        if new.startswith(old) and not inner.endswith("}"):
            return '"' + inner + new[len(old):] + '"'
        return None

    def _trace(self, key: str, block: tuple, attr: str, expr: str, old: Any, new: Any,
               dirs: dict[str, Path], what: str) -> None:
        """Make `expr` (attribute `attr` of `block`, in module `key`) evaluate to `new`."""
        directory = dirs[key]
        if isinstance(new, str) and (rewritten := self._rewrite_string(expr, old, new)):
            self._set_override(directory, block, attr, rewritten)
            return
        if m := re.fullmatch(r"var\.([\w-]+)", expr):
            var = m.group(1)
            if key == "":
                self._set_tfvar(var, new)
                return
            parent = key.rsplit(".", 1)[0] if "." in key else ""
            name = key.rsplit(".", 1)[-1]
            body = _hcl_block_body(self._read_dir(dirs[parent]), rf'^\s*module\s+"{re.escape(name)}"')
            arg = _hcl_top_attr(body or "", var)
            if arg is None:
                self.problems.append(f"{what}: argument {var} of module {name} not found")
                return
            self._trace(parent, ("module", name), var, arg, old, new, dirs, what)
            return
        if m := re.fullmatch(r"local\.([\w-]+)", expr):
            local = m.group(1)
            text = self._read_dir(directory)
            for lm in re.finditer(r"^\s*locals\s*\{", text, re.M):
                body = _hcl_block_body(text[lm.start():], r"^\s*locals")
                value = _hcl_top_attr(body or "", local)
                if value is not None:
                    self._trace(key, ("locals",), local, value, old, new, dirs, what)
                    return
            self.problems.append(f"{what}: local {local} not found in {directory}")
            return
        if isinstance(new, str) and not isinstance(old, str):
            self._set_override(directory, block, attr, json.dumps(new))
            return
        self.problems.append(
            f"{what}: can not make `{attr} = {expr}` ({directory}) evaluate to {new!r}; "
            "adjust the Terraform configuration or variables manually")

    def _plan_app(self, res: dict, new_name: str, app: jubilant.statustypes.AppStatus,
                  dirs: dict[str, Path], config: dict[str, Any] | None) -> None:
        key = self._module_key(res["address"])
        body = _hcl_block_body(self._read_dir(dirs[key]),
                               rf'^\s*resource\s+"{res["type"]}"\s+"{re.escape(res["name"])}"')
        if body is None:
            self.problems.append(f"{res['address']}: resource block not found")
            return
        block = ("resource", res["type"], res["name"])
        what = res["address"]
        values = res["values"]
        if values["name"] != new_name:
            self._trace(key, block, "name", _hcl_top_attr(body, "name") or "", values["name"],
                        new_name, dirs, what)
        charm_body = _hcl_block_body(body, r"^\s*charm") or ""
        charm_state = (values.get("charm") or [{}])[0]
        wanted = {"channel": app.charm_channel,
                  "base": f"{app.base.name}@{app.base.channel}" if app.base else None}
        for attr, value in wanted.items():
            expr = _hcl_top_attr(charm_body, attr)
            if value and expr and charm_state.get(attr) != value:
                self._trace(key, ("charm-of",) + block, attr, expr, charm_state.get(attr),
                            value, dirs, f"{what} charm.{attr}")
        if config is not None and (expr := _hcl_top_attr(body, "config")):
            if {k: str(v) for k, v in (values.get("config") or {}).items()} != config:
                self._trace(key, block, "config", expr, values.get("config"), config, dirs,
                            f"{what} config")

    def _write_overrides(self) -> list[Path]:
        written = []
        for directory, blocks in self.overrides.items():
            lines = [f"# Generated by migrate_mysql_80_to_84.py terraform-reconcile on "
                     f"{time.strftime('%Y-%m-%d %H:%M:%S')}.",
                     "# Points this plan at the applications created by the MySQL 8.0 -> 8.4 "
                     "migration. Remove it to revert.", ""]
            # one override block per original block: top-level attributes + nested charm {}
            merged: dict[tuple, tuple[dict[str, str], dict[str, str]]] = {}
            for block, attrs in blocks.items():
                if block[0] == "charm-of":
                    merged.setdefault(block[1:], ({}, {}))[1].update(attrs)
                else:
                    merged.setdefault(block, ({}, {}))[0].update(attrs)
            for block, (attrs, charm_attrs) in merged.items():
                lines.append(block[0] + "".join(f' "{label}"' for label in block[1:]) + " {")
                lines += [f"  {a} = {e}" for a, e in attrs.items()]
                if charm_attrs:
                    # a nested block replaces the original one: repeat its other attributes
                    body = _hcl_block_body(
                        self._read_dir(directory),
                        rf'^\s*{block[0]}\s+"{block[1]}"\s+"{re.escape(block[2])}"')
                    charm = _hcl_block_body(body or "", r"^\s*charm") or ""
                    lines.append("  charm {")
                    for line in charm.strip().splitlines():
                        m = re.match(r"\s*([\w-]+)\s*=", line)
                        if line.strip() and not (m and m.group(1) in charm_attrs):
                            lines.append("    " + line.strip())
                    lines += [f"    {a} = {e}" for a, e in charm_attrs.items()]
                    lines.append("  }")
                lines += ["}", ""]
            path = directory / OVERRIDE_BASENAME
            written.append(path)
            if self.args.apply:
                path.write_text("\n".join(lines))
            logger.info("%s %s:\n%s", "wrote" if self.args.apply else "would write", path,
                        "\n".join(lines))
        if self.tfvars:
            path = self.dir / TFVARS_BASENAME
            written.append(path)
            content = json.dumps(self.tfvars, indent=2)
            if self.args.apply:
                path.write_text(content + "\n")
            logger.info("%s %s:\n%s", "wrote" if self.args.apply else "would write", path,
                        content)
        return written

    def _check_explicit_vars(self) -> None:
        """Warn when -var/-var-file arguments override the generated variables."""
        explicit: dict[str, str] = {}
        for i, arg in enumerate(self.tf_args):
            value = arg[len("-var="):] if arg.startswith("-var=") else (
                self.tf_args[i + 1] if arg == "-var" and i + 1 < len(self.tf_args) else None)
            if value and "=" in value:
                name, val = value.split("=", 1)
                explicit[name.strip()] = val
            path = arg[len("-var-file="):] if arg.startswith("-var-file=") else None
            if path and path.endswith(".json") and Path(path).expanduser().exists():
                explicit.update({k: json.dumps(v) for k, v in
                                 json.loads(Path(path).expanduser().read_text()).items()})
        for name in sorted(set(explicit) & set(self.tfvars)):
            logger.warning(
                "variable %s is set by --tf-arg (%s), which takes precedence over %s (%s): "
                "make sure your value is the 8.4 one", name, explicit[name], TFVARS_BASENAME,
                json.dumps(self.tfvars[name]))

    # ----------------------------------------------------------------------- run

    def run(self) -> None:
        st = self.m.state
        if "switch" not in st.completed:
            raise MigrationError("the migration is not complete (no 'switch' step in "
                                 f"{self.m.state_path})")
        renames = {st.source: st.target}
        renames.update({r["old"]: r["new"] for r in st.routers})  # in place: old == new
        status = self.m.juju.status()
        model_uuid = self.m.juju.show_model().model_uuid
        dirs = self._module_dirs()

        # 8.4 config of the target, as Terraform stores it (strings)
        cfg = json.loads(self.m.juju.cli("config", st.target, "--format", "json"))
        target_config = {k: str(v["value"]).lower() if isinstance(v["value"], bool)
                         else str(v["value"])
                         for k, v in cfg.get("settings", {}).items() if v.get("source") == "user"}

        resources = self._resources()
        apps, integrations = [], []
        for res in resources:
            if res.get("mode") != "managed":
                continue
            values = res["values"]
            if res["type"] == "juju_application" and values.get("name") in renames:
                apps.append(res)
            elif res["type"] == "juju_integration" and any(
                    a["name"] in renames for a in values.get("application", [])):
                integrations.append(res)
        if not apps:
            raise MigrationError(f"no application of the migration ({sorted(renames)}) in the "
                                 "Terraform state")

        imports: list[tuple[str, str, str]] = []  # (address, old id, new id)
        for res in apps:
            old, new = res["values"]["name"], renames[res["values"]["name"]]
            app = status.apps.get(new)
            if app is None:
                self.problems.append(f"{res['address']}: application {new} not in the model")
                continue
            self._plan_app(res, new, app, dirs,
                           target_config if old == st.source else None)
            imports.append((res["address"], res["values"]["id"], f"{model_uuid}:{new}"))
        for res in integrations:
            ends = [(renames.get(a["name"], a["name"]), a["endpoint"])
                    for a in res["values"]["application"]]
            (a1, e1), (a2, e2) = ends
            if not self.m._has_relation(status, a1, e1, a2):
                self.problems.append(f"{res['address']}: integration {a1}:{e1} <-> {a2}:{e2} "
                                     "not in the model")
                continue
            # keep the provider's endpoint order of the existing ID
            parts = res["values"]["id"].split(":")
            new_id = ":".join([parts[0]] + [renames.get(p, p) if i % 2 == 1 else p
                                            for i, p in enumerate(parts[1:], 1)])
            imports.append((res["address"], res["values"]["id"], new_id))

        # routers replaced in place keep their ID: refreshing the state is enough for them
        unchanged = [a for a, old_id, new_id in imports if old_id == new_id]
        imports = [i for i in imports if i[1] != i[2]]
        if unchanged:
            logger.info("%d resources keep their ID (refreshed by Terraform, not re-imported): "
                        "%s", len(unchanged), ", ".join(unchanged))
        for p in self.problems:
            logger.error("reconcile: %s", p)
        if self.problems:
            raise MigrationError("can not reconcile the Terraform configuration automatically")

        self._check_explicit_vars()
        written = self._write_overrides()
        for address, old_id, new_id in imports:
            logger.info("%s state %s: %s -> %s", "re-importing" if self.args.apply else
                        "would re-import", address, old_id, new_id)
        if not self.args.apply:
            logger.info("dry run: re-run with --apply to write the files and update the state")
            return

        backup = self.dir / f"terraform.tfstate.pre-mysql84-reconcile.{int(time.time())}"
        backup.write_text(self.tf("state", "pull").stdout)
        logger.info("state backed up to %s", backup)
        # `terraform import` evaluates the whole configuration and fails on count/for_each
        # depending on unknown values: use import blocks through a targeted plan instead
        imports_file = self.dir / IMPORTS_BASENAME
        imports_file.write_text("# Generated by migrate_mysql_80_to_84.py terraform-reconcile, "
                                "removed once applied.\n\n" + "".join(
                                    f'import {{\n  to = {a}\n  id = "{i}"\n}}\n\n'
                                    for a, _, i in imports))
        plan_file = self.dir / PLAN_BASENAME
        try:
            # a single call: the state is never left half-updated by an interruption here
            self.tf("state", "rm", *[a for a, _, _ in imports])
            targets = [f"-target={a}" for a, _, _ in imports]
            self.tf("plan", "-input=false", "-no-color", f"-out={plan_file.name}", *targets,
                    *self.tf_args)
            plan = json.loads(self.tf("show", "-json", plan_file.name).stdout)
            unexpected = []
            for change in plan.get("resource_changes", []):
                actions = change["change"]["actions"]
                importing = "importing" in change["change"]
                if actions not in (["no-op"], ["update"]) or (
                        change["address"] in {a for a, _, _ in imports} and not importing):
                    unexpected.append(f"{change['address']}: {actions}"
                                      f"{' (import)' if importing else ''}")
                elif actions == ["update"]:
                    before = change["change"].get("before") or {}
                    after = change["change"].get("after") or {}
                    unknown = change["change"].get("after_unknown") or {}
                    diff = {k: (before.get(k), after.get(k)) for k in set(before) | set(after)
                            if before.get(k) != after.get(k) and not unknown.get(k)
                            # e.g. storage_directives None -> {}: state normalization only
                            and not (not before.get(k) and not after.get(k))}
                    logger.warning("%s will be updated in place on import: %s",
                                   change["address"], diff or "(computed attributes only)")
                    if diff and not self.args.allow_updates:
                        unexpected.append(f"{change['address']}: update {sorted(diff)} "
                                          "(pass --allow-updates to accept)")
            if unexpected:
                raise MigrationError("the reconciliation plan is not import-only:\n"
                                     + "\n".join(unexpected))
            self.tf("apply", "-input=false", "-no-color", plan_file.name)
            logger.info("imported %d resources", len(imports))
        except BaseException:  # including Ctrl-C and unexpected errors: never leave it half done
            restored = self.tf("state", "push", "-force", str(backup), check=False)
            if restored.returncode == 0:
                logger.error("state update failed: the Terraform state was restored from %s. "
                             "Generated files left for inspection: %s", backup,
                             [str(p) for p in written])
            else:
                logger.error("state update failed AND the state could not be restored: run "
                             "`terraform state push -force %s`", backup)
            raise
        finally:
            imports_file.unlink(missing_ok=True)
            plan_file.unlink(missing_ok=True)
        self.check_plan([a for a, _, _ in imports])

    def check_plan(self, addresses: list[str]) -> None:
        proc = self.tf("plan", "-input=false", "-no-color", "-detailed-exitcode",
                       *self.tf_args, check=False)
        if proc.returncode == 1:
            raise MigrationError(f"terraform plan failed:\n{proc.stdout}\n{proc.stderr}")
        bad = []
        for line in proc.stdout.splitlines():
            m = re.match(r"\s*# (\S+) (must be replaced|will be destroyed|will be created"
                         r"|will be updated in-place)", line)
            if m and m.group(1) in addresses:
                (bad if m.group(2) != "will be updated in-place" else []).append(line.strip())
                logger.info("plan: %s", line.strip())
        summary = [line for line in proc.stdout.splitlines()
                   if line.startswith(("Plan:", "No changes"))]
        logger.info("terraform plan: %s", summary[0] if summary else "?")
        if bad:
            raise MigrationError("the plan still recreates migrated resources:\n"
                                 + "\n".join(bad))
        logger.info("Terraform configuration and state reconciled. Old 8.0 applications are no "
                    "longer managed by Terraform; remove them with `juju remove-application`.")


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=("migrate", "rollback", "preflight", "terraform-reconcile"))
    p.add_argument("--model", "-m", help="Juju model (default: current)")
    p.add_argument("--source", default=None,
                   help=f"8.0 application name (default: from the state file, else {DEFAULT_SOURCE})")
    p.add_argument("--target", default=None,
                   help="8.4 application name (default: from the state file, else <source>-new)")
    p.add_argument("--channel", default="8.4/stable", help="8.4 charm channel")
    p.add_argument("--revision", type=int, help="8.4 charm revision")
    p.add_argument("--base", help="8.4 charm base, e.g. ubuntu@24.04")
    p.add_argument("--units", type=int, help="8.4 units (default: same as source)")
    p.add_argument("--config", action="append", default=[], metavar="KEY=VALUE",
                   help="extra config for the 8.4 application")
    p.add_argument("--constraints", action="append", default=[], metavar="KEY=VALUE")
    p.add_argument("--storage", action="append", default=[], metavar="NAME=SPEC",
                   help="8.4 storage directive, e.g. data=50G")
    p.add_argument("--until", choices=STEPS, help="stop after this step")
    p.add_argument("--threads", type=int, default=4, help="copy_instance threads")
    p.add_argument("--copy-users", action="store_true",
                   help="also copy accounts not managed by the charm (relation accounts are "
                        "always recreated by the 8.4 charm)")
    p.add_argument("--keep-definers", action="store_true",
                   help="keep DEFINER clauses of views/routines/events/triggers (by default "
                        "they are stripped, as 8.0 charm accounts do not exist on 8.4)")
    p.add_argument("--checksum", action="store_true", help="also compare CHECKSUM TABLE")
    p.add_argument("--skip-precreate", action="store_true",
                   help="do not pre-create databases through the 8.4 charm")
    p.add_argument("--data-integrator-channel", default="latest/stable")
    p.add_argument("--router-channel", default="8.4/stable",
                   help="channel of the MySQL Router apps replacing the 8.0 ones")
    p.add_argument("--keep-routers", action="store_true",
                   help="do not replace MySQL Router 8.0 apps (they can not use the 8.4 charm)")
    p.add_argument("--reuse-router-names", action="store_true",
                   help="deploy the 8.4 routers with the same application names as the 8.0 "
                        "ones (the 8.0 routers are removed first, during the downtime window) "
                        "instead of as <router>-new next to them")
    p.add_argument("--drop-legacy-relations", action="store_true",
                   help="allow legacy mysql/mysql-root integrations (left on the 8.0 app)")
    p.add_argument("--ignore-offers", action="store_true")
    p.add_argument("--quiesce-seconds", type=int, default=10,
                   help="seconds GTID_EXECUTED must stay unchanged after freeze")
    p.add_argument("--timeout", type=float, default=1800, help="per-wait timeout (s)")
    p.add_argument("--cli-retries", type=int, default=8,
                   help="attempts for juju commands failing on controller connection errors")
    p.add_argument("--cli-timeout", type=float, default=300,
                   help="timeout (s) of a single juju command, juju ssh excepted")
    p.add_argument("--state-file", help="progress file (default: ./mysql-migration-<model>-<source>.json)")
    p.add_argument("--force", action="store_true", help="skip source channel check")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask before freezing")
    p.add_argument("--verbose", "-v", action="store_true")
    tf = p.add_argument_group("terraform-reconcile")
    tf.add_argument("--tf-dir", default=".", help="Terraform plan directory")
    tf.add_argument("--terraform", default="terraform", help="terraform binary")
    tf.add_argument("--tf-arg", action="append", default=[], metavar="ARG",
                    help="argument passed to terraform import/plan, e.g. "
                         "--tf-arg=-var-file=my.tfvars (repeatable)")
    tf.add_argument("--allow-updates", action="store_true",
                    help="accept in-place updates of the imported resources (they change the "
                         "Juju model when applied)")
    tf.add_argument("--apply", action="store_true",
                    help="write the override/tfvars files and update the state "
                         "(default: dry run)")
    args = p.parse_args(argv)
    if args.keep_routers and args.reuse_router_names:
        p.error("--keep-routers and --reuse-router-names are mutually exclusive")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    if not args.verbose:
        logging.getLogger("jubilant").setLevel(logging.WARNING)
    try:
        migration = Migration(args)
        if args.command == "preflight":
            migration.preflight()
        elif args.command == "migrate":
            migration.migrate()
        elif args.command == "terraform-reconcile":
            TerraformReconciler(migration, args).run()
        else:
            migration.rollback()
    except MigrationError as e:
        logger.error("%s", e)
        return 1
    except jubilant.CLIError as e:
        logger.error("juju command failed: %s\n%s", " ".join(e.cmd), e.stderr)
        return 1
    except jubilant.WaitError as e:
        logger.error("giving up waiting: %s", str(e).splitlines()[0])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
