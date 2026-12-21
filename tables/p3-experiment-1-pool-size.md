| Pool settings | Requests/s | Wait p50 | Wait p95 | Errors |
|---|---|---|---|---|
| `pool_size=5` | 43 | 3 ms | 8,662 ms | 0 |
| `pool_size=5`, `pool_timeout=0.5` | 43 | 2 ms | 6 ms | 245 of 400 |
| `pool_size=5`, `max_overflow=35` | 266 | 3 ms | 292 ms | 0 |
| `pool_size=40` | 282 | 3 ms | 208 ms | 0 |
