---
title: "Connection bottlenecks in Lakebase Postgres, part 3: Application pooling, and choosing the right strategy"
tags:
  - PostgreSQL
  - Lakebase
  - Databricks
  - SQLAlchemy
  - Connection Pooling
---
# Connection bottlenecks in Lakebase Postgres, part 3: Application pooling, and choosing the right strategy

This is the last post of the series, so let's look back at the road we covered. Part 1 put numbers on the problem: opening a connection costs 25 to 30 times a simple query, and the connection budget you can really use is lower than the documented one. It also built the diagnostic toolkit we have relied on since: the Lakebase App, SQL queries Q1 to Q6, a churn script, history queries H1 to H5 on the Lakebase system tables, and a symptoms table. Part 2 looked at the two connection modes that Lakebase provides. Direct connections fail on the connection ceiling, on the cost of connecting per request, and on idle sessions. The built-in pooler lets hundreds of clients share a single backend, but open transactions drain it, one pooled role can starve the others, and session state leaks from one client to the next.

The pooler solved the connection count problem, but each client still pays the full cost of connecting every time: about 49 ms with a password, and about 300 ms with an OAuth token when clients connect one at a time. For long-lived applications, the better tool lives in your own process. An application pool keeps a few connections open and lends them to request handlers, so connection setup happens once, not on every request. And because your code opens each physical connection, it can supply an OAuth token at that moment. That makes application pooling the natural choice for web APIs, services, workers and Databricks Apps, whose service principals authenticate with OAuth.

In this post, we build a SQLAlchemy engine that pools connections and rotates OAuth tokens on its own, instrument it, and run three experiments that show what a pool that is too small, too bursty or simply too large looks like. We turn the results into sizing rules, combine the application pool with the built-in pooler, and list the equivalent settings in other languages. Finally, we put the three connection modes side by side in a decision tree and a summary table.

**About the numbers.** As in the whole series, figures come from a test project in AWS eu-central-1 (Postgres 17.11, computes of 0.5 CU and 1 CU), measured in November 2026 from Databricks serverless compute in the same region, and every code sample ran against it.

## Application pooling

### When an application pool fits

An application pool is the right tool when you own a long-lived process: a web API, a Databricks App, a service, a worker. It is the only option that removes the per-request setup cost, and it works with OAuth tokens and password roles alike.

### A SQLAlchemy engine with OAuth token rotation

Here is a SQLAlchemy engine that does both jobs: it pools connections, and it supplies a fresh OAuth token whenever it opens a new one.

```python
"""SQLAlchemy engine for Lakebase: application-side pool + OAuth token rotation."""
import os
import threading
import time

from databricks.sdk import WorkspaceClient
from sqlalchemy import create_engine, event

# projects/<project>/branches/<branch>/endpoints/<endpoint>
ENDPOINT = os.environ["LAKEBASE_ENDPOINT"]
DATABASE = os.environ.get("PGDATABASE", "databricks_postgres")

w = WorkspaceClient()
host = w.postgres.get_endpoint(name=ENDPOINT).status.hosts.host
user = os.environ.get("PGUSER") or w.current_user.me().user_name

class LakebaseToken:
    """Caches the OAuth token and renews it a few minutes before it expires."""

    def __init__(self, endpoint: str, margin_s: int = 300):
        self.endpoint, self.margin_s = endpoint, margin_s
        self._token, self._expires_at = None, 0.0
        self._lock = threading.Lock()

    def get(self) -> str:
        with self._lock:
            if time.time() > self._expires_at - self.margin_s:
                cred = w.postgres.generate_database_credential(endpoint=self.endpoint)
                self._token, self._expires_at = cred.token, cred.expire_time.seconds
            return self._token

token = LakebaseToken(ENDPOINT)

engine = create_engine(
    f"postgresql+psycopg://{host}:5432/{DATABASE}",
    connect_args={"user": user, "sslmode": "require",
                  "application_name": "orders-api"},
    # connections kept open between requests
    pool_size=int(os.environ.get("POOL_SIZE", 10)),
    # extra connections allowed during bursts, closed when returned
    max_overflow=int(os.environ.get("POOL_MAX_OVERFLOW", 5)),
    # seconds a request waits for a free connection before failing
    pool_timeout=float(os.environ.get("POOL_TIMEOUT", 5)),
    pool_recycle=3600,   # replace connections after 1 hour
    pool_pre_ping=True,  # test a connection before use (restart, scale to zero)
)

@event.listens_for(engine, "do_connect")
def _inject_token(dialect, conn_rec, cargs, cparams):
    # Runs only when the pool opens a new physical connection.
    cparams["password"] = token.get()
```

What each part does:

- The `do_connect` hook runs only when the pool opens a physical connection, so the token is fetched about once an hour at most, not per request. Because Lakebase checks the token only at login, connections opened with a token keep working after it expires.
- `pool_size` connections stay open. `max_overflow` allows temporary extra connections that are closed when they are returned to a full pool. `pool_timeout` is how long a request waits before it gets an error.
- `pool_pre_ping` sends a lightweight check before each checkout, so connections broken by a compute restart or scale to zero are replaced instead of failing the request. It costs one round trip (about 2 ms in the same region).
- `pool_recycle` replaces connections after an hour, well below the 24-hour idle and 3-day maximum connection lifetimes documented for Lakebase.
- The pool settings come from environment variables, so that each deployment can be sized without a code change.
- On Databricks Apps, the Postgres role of the app's service principal is named after its client ID: make sure `PGUSER` holds that value and `LAKEBASE_ENDPOINT` the endpoint path, and pin a recent `databricks-sdk` in `requirements.txt` so that `w.postgres` is available. Keep generating the token with `generate_database_credential`, as the engine above does: the workspace token that the service principal gets from its client ID and secret works on a direct connection, but the pooler refuses it.

### Instrumenting the pool

A pool has one big blind spot, as we saw in part 1: Postgres never sees a request that is waiting for a connection in your process. A few SQLAlchemy events are enough to measure it:

```python
"""Pool instrumentation: wait time, utilization and connection churn."""
import logging
import time
from contextlib import contextmanager

from sqlalchemy import event

from lakebase_engine import engine

log = logging.getLogger("lakebase.pool")
stats = {"physical_connects": 0, "checkouts": 0, "slow_checkouts": 0}

@event.listens_for(engine, "connect")
def _on_connect(dbapi_conn, conn_rec):
    stats["physical_connects"] += 1   # a new TLS session + authentication on Lakebase

@event.listens_for(engine, "checkout")
def _on_checkout(dbapi_conn, conn_rec, conn_proxy):
    stats["checkouts"] += 1           # a request borrowed a connection from the pool

@contextmanager
def db_connection(slow_ms: float = 20):
    """Borrow a connection and log when the request had to wait for it."""
    t0 = time.perf_counter()
    with engine.connect() as conn:
        waited_ms = (time.perf_counter() - t0) * 1000
        if waited_ms > slow_ms:
            stats["slow_checkouts"] += 1
            log.warning("waited %.0f ms for a connection | %s",
                        waited_ms, engine.pool.status())
        yield conn

def pool_report() -> dict:
    p = engine.pool
    return {
        "pool_size": p.size(),
        "open": p.checkedin() + p.checkedout(),
        "in_use": p.checkedout(),
        "overflow_in_use": max(p.overflow(), 0),
        "churn_ratio": round(stats["physical_connects"] / max(stats["checkouts"], 1), 3),
        **stats,
    }
```

Request handlers use `with db_connection() as conn:` instead of `engine.connect()`, and `pool_report()` goes to your metrics system. The measured wait includes the pre-ping round trip, so set `slow_ms` well above your network round trip.

### Reading the signals: three experiments

To see what these signals look like in practice, we drove the engine with a small load generator (listed in the appendix at the end of this post): request handlers in threads, each borrowing a connection through `db_connection()` and running one query. We changed one setting at a time, running from serverless compute in the same region against the 0.5 CU compute.

**Experiment 1: pool size and timeout.** The first question is the obvious one: what happens when the pool is too small? We ran 40 concurrent handlers and 400 requests, each running `select pg_sleep(0.1)` (a query that waits without using CPU).

![Experiment 1: pool_size=5 gives 43 requests/s with a 8,662 ms wait p95; adding pool_timeout=0.5 fails 245 of 400 requests; max_overflow=35 gives 266 requests/s; pool_size=40 gives 282 requests/s](images/p3-experiment-1-pool-size.png)

Query time stayed at 106 ms in every run: **a pool that is too small shows up as wait time, not as slow queries.** Postgres looks idle while users wait. Look also at the median: it stayed at 3 ms while p95 reached 8.7 seconds. The requests that waited were the 35 handlers that queued at the start. They waited for almost the whole run, while the 5 handlers holding a connection kept getting it back as soon as they returned it. A saturated pool does not slow every request a little; it makes some requests wait a very long time. Watch the tail and the count of slow checkouts, never the average. The p95 of about 200 ms in the last two rows is simply the cost of opening the 40 connections at start-up.

With `pool_timeout=0.5`, waiting turns into errors:

```
TimeoutError: QueuePool limit of size 5 overflow 0 reached, connection timed out, timeout 0.50
```

Choose deliberately: failing fast sheds load and protects the database, while waiting hides the problem behind latency.

**Experiment 2: overflow under bursty traffic.** The third row of the previous table makes `max_overflow` look like a free lunch. Real traffic comes in bursts, though, so we sent the same query in 10 bursts of 40 concurrent requests, separated by one-second pauses.

![Experiment 2, bursty traffic: pool_size=5 with max_overflow=35 gives 97 requests/s and opens 355 physical connections for 400 requests (churn ratio 0.89); pool_size=40 gives 244 requests/s and opens 40 (churn ratio 0.10)](images/p3-experiment-2-overflow.png)

Overflow connections are closed when they are returned to a pool that already holds `pool_size` idle connections, so every burst opened them again. `max_overflow` turned into connection churn, a 154 ms median wait, and less than half the throughput. Keep `max_overflow` for rare spikes, and size `pool_size` for the normal peak.

**Experiment 3: a bigger pool does not create CPU.** If a larger pool helped in the first two experiments, why not make it huge? Because those queries were waiting, not working. We ran 32 concurrent handlers with a CPU-bound query (`select count(*) from generate_series(1, 300000)`) and grew the pool:

![Experiment 3, CPU-bound query: throughput stays between 15 and 18 requests/s from pool_size 1 to 32 while the query p50 grows from 61 ms to 1,846 ms](images/p3-experiment-3-cpu-bound.png)

Throughput stopped growing at two connections. Beyond that, each doubling of the pool doubled the query time: the queue simply moved from the application pool into the Postgres CPU. Q4 from part 1 shows this case as active sessions on CPU, and the Metrics page shows CPU at its maximum. The fix is a larger compute or cheaper queries, not more connections.

### Sizing an application pool

These experiments translate into four rules for sizing a pool:

1. **Start from the work, not from the number of threads.** The number of connections busy on average is the request rate times the time each request holds a connection (Little's law). 200 requests per second holding a connection for 20 ms need 4 connections on average. Size `pool_size` for the normal peak, about twice that, and keep `max_overflow` small.
2. **Check that the compute can serve it.** For CPU-bound work, a common rule of thumb is 2 to 4 concurrently active connections per CPU of the compute, and `compute_gauges.host_logical_cpus` in the system tables reports that number (1 for both our 0.5 CU and 1 CU computes; experiment 3 stopped gaining at 2 connections). If Q4 or H4 shows active sessions on CPU and throughput no longer grows with the pool, stop growing the pool.
3. **Multiply by the number of instances.** The total is instances × (`pool_size` + `max_overflow`), plus jobs, BI tools and admin sessions. Six replicas with `pool_size=10, max_overflow=5` can open 90 connections: that fits a 1 CU compute, but leaves only about 10 slots for everything else on a 0.5 CU compute (part 1 explains why the usable budget there is 100).
4. **When the multiplication does not fit**, shrink the pools first (the Metrics page usually shows many more idle than active connections), then consider the pooler behind the application pools, and only then a larger compute.

### Application pool and Lakebase pooler together

Rule 4 points to an option we have not covered yet: the two kinds of pooling are not exclusive. When many replicas each need a pool, point the pools at the pooler host. Each replica keeps a few cheap client connections to PgBouncer, and PgBouncer shares the backends across replicas. With OAuth, the engine above works as it is once its host line reads `status.hosts.read_write_pooled_host` instead of `status.hosts.host`. With a password role, the engine gets even simpler:

```python
"""SQLAlchemy engine pointed at the Lakebase built-in pooler (native password role)."""
import os

from sqlalchemy import create_engine

engine = create_engine(
    "postgresql+psycopg://",
    connect_args={
        "host": os.environ["LAKEBASE_POOLER_HOST"],  # <endpoint-id>-pooler.<region>...
        "dbname": os.environ.get("PGDATABASE", "databricks_postgres"),
        "user": os.environ["LAKEBASE_APP_ROLE"],
        "password": os.environ["LAKEBASE_APP_PASSWORD"],  # from your secret store
        "sslmode": "require",
        "application_name": "orders-api",
    },
    pool_size=5,         # client-side connections to PgBouncer, kept open
    max_overflow=5,
    pool_timeout=5,
    pool_recycle=3600,
    pool_pre_ping=True,
)
```

To make sure the combination is safe, we ran 400 requests with 10 concurrent handlers, each running the same parameterized query 10 times, so that psycopg switches to prepared statements after five executions. All 4,000 queries succeeded through PgBouncer, and they did again when we reran the test with the OAuth engine pointed at the pooler. Keep the application pool even in front of the pooler: reconnecting to PgBouncer costs about 49 ms with a password and about 300 ms with an OAuth token, against 3.6 ms for a query on an open pooler connection. The transaction-mode rules from part 2 still apply.

### Other languages and frameworks

Nothing here is specific to Python or SQLAlchemy. The same design works everywhere: a pool in the process, a fresh token supplied only when a new physical connection is opened, validation before use, and a bounded lifetime. Here is where to find the equivalent settings in other ecosystems:

![Application pools by language (psycopg_pool, asyncpg, Django, HikariCP, node-postgres, @databricks/lakebase, pgxpool, Npgsql): how each supplies a fresh OAuth token, and its size, wait and lifetime settings](images/p3-pools-by-language.png)

Other ecosystems have equivalent pools: ActiveRecord in Ruby on Rails, sqlx, deadpool-postgres and bb8 in Rust, Agroal in Quarkus. Prisma and most ORMs expose a connection limit. If a library cannot supply a new password per connection, use a password role, or put the token refresh in a custom connection factory.

We now have three tools, each one good at a different job: direct connections, the built-in pooler and application pools. Time to choose.

## Choosing the right connection strategy

Picking the right approach comes down to three questions. Does the workload need session state? Is it a long-lived process that you control? Can it log in through the pooler? The decision tree walks through them, and the summary table that follows recaps the bottlenecks, signals and fixes of each tool.

### Decision tree

```
Does the workload need session state?
(LISTEN/NOTIFY, advisory locks, temp tables, SET, SQL PREPARE, pg_dump, migrations)
├── Yes ─> DIRECT connection
│          (behind an application pool if the process is long-lived)
└── No
    │
    Is the client a long-lived process you control?
    (web API, Databricks App, service, worker)
    ├── Yes ─> APPLICATION POOL on the direct host, OAuth or password
    │          │
    │          Does instances x (pool_size + max_overflow) + jobs + admin
    │          fit in ~80% of the measured connection budget?
    │          ├── Yes ─> done. Watch pool wait p95 and Q4 (CPU).
    │          └── No ──> 1. shrink the pools
    │                     2. application pools on the POOLER host
    │                     3. larger compute
    │
    └── No (serverless functions, short-lived processes,
            many autoscaled replicas, connection per request)
        │
        Can it log in through the pooler? (password role, or a user or
        service principal with a token from the database credential API)
        ├── Yes ─> LAKEBASE CONNECTION POOLING
        │          short transactions, autocommit, role-level timeouts,
        │          one role per application with a CONNECTION LIMIT;
        │          with OAuth, mind the login cost (part 1)
        └── No (group role, workspace OAuth token, table permissions)
                   ─> DIRECT connection: cache the token, reuse connections
                   where the runtime allows, size the compute for peak connections
```

### Summary table

![Summary of direct connection, Lakebase connection pooling and application pool: best for, authentication, main bottleneck, how you see it, first fix, and what it cannot fix](images/p3-strategy-summary.png)

The table only tells half of the story without the signals behind it. When something looks wrong, go back to the symptoms table at the end of part 1: it maps each error message and each pattern in Q1 to Q6 and H1 to H5 to its likely cause, and points to the post of the series that explains the fix.

## Wrapping up the series

Connection bottlenecks hide well. The database looks idle while users wait for a connection, or looks busy while it mostly opens and closes sessions. Once you know where to look, though, they are easy to find: compare connections with the budget, check how long connections live and what they wait on, look back at the system tables when the problem happened overnight, and watch the pool from inside the application.

The fix then depends on the workload. Use direct connections for jobs, notebooks and anything that needs session state. Use an application pool for long-lived services, sized from the work rather than the thread count. Use the built-in pooler for the crowds of short-lived clients you cannot pool yourself, with short transactions and a connection limit on its role. And when none of this helps, look at the CPU: sometimes the bottleneck really is the database, and the right fix is a larger compute or a better query.

Thanks for following the series. Every number in it came from a real Lakebase project that we broke on purpose, and the conditions are listed at the end of part 1. Your numbers will differ, but the method carries over: measure the budget, find who holds the connections, and pick the tool that matches the workload.

## Appendix: reproduce the experiments

If you want to rerun these experiments on your own project, here is everything you need. Save the engine as `lakebase_engine.py`, the instrumentation as `pool_metrics.py`, and this load generator as `load_test.py` in the same directory:

```python
"""Load generator: WORKERS concurrent request handlers sharing the engine's pool."""
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import text

from pool_metrics import db_connection, pool_report

logging.getLogger("lakebase.pool").setLevel(os.environ.get("LOG_LEVEL", "ERROR"))
QUERY = text(os.environ.get("QUERY", "select pg_sleep(0.1)"))
WORKERS = int(os.environ.get("WORKERS", 40))
REQUESTS = int(os.environ.get("REQUESTS", 400))
BURST_PAUSE = float(os.environ.get("BURST_PAUSE", 0))  # >0: waves of WORKERS requests
waits, durations, errors = [], [], []

def handle_request(_):
    t0 = time.perf_counter()
    try:
        with db_connection() as conn:
            t1 = time.perf_counter()
            conn.execute(QUERY)
            durations.append((time.perf_counter() - t1) * 1000)
            waits.append((t1 - t0) * 1000)
    except Exception as e:
        errors.append(f"{type(e).__name__}: {str(e).splitlines()[0]}")

def p(values, q):
    values = sorted(values)
    return values[min(int(len(values) * q), len(values) - 1)] if values else 0

t0 = time.perf_counter()
with ThreadPoolExecutor(max_workers=WORKERS) as executor:
    if BURST_PAUSE:
        for _ in range(REQUESTS // WORKERS):
            list(executor.map(handle_request, range(WORKERS)))
            time.sleep(BURST_PAUSE)
    else:
        list(executor.map(handle_request, range(REQUESTS)))
elapsed = time.perf_counter() - t0 - BURST_PAUSE * (REQUESTS // WORKERS)
print(f"req/s={len(durations) / elapsed:.0f} errors={len(errors)} "
      f"wait_p50={p(waits, .5):.0f}ms wait_p95={p(waits, .95):.0f}ms "
      f"query_p50={p(durations, .5):.0f}ms query_p95={p(durations, .95):.0f}ms")
if errors:
    print("first error:", errors[0])
print(pool_report())
```

Run it from compute in the same region as the project (from far away, the network round trip dominates every number). Examples matching the experiments above:

```bash
export LAKEBASE_ENDPOINT=projects/<project>/branches/<branch>/endpoints/<endpoint>
# Experiment 1: small pool, then fail fast
POOL_SIZE=5 POOL_MAX_OVERFLOW=0 POOL_TIMEOUT=30 python load_test.py
POOL_SIZE=5 POOL_MAX_OVERFLOW=0 POOL_TIMEOUT=0.5 python load_test.py
# Experiment 2: overflow under bursty traffic
POOL_SIZE=5 POOL_MAX_OVERFLOW=35 POOL_TIMEOUT=30 BURST_PAUSE=1 python load_test.py
# Experiment 3: CPU-bound query (repeat with POOL_SIZE=1, 2, 4 ... 32)
POOL_SIZE=8 POOL_MAX_OVERFLOW=0 POOL_TIMEOUT=60 WORKERS=32 REQUESTS=320 \
  QUERY="select count(*) from generate_series(1, 300000)" python load_test.py
```

*Tested with databricks-sdk 0.166.0, SQLAlchemy 2.1.8 and psycopg 3.3.8 (laptop) or 3.2.10 (serverless), against Lakebase Postgres 17.11.*
