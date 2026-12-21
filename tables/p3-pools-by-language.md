| <div style="width:290px">property</div>  Language | Pool | Supplying a fresh OAuth token | Size / wait / lifetime settings |
|---|---|---|---|
| Python | psycopg_pool | Custom connection class that fetches the token in `connect()` <br> (pattern in the Lakebase documentation) | `min_size`, `max_size`, `timeout`, `max_lifetime` |
| Python | asyncpg `create_pool` | `password` accepts a function or coroutine function | `min_size`, `max_size`, `max_inactive_connection_lifetime` |
| Python | Django | Persistent connections (`CONN_MAX_AGE`), <br> or the psycopg 3 pool with `"OPTIONS": {"pool": True}` (Django 5.1+) | Pool options in `OPTIONS` |
| Java | HikariCP (default in Spring Boot) | `HikariConfigMXBean.setPassword()` on a schedule,<br>  applies to new connections | `maximumPoolSize`, `minimumIdle`, `connectionTimeout`, `maxLifetime` |
| Node.js | node-postgres `pg.Pool` | `password` can be an async function | `max`, `idleTimeoutMillis`,<br>  `connectionTimeoutMillis`, `maxLifetimeSeconds` |
| Node.js | `@databricks/lakebase` | `createLakebasePool` handles OAuth token refresh for you,<br>  with database credential tokens that the pooler accepts | Built on `pg.Pool` |
| Go | pgx `pgxpool` | `BeforeConnect` hook sets the password | `MaxConns`, `MinConns`, `MaxConnLifetime`, `MaxConnIdleTime` |
| .NET | Npgsql (built-in pool) | `NpgsqlDataSourceBuilder.UsePeriodicPasswordProvider` | `Maximum Pool Size`, `Minimum Pool Size`, `Timeout`, `Connection Lifetime` |
