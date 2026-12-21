---
title: "Connection bottlenecks in Lakebase Postgres, part 2: Direct connections and the built-in pooler"
tags:
  - PostgreSQL
  - Lakebase
  - Databricks
  - PgBouncer
  - Connection Pooling
---
# Connection bottlenecks in Lakebase Postgres, part 2: Direct connections and the built-in pooler

In part 1, we laid the foundations. We drew the map of the three ways to reach a Lakebase database (directly, through the built-in pooler, or through a pool inside the application), put numbers on the price of a connection (25 to 30 times a simple query, more than double that when each connection fetches a new OAuth token), and found that the connection budget you can really use is lower than the documented one. We then built a diagnostic toolkit: the Lakebase App and Insights, SQL queries Q1 to Q6 and a churn script on the live database, history queries H1 to H5 on the Lakebase system tables, and a table that maps symptoms to their likely causes.

With the instruments in place, we can look at each connection mode in turn. This post covers the two modes that Lakebase gives you out of the box. We start with direct connections: where they fit, and the three ways they get into trouble when clients multiply or reconnect too often. We then turn to the built-in pooler, which lets a single compute serve thousands of clients, and to the three traps that come with it. Part 3 covers the third mode, application pooling, and closes the series with a decision tree.

**About the numbers.** As in the whole series, figures come from a test project in AWS eu-central-1 (Postgres 17.11, computes of 0.5 CU and 1 CU), measured in November 2026 from Databricks serverless compute in the same region, and every code sample ran against it.

## Direct connections

A direct connection is the default path: the Connect dialog gives you a host, you get a token, and you connect. For a job, a notebook or a schema migration, that is all you need.

### When a direct connection fits

A direct connection is the right tool for a small number of long-lived processes: jobs, notebooks, schema migrations, `pg_dump`, admin tools, `LISTEN/NOTIFY` consumers, anything that needs session state. Opening one takes a few lines of Python with the Databricks SDK, which also generates the OAuth token:

```python
"""One direct connection to Lakebase with an OAuth token (scripts, jobs, notebooks)."""
import os

import psycopg
from databricks.sdk import WorkspaceClient

ENDPOINT = os.environ["LAKEBASE_ENDPOINT"]  # projects/<p>/branches/<b>/endpoints/<e>

w = WorkspaceClient()
host = w.postgres.get_endpoint(name=ENDPOINT).status.hosts.host
cred = w.postgres.generate_database_credential(endpoint=ENDPOINT)  # valid 1 hour

with psycopg.connect(host=host, dbname="databricks_postgres",
                     user=w.current_user.me().user_name, password=cred.token,
                     sslmode="require", application_name="nightly-report") as conn:
    print(conn.execute("select current_user, pg_backend_pid()").fetchone())
```

The trouble starts when the number of clients grows, or when they connect and disconnect too often. Direct connections get into trouble in three ways.

### Bottleneck 1: the connection ceiling

Every open client connection is a backend, including idle ones. When the budget is used up, new connections fail with the error we met in part 1:

```
ERROR:  remaining connection slots are reserved for roles with the SUPERUSER attribute
```

Diagnose it with Q1 and Q2 from the toolkit: how many slots are left, who holds the connections, and are they doing anything? Then fix in this order: close what is idle, move many-client workloads to an application pool or to the pooler, and only then scale the compute (minding the 8 times minimum CU rule with autoscaling, described in part 1).

### Bottleneck 2: connecting per request

At 51 ms per connection in the same region, plus 62 ms when a token is generated each time, a request that runs a 2 ms query spends almost all its time connecting. Diagnose it with the churn script and the `oldest_connection` column of Q2. The fix is to reuse connections, with an application pool, and to cache the token for its lifetime.

Latency is not the only victim. Connecting per request also costs **server CPU**, because each new connection starts a Postgres process and runs TLS and authentication. To measure it, we ran 32 threads for 60 seconds against the 0.5 CU compute, first opening a new connection for every `select 1`, then reusing one connection per thread, and read the CPU with H5:

![32 threads for 60 seconds: a new connection per request reached 108 requests per second and used all 0.96 CPU; reused connections reached 6,354 requests per second at 0.25 CPU; idle compute 0.01 CPU](images/p2-connection-storm.png)

Under the storm, each connection took about 300 ms instead of 51 ms, and the compute had no CPU left for real work: 59 times less throughput for four times the CPU. On a small compute, a storm can use all the CPU, to the point where new connections are no longer accepted at all.

Tokens deserve a word here. An OAuth token is valid for one hour and is checked only at login, so an open connection keeps working after its token expires. Only new connections need a fresh token, which is why caching it costs nothing. The same rules apply through the built-in pooler, which we cover next.

### Bottleneck 3: idle and idle-in-transaction sessions

Tools that open connections and forget them use slots for nothing. Lakebase closes connections that stay idle for 24 hours and kills idle-in-transaction sessions after 5 minutes, which is too late for most applications. You can tighten the timeouts on the roles that need it:

```sql
ALTER ROLE app_user SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE app_user SET idle_session_timeout = '15min';
```

Role-level settings apply to new sessions of that role, including the server connections the pooler opens for it. We checked: a pooled client saw the role's `idle_in_transaction_session_timeout`, and its idle transaction was killed with `terminating connection due to idle-in-transaction timeout`. `idle_session_timeout` is meant for clients that leave connections open and unused, such as desktop tools. Keep it above the idle time of connections in your application pools, otherwise Postgres closes them under the pool and every checkout after a quiet period pays for a reconnect.

There is one catch with permissions. On Postgres 16 and later, changing *another* role requires the `CREATEROLE` attribute plus the `ADMIN` option on that role. Roles created from the Lakebase App or API do not give your own role that option, but a role can always change its own session defaults: run these statements while connected as `app_user`.

To set a default for every role at once, the database owner (the project owner, for `databricks_postgres`) can work at the database level instead:

```sql
ALTER DATABASE databricks_postgres SET idle_in_transaction_session_timeout = '60s';
```

New sessions of every role then get 60 seconds, and a role-level setting still wins: in our test, `app_user` kept its 30 seconds.

All three problems share a root cause: each client connection is a Postgres backend for as long as it lives. The built-in pooler breaks that link.

## The built-in pooler

Lakebase's built-in pooler sits between your clients and Postgres. Clients connect to it as if it were the database, and it lends them a real Postgres connection only while they run a transaction. That is how a single compute can serve thousands of clients.

### When the pooler fits

The pooler is the right tool for many clients that you cannot pool yourself (serverless functions, many autoscaled replicas, short-lived processes), running short transactions. It accepts native Postgres password roles and the OAuth roles of Databricks users and service principals, with exceptions that need a direct connection: group roles (a member cannot log in as the group role through the pooler), workspace OAuth tokens such as the one a service principal gets from its client ID and secret (the pooler only accepts tokens from the Lakebase App or the database credential API), and tokens that carry Unity Catalog table permissions, such as those used by feature serving. The `databricks_create_role()` function also needs a direct connection. According to the documentation, a login that the pooler does not accept fails with:

```text
This OAuth login is not supported with pooled connections. Use the unpooled connection string by removing '-pooler' from the hostname.
```

### Setting it up

With OAuth, there is nothing to set up: connect to the pooler host instead of the endpoint host, with the same token as for a direct connection. In the direct connection script above, only the host line changes:

```python
host = w.postgres.get_endpoint(name=ENDPOINT).status.hosts.read_write_pooled_host
```

With a password role, the first steps are about authentication. Password logins are off by default on new projects, so turn them on, create a native Postgres role, and get the pooler host name:

```bash
# 1. Allow password logins on the project
databricks postgres update-project projects/<project> spec.enable_pg_native_login \
  --json '{"spec": {"enable_pg_native_login": true}}'

# 2. Create a native Postgres role for the application
databricks postgres create-role projects/<project>/branches/<branch> \
  --role-id app-user \
  --json '{"spec": {"postgres_role": "app_user",
                    "auth_method": "PG_PASSWORD_SCRAM_SHA_256"}}'

# 3. Get the pooler host name
EP=projects/<project>/branches/<branch>/endpoints/<endpoint>
databricks postgres get-endpoint $EP -o json | jq -r '.status.hosts.read_write_pooled_host'
```

The role gets a generated password. Read it once with the SDK and store it in a secret store, then grant the role the privileges it needs, as for any Postgres role:

```python
"""Read the generated password of a native Postgres role (store it in a secret store)."""
from databricks.sdk import WorkspaceClient

ROLE = "projects/<project>/branches/<branch>/roles/app-user"
w = WorkspaceClient()
password = w.postgres.reveal_role_password(name=ROLE).password
```

From there, connecting is a normal Postgres connection to the pooler host:

```python
"""Connect through the Lakebase built-in pooler with a native Postgres password role."""
import os

import psycopg

conn = psycopg.connect(
    host=os.environ["LAKEBASE_POOLER_HOST"],      # <endpoint-id>-pooler.<region>...
    dbname="databricks_postgres",
    user=os.environ["LAKEBASE_APP_ROLE"],
    password=os.environ["LAKEBASE_APP_PASSWORD"],
    sslmode="require",
    autocommit=True,  # each statement is its own transaction: nothing stays pinned
)
with conn:
    print(conn.execute("select current_user, pg_backend_pid()").fetchone())
    with conn.transaction():          # explicit, short multi-statement transaction
        conn.execute("select 1")
        conn.execute("select 2")
```

### What it buys you, and how it works

On the 0.5 CU compute, which accepts 100 direct connections, we opened 500 client connections through the pooler in 2.9 seconds, and 500 autocommit queries from those clients were all served by a single Postgres backend.

The mechanism behind it is simple. PgBouncer keeps one pool per (user, database) pair, sized at about 90% of `max_connections`. With OAuth, each Databricks user and service principal is its own Postgres role, so it gets its own pool: if every end user of an application connects with their own identity, no server connection is shared between users. A client holds a server connection for the length of a transaction. When all server connections of the pool are in use, new transactions wait in a queue, and a client that gets no server connection within 2 minutes receives a timeout error.

That design has a price: the pooler only works well if transactions are short and if clients do not depend on session state. We found three traps.

### Trap 1: open transactions drain the pool

A transaction that stays open, even idle, keeps its server connection. The most common cause is a driver whose default is not autocommit. With psycopg's default (`autocommit=False`), a single `select 1` opens a transaction that stays open until `commit()`. We reproduced the problem by leaving such transactions open on many pooled clients:

- On the 1 CU compute (`max_connections` = 225), the pool held exactly 202 server connections (90% of 225, rounded down), all `idle in transaction`. Client number 203 waited 120 seconds and then received the error `query_wait_timeout` (psycopg raises it as `ProtocolViolation`).
- On the 0.5 CU compute, the pool (about 100) is as large as the slots left to non-superuser roles, so Postgres refused the pooler's next server connection before the pool was full. The next client hung for about 5 minutes, until the default idle-in-transaction timeout killed the pinned sessions and freed backends.

To see it coming, use the toolkit from part 1. In Q2, the pooled role holds a number of sessions close to 90% of `max_connections`, many of them `idle in transaction`, and Q3 lists them. After the fact, H3 shows the same pattern minute by minute. On the client side, latency jumps while query time stays low.

The fixes follow from the cause. Use autocommit or explicit short transactions. Never wait for user input, a remote API call or a sleep inside a transaction. Set a short `idle_in_transaction_session_timeout` on the pooled role with `ALTER ROLE ... SET`, as shown in the direct connections section above, so that a forgotten transaction gives its server connection back in seconds rather than minutes. We checked that role-level settings reach the server connections the pooler opens.

### Trap 2: one pooled role can starve everything else

Each pool can grow to about 90% of `max_connections`, and the pools of different roles and databases share the same backends. With the pool full, only 10 slots were left for every other role on the 1 CU compute, and none on the 0.5 CU compute, where direct connections for another role were refused with the `remaining connection slots...` error. That includes your admin session, at the very moment you need it most.

The guard is a connection limit on the pooled role, which also caps its pool. A role cannot set its own limit, so create the pooled role in SQL from a role that has `CREATEROLE` (the project owner's role does). The creator gets the `ADMIN` option and can change the limit later. With `psql` connected as the project owner (libpq environment variables set):

```bash
psql -v pw="$APP_PASSWORD" <<'EOF'
CREATE ROLE reporting_app LOGIN PASSWORD :'pw' CONNECTION LIMIT 30;
EOF
```

A role created this way logs in directly and through the pooler, and it is listed with the other roles of the branch. To check that the limit really protects the rest of the compute, we set it to 30 and pinned transactions on 40 pooled clients: the pool stopped at 30 backends, client 31 received `query_wait_timeout` after 120 seconds, and 182 slots stayed free for everyone else. Size the limit from the concurrent transactions the application really needs, and keep the sum of the limits of all pooled roles below your connection budget.

The same guard works for an OAuth role, on one condition: create the role in SQL as well, with `databricks_create_role()` on a direct connection, so that the creator gets the `ADMIN` option. Roles created from the Lakebase App or the API do not give the project owner that option: in our test, `ALTER ROLE` on such a role failed with `permission denied to alter role`. For a service principal, identified by its application ID:

```sql
CREATE EXTENSION IF NOT EXISTS databricks_auth;
SELECT databricks_create_role('<application-id>', 'SERVICE_PRINCIPAL');
ALTER ROLE "<application-id>" CONNECTION LIMIT 30;
```

We checked both sides on our project: the project owner held the `ADMIN` option on a service principal role created this way and could set its limit, and was refused on roles created through the API, such as `app_user`. We did not rerun the pinned-transactions test as a service principal, but Postgres applies a role's limit to every session of that role, including the server connections that the pooler opens for it.

### Trap 3: transaction pooling semantics

The last trap is subtler. Two clients can share the same backend one after the other, so session state can leak from one to the other. We ran the same statements through the pooler and directly:

![Session state through the pooler versus direct connections: SET search_path, SET statement_timeout, SET LOCAL, temporary tables, PREPARE and driver-level prepared statements](images/p2-pooler-session-state.png)

Not every setting leaks. In the same test, `default_transaction_read_only` set by client A was not visible to client B, because the pooler keeps a few parameters per client. Don't count on that for anything else. We reran the whole table with an OAuth token through the pooler, and every row came out the same.

The `PREPARE` case is the most insidious one: at low concurrency it seems to work, because the client often gets the same backend back, and it fails only under load. The documentation lists the features to avoid through the pooler: SQL `PREPARE`/`DEALLOCATE`, session-level `SET`, session temporary tables, `WITH HOLD` cursors, advisory locks, and `LISTEN/NOTIFY`. Driver-level prepared statements are supported (PgBouncer tracks up to 1,000 per client connection). In practice: put settings on the role with `ALTER ROLE ... SET`; when a request needs its own setting (a timeout, a role, a search path), use `SET LOCAL` inside the transaction; and run `pg_dump` and schema migrations through a direct connection.

If something odd shows up only through the pooler, remember the direct-versus-pooler test from part 1: repeat the operation on a direct connection with the same role, and if it behaves, the cause is on the pooled path.

One limit remains. If you need more simultaneous transactions than the pool allows, the pooler cannot help: only a larger compute raises `max_connections`.

## What's next

This post walked through the two connection modes that Lakebase provides:

- **Direct connections** are the right tool for jobs, notebooks, migrations and anything that needs session state. They fail on the connection ceiling (every open connection is a backend, idle or not), on the cost of connecting per request (a connection storm used all the CPU of our test compute for 59 times less throughput than reused connections), and on idle sessions, which `ALTER ROLE ... SET` and `ALTER DATABASE ... SET` timeouts keep in check.
- **The built-in pooler** multiplies clients, not capacity: 500 clients on a compute that accepts 100 direct connections, all served by one backend, as long as transactions are short. Its traps are open transactions that drain the pool (`query_wait_timeout` after 2 minutes), a pooled role that starves everyone else (a `CONNECTION LIMIT` fixes it), and session state that leaks from one client to the next (use role-level settings and `SET LOCAL`).

There is one thing the pooler cannot do: make connecting cheaper. Each client still pays TLS and authentication every time it connects: about 49 ms with a password, and about 300 ms with an OAuth token when clients connect one at a time. For long-lived applications, the better tool lives in your own process. In **part 3**, the last post of the series, we build an application pool with SQLAlchemy that rotates OAuth tokens on its own, instrument it, and run experiments that show what a pool that is too small, too bursty or too large looks like. We then put the three modes side by side in a decision tree and a summary table.

*Tested with Databricks CLI 1.21.0, databricks-sdk 0.166.0 and psycopg 3.3.8, against Lakebase Postgres 17.11.*
