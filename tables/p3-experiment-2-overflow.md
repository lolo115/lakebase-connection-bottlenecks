| Pool settings | Requests/s (during bursts) | Wait p50 | Physical connections opened for 400 requests |
|---|---|---|---|
| `pool_size=5`, `max_overflow=35` | 97 | 154 ms | 355 (churn ratio 0.89) |
| `pool_size=40` | 244 | 7 ms | 40 (churn ratio 0.10) |
