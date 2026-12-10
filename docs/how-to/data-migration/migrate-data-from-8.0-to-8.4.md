---
myst:
  html_meta:
    description: "Migrate database data from Charmed MySQL 8.0 to Charmed MySQL 8.4."
---

(migrate-data-from-8.0-to-8.4)=
# Migrate data from MySQL 8.0 to 8.4

Charmed MySQL 8.4 introduces breaking changes regarding permissions, operator usernames, and refresh mechanisms.
It is recommended to manually migrate the data from the 8.0 database to the 8.4 database.

There are two possible ways to do so:

```{seealso}
* {ref}`migrate-data-mysqldump`
* {ref}`migrate-data-mysqlsh`
```

(migrate-8.0-to-8.4-script)=
## Migrate with the migration script

As an alternative to the manual procedures above, the
[`migrate_mysql_80_to_84.py`](https://github.com/canonical/mysql-operators/blob/8.4/edge/scripts/migrate_mysql_80_to_84.py)
script automates a complete **out-of-place migration**, built on [Jubilant](https://documentation.ubuntu.com/jubilant/):
it deploys an 8.4 application next to the 8.0 one, stops writes on 8.0, copies the data and moves the client
integrations, including MySQL Router applications.

```{caution}
Always rehearse the migration on a copy of your production environment first.
Client applications experience downtime from the moment writes are frozen until their integrations
are moved to the 8.4 application.
```

### Why not cluster-to-cluster replication?

{ref}`Cluster-cluster replication <cluster-cluster-replication>` (InnoDB ClusterSet) would let the 8.4
cluster follow the 8.0 cluster with near-zero downtime, but it can not be used between 8.0 and 8.4:

* Both charms refuse the `replication` / `replication-offer` integration when the MySQL versions
  of the two clusters differ (the application goes `blocked` with a version-mismatch message).
* Provisioning a replica cluster requires either the MySQL clone plugin, which only works between servers
  of the [same release series](https://dev.mysql.com/doc/refman/8.4/en/clone-plugin-remote.html)
  (8.0.x to 8.0.y, or 8.4.x to 8.4.y), or incremental recovery from the full binary log history,
  which charmed clusters do not retain.
* Upstream, mixed-version ClusterSets are only meant to exist transiently while a ClusterSet is
  upgraded [replica clusters first](https://dev.mysql.com/doc/refman/8.4/en/replication-upgrade.html).

A logical copy with MySQL Shell is therefore used instead.

### Overview

| Step | Downtime | What happens |
|------|----------|--------------|
| preflight | no | Inspect the 8.0 application, its integrations and data; refuse unsupported setups |
| deploy | no | Deploy the 8.4 application in the same model, carrying over compatible configuration |
| prepare | no | Integrate the 8.4 application with TLS, S3 and COS providers; let the 8.4 charm create every user database |
| freeze | **starts** | Lock client accounts, kill their sessions, enable `offline_mode` and `super_read_only` on 8.0 |
| transfer | yes | Copy all user schemas with `util.copy_instance` (MySQL Shell 8.4) |
| verify | yes | Compare row counts (optionally `CHECKSUM TABLE`) of every table, view, routine, trigger, event |
| switch | **ends** | Move every `database` integration from the 8.0 application to the 8.4 application |

The 8.0 application is left frozen but intact, so that the migration can be {ref}`rolled back <migrate-8.0-to-8.4-rollback>`.

### Prerequisites

* Juju `>= 3.6` (required by the 8.4 charm). Upgrade the controller and model first if needed, see {ref}`upgrade-juju`.
* The 8.4 application is deployed in the **same model** as the 8.0 one.
* The 8.0 application is `active`, all its units are `ONLINE` and it is **not** part of a cluster-cluster replication
  (remove `replication`/`replication-offer` integrations first).
* Enough resources in the model to run a second cluster of the same size, and storage for a full copy of the data.
* A machine with the `juju` CLI logged in to the controller, Python 3.10+ and the `jubilant` package:

  ```shell
  pip install 'jubilant>=1.4'
  curl -LO https://raw.githubusercontent.com/canonical/mysql-operators/8.4/edge/scripts/migrate_mysql_80_to_84.py
  ```

#### Integrations

| 8.0 endpoint | 8.4 endpoint | When |
|--------------|--------------|------|
| `database` | `database` | moved during downtime (`switch` step) |
| `certificates` | `client-certificates` and `peer-certificates` | added before downtime |
| `s3-parameters`, `logging`, `metrics-endpoint`, `grafana-dashboard`, `tracing` | same | added before downtime |
| `mysql`, `mysql-root` (legacy) | — | not available in 8.4; migrate those clients to `database` first |
| `replication`, `replication-offer` | — | must be removed before migrating |

```{note}
**MySQL Router** must not be older than the server it connects to. MySQL Router 8.0 applications
integrated with the 8.0 cluster are moved to the 8.4 cluster by the script, but must then be replaced
by MySQL Router 8.4 applications. See {ref}`migrate-8.0-to-8.4-router`.
```

```{note}
**Backups** taken by the 8.0 charm can not be restored by the 8.4 charm. Point the S3 integrator used by the
8.4 application to a different bucket or path, and keep the 8.0 backups for as long as your retention policy requires.
```

#### Accounts

The script copies **data, not accounts**. Accounts created by the 8.0 charm for integrations are recreated by the
8.4 charm, with new credentials, when the integrations are moved; client charms pick them up automatically.

Accounts created manually (outside of Juju) can be copied with `--copy-users`. They are unlocked on the
8.4 cluster after the copy. Accounts using the `mysql_native_password` plugin are refused, as the plugin is
disabled in MySQL 8.4.

#### Stored objects

Views, stored routines, triggers and events keep a `DEFINER` account. On the 8.0 cluster this is usually an
account that does not exist on the 8.4 cluster: an 8.0 system account (`serverconfig`), or an integration account,
which the 8.4 charm recreates under a different name. Such objects would fail on 8.4 with
`ERROR 1449: The user specified as a definer does not exist`.

The script therefore copies them with MySQL Shell's `strip_definers` compatibility option: their definer becomes the
8.4 operator account, and views and routines are switched to `SQL SECURITY INVOKER`, so they run with the privileges
of the calling client. Pass `--keep-definers` to keep the original definers, and create the matching accounts yourself.

### Run the migration

#### 1. Check

```shell
python3 migrate_mysql_80_to_84.py preflight --model <model> --source mysql-k8s
```

The output lists the cluster members, user databases, data size and the plan for each integration.
Fix any reported problem before continuing.

#### 2. Deploy and prepare (no downtime)

```shell
python3 migrate_mysql_80_to_84.py migrate --model <model> --source mysql-k8s --target mysql-k8s-new \
    --until prepare [--storage data=100G] [--constraints mem=8G] [--config profile=production]
```

This deploys `mysql-k8s-new` from `8.4/stable`, with as many units as the source, and waits until it is `active`.
It then integrates it with the non-client applications, and requests every user database through temporary
`data-integrator` applications, so that the 8.4 charm creates its per-database roles
(`charmed_dba_<database>`, `charmed_read`, `charmed_dml`).
The temporary applications are removed afterwards.

#### 3. Freeze, transfer, verify, switch (downtime)

```shell
python3 migrate_mysql_80_to_84.py migrate --model <model> --source mysql-k8s --target mysql-k8s-new
```

The script asks for confirmation before freezing writes (pass `--yes` to skip it), then:

1. **Freezes the 8.0 cluster**. Every account that is not used by the charm is locked
   (`ALTER USER ... ACCOUNT LOCK`, replicated to all members and persistent across restarts and failovers),
   its sessions are killed, `offline_mode` is enabled on all members and `super_read_only` on the primary.
   The script then checks that `GTID_EXECUTED` no longer changes.
2. **Copies the data** with `util.copy_instance`, executed by MySQL Shell 8.4 on a unit of the new application,
   straight from the 8.0 primary into the 8.4 primary: no intermediate dump file is written.
   `local_infile` is enabled on the 8.4 primary for the duration of the copy only.
3. **Verifies** that every table has the same number of rows on both sides (add `--checksum` to also compare
   `CHECKSUM TABLE`), and that all views, routines, triggers and events exist.
4. **Switches** every `database` integration: it removes it from the 8.0 application and integrates the same
   remote endpoint with the 8.4 application. Client charms receive new credentials and endpoints.
   MySQL Router applications are replaced, see {ref}`migrate-8.0-to-8.4-router`.
   The script then waits for the 8.4 application, and the new routers, to stay `active`.

The progress is stored in `mysql-migration-<model>-<source>.json`, in the **current directory** (or the path given with
`--state-file`). Run all the commands of a migration, including `rollback` and `terraform-reconcile`, from the same
directory, or pass the same `--state-file`: those two commands refuse to run without it. If a step fails, fix the cause
and run the same command again: completed steps are skipped. Before each downtime step, the script checks that the 8.0 cluster is still frozen
(same `GTID_EXECUTED`), and freezes it again if a primary failover made it writable.

Juju commands failing because of the controller connection (for example
`connection is shut down`, `i/o timeout`, or a command hanging for more than `--cli-timeout` seconds) are retried
with a backoff, up to `--cli-retries` times. MySQL Shell scripts run through `juju ssh` are only retried when the failure
happened before they ran, so that data changes are never replayed.

```{note}
Client applications may need a restart, or an action, to resume their work after the switch, depending on how they
handle connection errors and credential changes.
```

#### 4. Clean up

Once the clients work against the new cluster:

```shell
juju remove-application mysql-k8s --destroy-storage
```

(migrate-8.0-to-8.4-router)=
### MySQL Router

MySQL Router 8.0 applications can **not** be integrated with the 8.4 charm: the 8.4 charm recognises routers by the
`charmed_router` role that only MySQL Router 8.4 requests, and treats an 8.0 router as a regular client asking for
the `mysql_innodb_cluster_metadata` database, which fails (`Failed to create database`).
MySQL Router 8.4 is also built on a different base, so it can not be refreshed in place either.

The script therefore replaces each MySQL Router 8.0 application integrated with the 8.0 cluster:

* **prepare**: deploys `<router>-new` from `8.4/stable` (`--router-channel`), with the same number of units on K8s,
  integrates its `backend-database` with the 8.4 cluster, and mirrors the router's other integrations
  (TLS, COS, tracing) to the same remote applications.
* **switch**: first detaches the old router from the frozen 8.0 cluster (its account is locked by the freeze, so its
  hooks can not reach the cluster any more; hooks failing on the old router during the switch are skipped), then moves
  each client application's integration from `<router>:database` to `<router>-new:database`.
  On machines, where MySQL Router is a subordinate, this removes the old router units from the client machines
  before the new ones are added, so they never compete for the same ports.

The old router stays integrated with the frozen 8.0 cluster, for rollback. Remove it once the migration is validated.

#### Keep the router application names

With `--reuse-router-names`, the 8.4 routers are deployed with the **same application names** as the 8.0 ones,
instead of `<router>-new`. Use it when something outside of Juju refers to the router by name, for example its
Kubernetes service (`<router>.<model>.svc.cluster.local`).

As two applications can not share a name, the 8.0 router has to be removed before its replacement is deployed. This
happens in the **switch** step, so the router deployment (image download, startup) is part of the downtime window:

1. the 8.0 router is detached from the 8.0 cluster and removed (hooks failing on its units while tearing down are skipped),
2. the 8.4 router is deployed with the same name and number of units, integrated with the 8.4 cluster and with the
   same TLS/COS/tracing applications,
3. the client applications are integrated with it.

On rollback, the 8.4 router is removed and the 8.0 router is redeployed from the channel, revision and base recorded
during preflight, then integrated back with the 8.0 cluster and the clients.

Pass `--keep-routers` to manage routers yourself.

(migrate-8.0-to-8.4-terraform)=
### Terraform-managed deployments

When the deployment is managed by Terraform (for example a Sunbeam `sunbeam-terraform` plan), the migration leaves the
Terraform state pointing at the 8.0 applications, while the clients now use the 8.4 ones. A `terraform plan` then
tries to re-create the old integrations and to refresh the 8.4 applications back to `8.0/stable`.

After the migration, reconcile the Terraform configuration and state with:

```shell
# dry run: shows the generated files and the state changes
python3 migrate_mysql_80_to_84.py terraform-reconcile --model <model> --source mysql --target mysql84 \
    --tf-dir ~/sunbeam-terraform --tf-arg=-var-file=<the var file(s) you use with terraform>

# apply
python3 migrate_mysql_80_to_84.py terraform-reconcile ... --apply
```

The Terraform configuration files are not modified. Instead the command:

1. generates **override files** (`mysql_8_4_migration_override.tf`) next to the configuration that names the migrated
   applications: for example `locals { single-mysql = "mysql84" }` in the root module, and
   `name = "${var.name}-mysql-router-new"` for the router resources of the `openstack-api` module. It traces each
   `name`, `charm.channel`, `charm.base` and `config` attribute through module arguments, `var.*` and `local.*`
   references to the literal or root variable that defines it;
2. writes the root variables that must change (`mysql-channel`, `mysql-base`, `mysql-router-channel`,
   `mysql-router-base`, `mysql-config`, ...) to `mysql_8_4_migration.auto.tfvars.json`;
3. backs up the state, removes the renamed applications and their integrations from it, and imports the migrated ones
   through a targeted plan of `import` blocks. The plan is refused if it would create, replace or destroy anything, or
   update a resource (unless `--allow-updates`); on failure the state is restored from the backup;
4. runs a full `terraform plan` and checks that nothing related to the migration would change.

The 8.0 applications (database and replaced routers) are **kept**: they are only removed from the Terraform state,
so Terraform neither manages nor destroys them, and they remain available for a rollback. Remove them with
`juju remove-application` once the migration is validated. To roll back after a reconciliation, first restore the
Terraform side: `terraform state push -force terraform.tfstate.pre-mysql84-reconcile.<timestamp>` and delete the
generated `mysql_8_4_migration*` files, then run the `rollback` command.

```{note}
`*.auto.tfvars.json` files have a lower precedence than `-var` and `-var-file` arguments. If your tooling passes
variables such as `mysql-channel` explicitly (as Sunbeam does from its manifest), update them there too, or the next
apply will try to move the applications back to 8.0.
```

```{tip}
Use `--reuse-router-names` for the migration of Terraform-managed deployments: router names then do not change and only
the database application needs to be renamed in the Terraform configuration.
```

#### Application data that references routers

Some applications store database connection URLs **in their own data**, which the migration copies verbatim.
OpenStack Nova, for example, keeps the cell database URLs, with the router host name and the integration account, in
`nova_api.cell_mappings`. After the migration they point to the old router and to an account that does not exist on
the 8.4 cluster, and Nova fails with `Can't connect to MySQL server on '<cell>-mysql-router-service...'`. Update such
references after the switch (for Nova: `nova-manage cell_v2 update_cell --cell_uuid <uuid> --database_connection <url>`
with the connection data of the new integration), then restart the Nova pods (`kubectl -n <model> rollout restart
statefulset nova`), as running services keep the cell connections they loaded at start.

(migrate-8.0-to-8.4-rollback)=
### Roll back

As long as the 8.0 application has not been removed:

```shell
python3 migrate_mysql_80_to_84.py rollback --model <model> --source mysql-k8s --target mysql-k8s-new
```

This removes the moved integrations from the 8.4 application, unlocks the accounts locked by the freeze,
disables `offline_mode` and `super_read_only`, re-attaches the old routers to the 8.0 cluster and integrates the
clients back with the 8.0 application and old routers.

The 8.4 application then holds a partial copy of the data: remove it (and the new routers) before migrating again.

```{caution}
Writes made to the 8.4 cluster after the switch are **not** copied back.
```

### Steps performed by the script

For reference, or to perform a migration step by hand, these are the operations the script performs, for a K8s model
with an 8.0 application `mysql-k8s` and a client `my-app` integrated on `database`:

1. Deploy the 8.4 application and wait for it to be `active`:

   ```shell
   juju deploy mysql-k8s mysql-k8s-new --channel 8.4/stable -n 3 --trust
   juju integrate mysql-k8s-new:client-certificates self-signed-certificates   # if TLS is used
   juju integrate mysql-k8s-new:peer-certificates self-signed-certificates
   ```

2. For each user database `<db>`, let the 8.4 charm create it, then remove the helper application:

   ```shell
   juju deploy data-integrator precreate-a --config database-name=<db>
   juju integrate precreate-a mysql-k8s-new:database
   # wait for precreate-a to be active
   juju remove-application precreate-a
   ```

3. Get the credentials of both clusters:

   ```shell
   OLD_PASS=$(juju show-secret --reveal database-peers.mysql-k8s.app --format json \
       | jq -r '.[].content.Data["server-config-password"]')
   NEW_PASS=$(juju show-secret --reveal database-peers.mysql-k8s-new.app --format json \
       | jq -r '.[].content.Data["operator-password"]')
   ```

   Reading the charm's peer secret is faster than the `get-password` action
   (`juju run mysql-k8s/leader get-password username=serverconfig`), which can time out on a busy unit.

4. Freeze writes. Connect to the 8.0 primary as `serverconfig` ({ref}`access-mysql-shell`) and,
   for every account listed by the first query that is not a charm system account
   (`root`, `serverconfig`, `clusteradmin`, `monitoring`, `backups`, `mysql.*`, `mysql_innodb_cluster_*`, `mysql_innodb_cs_*`):

   ```sql
   SELECT user, host FROM mysql.user WHERE account_locked = 'N';
   ALTER USER '<user>'@'<host>' ACCOUNT LOCK;
   -- then, on every member
   SET GLOBAL offline_mode = ON;
   KILL <id>;          -- for each remaining session of a locked account (SHOW PROCESSLIST)
   -- finally, on the primary
   SET GLOBAL super_read_only = ON;
   SELECT @@GLOBAL.gtid_executed;   -- must not change any more
   ```

   Keep the list of locked accounts: it is needed to roll back.

5. Copy the data with MySQL Shell 8.4 from a unit of the new application:

   ```shell
   juju ssh --container mysql mysql-k8s-new/leader mysqlsh --py
   ```

   ```python
   t = shell.open_session("charmed-operator@<new-primary-host>:3306", "<NEW_PASS>")
   t.run_sql("SET GLOBAL local_infile = ON")
   shell.connect("serverconfig@<old-primary-host>:3306", "<OLD_PASS>")
   util.copy_instance("charmed-operator@<new-primary-host>:3306", {
       "threads": 4, "users": False, "ignoreExistingObjects": True,
       "excludeSchemas": ["mysql_innodb_cluster_metadata"],
       "compatibility": ["strip_definers"],
   })
   t.run_sql("SET GLOBAL local_infile = OFF")
   ```

   ```{note}
   `local_infile` must be enabled on the **target** (8.4) server, where the data is loaded.
   ```

6. Compare `SELECT COUNT(*)` of each table on both clusters.

7. Move the client integrations:

   ```shell
   juju remove-relation mysql-k8s:database my-app:database
   juju integrate mysql-k8s-new:database my-app:database
   ```

   For an application behind MySQL Router 8.0 (`my-router`), deploy MySQL Router 8.4 instead and move the
   application to it:

   ```shell
   juju deploy mysql-router-k8s my-router-new --channel 8.4/stable --trust
   juju integrate my-router-new:backend-database mysql-k8s-new:database
   juju remove-relation mysql-k8s:database my-router:backend-database
   juju remove-relation my-router:database my-app:database
   juju integrate my-router-new:database my-app:database
   ```
