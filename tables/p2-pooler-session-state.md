| Statements | Through the pooler | Direct |
|---|---|---|
| Client A: `SET search_path = lab`, then client B: `SHOW search_path` | B sees `lab` (same backend as A): its unqualified table names now resolve in another schema | B sees the default |
| Client A: `SET statement_timeout = '1234ms'`, then client B: `SHOW statement_timeout` | B sees `1234ms`. Same result for `work_mem` and `lock_timeout` | B sees `0` |
| Client A, inside a transaction: `SET LOCAL statement_timeout = '1234ms'`, then client B after A's commit | B sees `0` (same backend): `SET LOCAL` ends with the transaction | B sees `0` |
| Client A: `CREATE TEMP TABLE t_tmp(x int)`, then client B: `SELECT count(*) FROM t_tmp` | B sees A's temporary table | `relation "t_tmp" does not exist` |
| Client A: `PREPARE q1 AS SELECT 42`, client B opens a transaction, client A: `EXECUTE q1` | `prepared statement "q1" does not exist` | Works |
| Driver-level prepared statements (psycopg `prepare_threshold=0`, 20 executions) | Works | Works |
