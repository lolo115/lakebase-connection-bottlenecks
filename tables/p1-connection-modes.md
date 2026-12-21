| | Direct | Lakebase connection pooling | Application pool |
|---|---|---|---|
| Host | Endpoint host | `-pooler` host | Either |
| Authentication | OAuth or password | Password roles, OAuth for users and service principals | OAuth or password |
| Postgres backends used | One per open client connection | About one per in-flight transaction | One per pooled connection |
| Client connections accepted | `max_connections` of the compute (105 to 3,993) | 10,000 | Whatever the target accepts |
| Session features (`SET`, temp tables, `LISTEN`, advisory locks, `PREPARE`) | Yes | No | Yes on the direct host |
| Connection setup cost | Paid on every connect | Paid on every connect (to PgBouncer) | Paid once per pooled connection |
