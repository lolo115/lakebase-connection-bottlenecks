| | Direct | Lakebase connection pooling | Application pool |
|---|---|---|---|
| Best for | Jobs, notebooks, migrations, admin, session features | Many short-lived or uncontrolled clients | Long-lived services and apps |
| Authentication | OAuth or password | Password roles, OAuth for users and service principals | OAuth or password |
| Main bottleneck | Connection ceiling, setup cost per connect | Pool drained by long or idle transactions; one role taking all backends | Pool too small (wait), too large (CPU), overflow churn, multiplied by instances |
| How you see it | `remaining connection slots...`, Q1, Q2, churn, H1, H2, H5 | Q2, Q3, Q6 and H3 on the pooled role, client latency with low query time | Pool wait p95, timeouts, churn ratio, Q4, H4 |
| First fix | Reuse connections, close idle ones | Autocommit and short transactions, `ALTER ROLE ... SET` timeouts, `CONNECTION LIMIT` per role | Size from the work, small overflow, budget across instances |
| Cannot fix | Per-connect latency | Per-connect latency, more concurrent transactions than the compute allows | A compute that is out of CPU |
