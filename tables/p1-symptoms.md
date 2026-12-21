| What you see | Likely bottleneck | First fix |
|---|---|---|
| `remaining connection slots are reserved for roles with the SUPERUSER attribute` at connect time | Connection ceiling of the compute | Find who holds connections (Q2), shrink pools, use the pooler for many-client workloads, or a larger compute |
| `This OAuth login is not supported with pooled connections` at connect time | A login the pooler does not accept: group role, workspace OAuth token, token with table permissions | A token from the database credential API, as the user or service principal, or the direct host |
| High request latency, low query time, `oldest_connection` of seconds, high churn | A connection per request | Application pool |
| OAuth logins through the pooler take hundreds of milliseconds, password or direct logins do not | OAuth login cost on the pooler | An application pool in front of the pooler, so that each client logs in once |
| `QueuePool limit of size N overflow M reached, connection timed out` (or the equivalent in your library) | Application pool too small, or connections held too long | Check query time first, then size the pool |
| Pool wait time high while compute CPU is at its maximum and Q4 shows CPU | Compute | Larger compute or better queries. Do not grow the pool |
| Pooler clients hang; one pooled role holds most backends, many `idle in transaction` | Pooler pool drained by open transactions | Short transactions, role-level timeouts |
| Direct connections refused while the pooler is busy | One pooled role took all the slots | `CONNECTION LIMIT` on the pooled role |
| Settings or temporary tables that seem to appear from another request | Transaction pooling semantics | Settings on the role or `SET LOCAL`, no session state through the pooler |
| Compute CPU at its maximum while H2 shows hundreds of new sessions per minute | Connection storm | Application pool, cached token |
| `could not fork new process for connection: Cannot allocate memory` | Compute memory exhausted by connections and their queries | Fewer concurrent queries, smaller `work_mem`, larger compute |
| Sessions waiting on `Lock` in Q4, a long `idle in transaction` blocker in Q6 | A transaction left open, not a connection problem | Fix the code path, `idle_in_transaction_session_timeout` |
