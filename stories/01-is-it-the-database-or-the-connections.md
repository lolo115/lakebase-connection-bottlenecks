---
title: "Connection bottlenecks in Lakebase Postgres, part 1: Is it the database, or the connections?"
tags:
  - PostgreSQL
  - Lakebase
  - Databricks
  - Database
  - Performance
---
# Connection bottlenecks in Lakebase Postgres, part 1: Is it the database, or the connections?

It is Monday morning and the orders API is slow. Its p95 latency has doubled since Friday's release, yet the Lakebase Metrics page shows a compute that is barely working, and the queries themselves finish in a couple of milliseconds. Nobody touched the schema. What changed is a small refactoring that now opens a fresh database connection for every request.

This kind of incident is common, and it is rarely about query plans. When an application talks to Postgres, the bottleneck is often the connection, not the query: an application that connects for every request, a pool that is too small for the traffic or too large for the compute, a transaction that someone forgot to commit and that holds a connection for minutes. The database is fine. The way you reach it is not.

Lakebase gives you three ways to reach your database: connect directly to the compute, go through the built-in connection pooler, or keep a pool of connections inside your application. Each one moves the bottleneck to a different place, and each one needs a different fix. This series walks through all of them in three parts:

1. **Is it the database, or the connections?** (this post): the three ways in, what a connection costs, how many you can open, and a diagnostic toolkit to find out who uses your connections and why.
2. **Direct connections and the built-in pooler**: the two connection modes that Lakebase gives you out of the box, how each one fails, and how to fix it.
3. **Application pooling, and choosing the right strategy**: a SQLAlchemy pool that rotates OAuth tokens on its own, experiments that show how to size it, and a decision tree to pick the right approach for each workload.

In this first post, we lay the foundations and build the instruments. We draw the map of the three ways in, put numbers on what a connection costs and on how many connections a compute really accepts, and then assemble a diagnostic toolkit: the Lakebase App, SQL on the live database, and the Lakebase system tables for history.

Everything in this series was tested. We built a small Lakebase project, broke it on purpose in every way we describe, and measured what happened. Every code sample ran against that project before publication.

**About the numbers.** Unless stated otherwise, figures come from a test project in AWS eu-central-1 (Postgres 17.11, computes of 0.5 CU and 1 CU), measured in November 2026 from Databricks serverless compute in the same region. Figures taken from the Lakebase documentation are labeled as such. Your numbers will differ with your region, compute size and network path. The method is what carries over.

## Three ways in

Before looking for a bottleneck, we need a map of the roads that lead to the database. A client can reach a Lakebase database in three ways.

**1. Direct connection.** The client connects to the compute endpoint host shown in the Connect dialog (for example `ep-xxxx.database.eu-central-1.cloud.databricks.com`). Each client connection is one Postgres backend process for its whole life. It works with OAuth tokens (Databricks users, service principals, groups) and with native Postgres passwords.

**2. Lakebase connection pooling.** The client connects to the pooler host, the same name with `-pooler` after the endpoint ID (for example `ep-xxxx-pooler.database.eu-central-1.cloud.databricks.com`). A built-in PgBouncer in transaction mode accepts up to 10,000 client connections and lends a Postgres backend to a client only for the duration of a transaction. It works with native Postgres password roles and with the OAuth tokens of Databricks users and service principals, as long as the token comes from the Lakebase App or the database credential API. Group roles and a few other kinds of OAuth tokens still need a direct connection, as part 2 explains.

**3. Application pooling.** The application keeps a set of open connections and lends them to its request handlers: SQLAlchemy, HikariCP, node-postgres, pgxpool and so on. The pool lives in your process. It can point at the direct host or at the pooler host, with an OAuth token or a password role.

![Comparison of the three ways in (direct connection, Lakebase connection pooling, application pool): host, authentication, Postgres backends used, client connections accepted, session features, connection setup cost](images/p1-connection-modes.png)

The last row of that table hints at the first big difference between the three modes: what you pay each time you connect. Let's put numbers on it.

## What a connection really costs

A query on an open connection is cheap. Opening the connection is not. We timed each pattern 50 times from serverless compute in the same region as the Lakebase project and kept the median:

![Median cost per operation: select 1 on an open direct connection 1.8 ms, on an open pooler connection 3.6 ms; open, select 1 and close: direct 51 ms, pooler with a password role 49 ms, pooler with an OAuth token about 300 ms; generate an OAuth token 62 ms; token plus direct connection 124 ms](images/p1-connection-costs.png)

The gap grows with distance. From a laptop in France to the same Frankfurt project, a new connection took 283 ms, against 28 ms for a query on an open connection.

**OAuth logins through the pooler are the outlier.** When clients connected one at a time, each OAuth login through the pooler took about 300 ms in most of our runs (170 to 335 ms), six times a password login through the same pooler, while OAuth logins on the direct host stayed around 50 ms. The delay vanished under concurrency: with 8 clients connecting at once, the median OAuth login through the pooler fell to 43 ms, and 32 clients reached 251 logins per second, against 338 with a password role and 95 on the direct host, where every login starts a Postgres process on the 0.5 CU compute. It looks like a fixed wait in the pooler's OAuth login path rather than work, so it may change. Measure it on your own project before you design around it.

Three conclusions shape the rest of this series:

- **Opening a connection costs 25 to 30 times a simple query** (TCP, TLS, authentication, backend start). An application that connects per request pays that price on every request. If it also fetches a new OAuth token for each connection, the cost more than doubles.
- **The pooler does not make connecting cheaper.** TLS and authentication still happen, against PgBouncer instead of Postgres. What the pooler saves is Postgres backends. It fixes a *connection count* problem, not a *connection latency* problem. Only reuse on the client side, in other words an application pool, removes the per-request setup cost.
- **The pooler adds a hop**: about 1.8 ms per round trip in our test.

Cost is one side of the problem. The other side is supply: every compute accepts a limited number of connections, and that limit is lower than you might think.

## Know your connection budget

Each compute size comes with a connection limit. According to the Lakebase documentation:

![Max connections per compute size: 0.5 CU 105, 1 CU 218, 2 CU 443, 4 CU 894, 8 CU 1,795, 16 CU 3,597, 24 CU and above 3,993](images/p1-max-connections.png)

Autoscaling adds a twist. The documentation says the limit is set by the smaller of the maximum CU and 8 times the minimum CU, so a 0.5 to 8 CU range gets the limit of a 4 CU compute, not an 8 CU one. We checked: `SHOW max_connections` returned 901 for a 0.5 to 8 CU range (894 plus the reserved slots described below) and 1,802 for a 2 to 8 CU range. If you raise the maximum CU to get more connections, raise the minimum too.

Two more details reduce the number you can really use:

- `SHOW max_connections` returns 112 on a 0.5 CU compute and 225 on a 1 CU compute: the table value plus 7 slots reserved for superusers (`superuser_reserved_connections`). Your roles are not superusers, so those 7 slots are not yours.
- The platform runs about five monitoring sessions (role `cloud_admin`) that use regular slots.

On the 0.5 CU compute, we could open exactly **100** connections before the next one failed with:

```
ERROR:  remaining connection slots are reserved for roles with the SUPERUSER attribute
```

The connection pooling page of the documentation quotes slightly different figures (1,678 at 8 CU, 3,357 at 16 CU), while our measurements matched the sizing table above. Either way, measure your real headroom rather than trusting a table. This query does it, and it is the first entry of the toolkit we build later in this post:

```sql
-- Q1. Connection budget: how many slots are left for your applications?
SELECT current_setting('max_connections')::int                AS max_connections,
       current_setting('superuser_reserved_connections')::int AS reserved,
       count(*) FILTER (WHERE r.rolsuper)                      AS platform_sessions,
       count(*) FILTER (WHERE NOT r.rolsuper)                  AS your_sessions,
       current_setting('max_connections')::int
         - current_setting('superuser_reserved_connections')::int
         - count(*)                                            AS still_available
FROM pg_stat_activity a
JOIN pg_roles r ON r.oid = a.usesysid
WHERE a.backend_type = 'client backend';
```

```
 max_connections | reserved | platform_sessions | your_sessions | still_available
-----------------+----------+-------------------+---------------+-----------------
             112 |        7 |                 5 |             3 |              97
```

A sound rule: everything that can connect at peak (every application pool at its maximum, workers, jobs, BI tools, admin sessions, migrations) should fit in about 80% of `still_available`, measured on an idle compute.

Knowing the limit tells you where the wall is. It does not tell you who is pushing you toward it, or why. For that, you need instruments.

## A diagnostic toolkit

Connection problems rarely announce themselves as connection problems. They show up as slow requests, timeouts, or a vague feeling that "the database is slow". Three sets of instruments help you trace them back to their cause: the Lakebase App for a quick look, SQL on the live database for the details, and the Lakebase system tables for what happened while nobody was watching. A fourth instrument, often forgotten, lives in your application. We finish with a table that maps symptoms to their likely causes, which the rest of the series explores one connection mode at a time.

### In the Lakebase App

Start with the dashboards. They take seconds to read and often point you in the right direction:

- **Monitoring > Metrics, "Postgres connections count"** shows Active, Idle, Total and Max. Total close to Max means you are about to hit the ceiling. Many Idle connections mean pools that are larger than needed, or leaked connections. Active consistently high means the database itself is busy: look at CPU next.
- **Monitoring > Active queries** lists running queries with their duration (from `pg_stat_activity`).
- **Monitoring > Insights** ([turned on in the project settings](https://docs.databricks.com/aws/en/oltp/projects/observability-ai-insights)) is a background agent that reviews the project's telemetry and reports issues with evidence and recommendations. The example in the documentation is a connection problem: an idle-in-transaction session that held row locks and blocked other updates.

### In SQL

When the dashboard tells you that something is wrong, SQL tells you who is involved and why. Run these queries with any client connected directly to the endpoint (not through the pooler). They only read `pg_stat_activity` and `pg_stat_database`, and they pick up where Q1 left off:

```sql
-- Q2. Who holds the connections, and in which state?
SELECT usename, application_name, state, count(*) AS sessions,
       max(now() - state_change)  AS longest_in_state,
       max(now() - backend_start) AS oldest_connection
FROM pg_stat_activity
WHERE backend_type = 'client backend' AND usename <> 'cloud_admin'
GROUP BY 1, 2, 3
ORDER BY sessions DESC;

-- Q3. Sessions holding a transaction open while doing nothing.
SELECT pid, usename, application_name,
       now() - xact_start   AS transaction_age,
       now() - state_change AS idle_for,
       left(query, 60)      AS last_statement
FROM pg_stat_activity
WHERE state LIKE 'idle in transaction%'
ORDER BY transaction_age DESC;

-- Q4. What are the active sessions waiting on? (NULL wait = running on CPU)
SELECT coalesce(wait_event_type, 'CPU') AS wait_type, wait_event, count(*)
FROM pg_stat_activity
WHERE state = 'active' AND backend_type = 'client backend'
  AND pid <> pg_backend_pid()
GROUP BY 1, 2
ORDER BY 3 DESC;

-- Q5. Since the last statistics reset: how busy are sessions?
SELECT sessions, sessions_abandoned, sessions_fatal, sessions_killed,
       round((active_time / nullif(session_time, 0) * 100)::numeric, 1)
         AS pct_time_active,
       round((idle_in_transaction_time / nullif(session_time, 0) * 100)::numeric, 1)
         AS pct_time_idle_in_xact
FROM pg_stat_database
WHERE datname = current_database();
```

When sessions pile up, check whether they are waiting on each other. A blocked session keeps its connection (and, through the pooler, its server connection) for as long as it waits:

```sql
-- Q6. Who is blocking whom? Blocked sessions keep their connection while they wait.
SELECT blocked.pid                    AS blocked_pid,
       blocked.application_name       AS blocked_app,
       now() - blocked.query_start    AS waiting_for,
       blocker.pid                    AS blocking_pid,
       blocker.application_name       AS blocking_app,
       blocker.state                  AS blocking_state,
       now() - blocker.xact_start     AS blocking_xact_age
FROM pg_stat_activity blocked
JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS b(pid) ON true
JOIN pg_stat_activity blocker ON blocker.pid = b.pid
ORDER BY waiting_for DESC;
```

Finally, a short psql script measures connection churn, the number of new sessions per second:

```sql
-- New sessions per second over a 30-second window (connection churn).
SELECT sessions AS s0, clock_timestamp() AS t0
FROM pg_stat_database WHERE datname = current_database() \gset
SELECT pg_sleep(30) \g /dev/null
SELECT round(((sessions - :s0)
       / extract(epoch FROM clock_timestamp() - :'t0'::timestamptz))::numeric, 1)
       AS new_sessions_per_sec
FROM pg_stat_database WHERE datname = current_database();
```

Here is how to read them:

- **Q2**: many `idle` sessions from one application mean that its pool is larger than its traffic. An `oldest_connection` of a few seconds across the board means that connections are not reused (churn). Many `idle in transaction` sessions are a red flag, especially through the pooler, as part 2 of this series shows.
- **Q3**: an idle transaction holds a backend and its locks. Lakebase sets `idle_in_transaction_session_timeout` to 5 minutes by default, so such sessions are eventually killed, but five minutes is a long time for a web request.
- **Q4**: if most active sessions are on CPU, the compute is the bottleneck. Adding connections will not help, while a larger compute or better queries will. `Lock` waits point to contention between transactions, not to connections.
- **Q5**: `sessions_fatal` grows when sessions end on a fatal error, which includes sessions killed by the idle-in-transaction timeout. A low `pct_time_active` means most connected time is idle: pools are oversized.
- **Q6**: one `idle in transaction` blocker can hold a whole queue of blocked sessions, each one holding a connection. In our test, a session left `idle in transaction` after an `UPDATE` blocked the next `UPDATE` of the same row, and Q6 showed both applications by name. Fix the blocker, not the queue.
- **Churn**: on an idle compute, the rate is 0 (the platform's monitoring sessions stay connected). A sustained rate of several new sessions per second, beyond your known jobs, is a strong sign that something connects per request.

Two traps are worth knowing before you draw conclusions from `pg_stat_activity` on Lakebase:

- `client_addr` shows an internal address of the Lakebase proxy, not your client. You cannot use it to find which host opened a connection. **Set `application_name` in every client.**
- Through the pooler, a server connection shows the `application_name` of the client that last used it. While a client holds it, you see the right name. Once released, an idle server connection keeps the last client's name, or `pgbouncer` if no named client has used it yet. Count active and idle-in-transaction sessions by application rather than idle ones, and give each application its own role if you need clean attribution and separate limits.

One more test isolates the pooler. When a problem shows up through the pooler (an unexpected setting, a missing temporary table or prepared statement, new connections failing), connect directly with the same role and repeat. If the direct connection behaves, the cause is on the pooled path.

### History: Lakebase system tables

Everything above shows the present. A bottleneck that happened at 3 a.m. needs history, and this is where the Lakebase system tables come in. With **[Lakebase Observability in System Tables](https://docs.databricks.com/aws/en/oltp/projects/observability-telemetry-reference)** turned on by a workspace admin, Lakebase writes telemetry into the `system.lakebase` schema, kept for 7 days and queried from Databricks SQL. By default, users who are both account admin and metastore admin can read it, and anyone who can read the schema sees every project of the account. The tables are keyed by project UID rather than by name, so start by getting it:

```bash
databricks postgres get-project projects/<project> -o json | jq -r '.uid'
```

Five queries cover connection bottlenecks. Replace `<project-uid>` with the value above. The first one compares connections with the limit, minute by minute:

```sql
-- H1. Peak connections per minute against the compute's limit
WITH conns AS (
  SELECT endpoint_id, ts, sum(numbackends) AS backends
  FROM system.lakebase.database_gauges
  WHERE project_id = '<project-uid>' AND ts > current_timestamp() - INTERVAL 1 DAY
  GROUP BY endpoint_id, ts
),
lim AS (
  SELECT endpoint_id, date_trunc('MINUTE', ts) AS minute,
         max(max_connections) AS max_connections
  FROM system.lakebase.compute_gauges
  WHERE project_id = '<project-uid>' AND ts > current_timestamp() - INTERVAL 1 DAY
  GROUP BY ALL
)
SELECT c.endpoint_id, date_trunc('MINUTE', c.ts) AS minute,
       max(c.backends) AS peak_connections, max(l.max_connections) AS max_connections,
       round(100 * max(c.backends) / max(l.max_connections), 1) AS pct_of_limit
FROM conns c
LEFT JOIN lim l ON l.endpoint_id = c.endpoint_id AND l.minute = date_trunc('MINUTE', c.ts)
GROUP BY ALL
ORDER BY minute;
```

The second one counts new, failed and killed sessions, which exposes churn and timeouts:

```sql
-- H2. New, failed and killed sessions per minute (connection churn)
SELECT endpoint_id, date_trunc('MINUTE', ts) AS minute,
       sum(sessions_established) AS new_sessions,
       sum(sessions_fatal)       AS ended_on_fatal_error,
       sum(sessions_killed)      AS killed,
       round(100 * sum(idle_in_transaction_time_ms) / nullif(sum(session_time_ms), 0), 1)
         AS pct_time_idle_in_xact
FROM system.lakebase.database_counters
WHERE project_id = '<project-uid>' AND ts > current_timestamp() - INTERVAL 1 DAY
GROUP BY ALL
ORDER BY minute;
```

The third one looks inside sessions: how many were running, how many sat in an open transaction, and how old the oldest transaction was:

```sql
-- H3. Sessions inside a transaction, per minute (backend_state 2 = active,
--     3 = idle in transaction, 5 = idle in transaction, aborted)
WITH per_sample AS (
  SELECT endpoint_id, ts,
         count_if(backend_state = 2)       AS active,
         count_if(backend_state IN (3, 5)) AS idle_in_xact,
         max(xact_age_ms)                  AS oldest_xact_ms
  FROM system.lakebase.active_session_history
  WHERE project_id = '<project-uid>' AND backend_type = 1
    AND ts > current_timestamp() - INTERVAL 1 DAY
  GROUP BY endpoint_id, ts
)
SELECT endpoint_id, date_trunc('MINUTE', ts) AS minute,
       max(active) AS peak_active, max(idle_in_xact) AS peak_idle_in_xact,
       round(max(oldest_xact_ms) / 1000) AS oldest_xact_s
FROM per_sample
GROUP BY ALL
ORDER BY minute;
```

The fourth one tells you what active sessions were waiting on:

```sql
-- H4. What active sessions spent their time on (empty wait = running on CPU)
SELECT coalesce(nullif(wait_event_type, ''), 'CPU') AS wait_type,
       coalesce(nullif(wait_event, ''), '-')        AS wait_event,
       count(*)                                     AS samples
FROM system.lakebase.active_session_history
WHERE project_id = '<project-uid>' AND backend_type = 1 AND backend_state = 2
  AND ts > current_timestamp() - INTERVAL 1 DAY
GROUP BY ALL
ORDER BY samples DESC;
```

And the last one shows how much CPU the compute used, which separates a busy database from a connection problem:

```sql
-- H5. CPU used per 30-second interval, against the CPUs the compute reports
SELECT k.endpoint_id, k.ts,
       round(k.host_cpu_seconds
             / (unix_timestamp(k.ts) - unix_timestamp(k.previous_ts)), 2) AS cpus_used,
       g.host_logical_cpus
FROM system.lakebase.compute_counters k
LEFT JOIN system.lakebase.compute_gauges g
       ON g.endpoint_id = k.endpoint_id AND g.ts = k.ts
WHERE k.project_id = '<project-uid>' AND k.ts > current_timestamp() - INTERVAL 1 DAY
ORDER BY k.ts;
```

Running them after our tests taught us a few things:

- They tell the story after the fact. H1 showed one of our pooler tests at 203 of 225 connections (90.2%), and H3 showed the minutes when 100 sessions sat `idle in transaction` with the oldest transaction at 300 seconds, the 5-minute default timeout. H2's `ended_on_fatal_error` matched `pg_stat_database.sessions_fatal` exactly.
- The `_counters` tables hold the change over each 30-second interval (`ts - previous_ts`), so summing them per minute gives rates directly.
- `active_session_history` samples only non-idle sessions, and in our runs a sample never held more than 100 of them. Use it for patterns (states, waits, transaction age), and `database_gauges` for connection totals.
- `backend_state` is a number: 2 is active, 3 is idle in transaction, 5 is idle in transaction (aborted). `backend_type` 1 is a client backend.
- H5 put a number on a connection storm, as part 2 of this series shows: 0.96 CPU used out of the 1 CPU the compute reports.

### In the application

One blind spot remains, and the database cannot help with it: Postgres never sees a request that is waiting for a connection inside your application. Instrument the pool itself: time to get a connection (p95 and max, not the average), pool timeouts, and the ratio of physical connections opened to connections borrowed. Part 3 of this series shows how to do it with SQLAlchemy.

### Symptoms and likely causes

Here is how the signals map to causes. Keep this table at hand: the next two posts explain each row in detail.

![Symptoms and likely causes: twelve symptoms, each with its likely bottleneck and the first fix to try](images/p1-symptoms.png)

## What's next

Let's recap what we covered in this first post:

- **Three ways in.** A client reaches Lakebase directly, through the built-in pooler, or through a pool inside the application.
- **The price of a connection.** Opening one costs 25 to 30 times a simple query, and generating an OAuth token for each connection more than doubles that. The pooler reduces the number of Postgres backends, not the cost of connecting, and an OAuth login through it took about 300 ms in our runs.
- **The real budget.** The connection limit you can use is lower than the documented one: 7 slots are reserved for superusers, a few are used by the platform, and autoscaling caps the limit at 8 times the minimum CU. Q1 tells you what is really left.
- **The toolkit.** The Lakebase App and Insights for a first look, queries Q2 to Q6 and a churn script on the live database, five history queries on the Lakebase system tables, and instrumentation inside the application. Two traps to remember: `client_addr` is not your client, and pooled connections carry the name of their last user.

The symptoms table above is a map. In **part 2**, we start walking the territory with the two connection modes that Lakebase provides. We look at direct connections first: the connection ceiling, the cost of connecting per request (including a connection storm that used all the CPU of our test compute), and idle sessions that hold slots for nothing. Then we turn to the built-in pooler, which lets one compute serve thousands of clients, and to the three traps it sets for applications that hold transactions open or depend on session state.

## How we tested

These are the conditions behind every number and code sample of the series:

- Lakebase Autoscaling project in AWS eu-central-1, Postgres 17.11, fixed-size computes of 0.5 CU and 1 CU.
- Clients: Databricks serverless compute (environment version 4, Python 3.12) for latency and load figures; a macOS laptop for functional tests.
- Databricks CLI 1.21.0, databricks-sdk 0.166.0, SQLAlchemy 2.1.8, psycopg 3.3.8 on the laptop and 3.2.10 on serverless (3.3.8 aborted at import on serverless environment version 4 in our runs).
- [Lakebase Observability in System Tables](https://docs.databricks.com/aws/en/oltp/projects/observability-telemetry-reference) enabled on the test workspace for the history queries.
- Limits and pooler configuration checked against the Lakebase documentation pages on computes, connection pooling, authentication, Postgres roles, metrics, Insights and system tables, last on November 25, 2026, when we also reran the pooler tests with OAuth tokens.
