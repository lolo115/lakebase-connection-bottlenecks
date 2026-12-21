| Operation | Median |
|---|---|
| `select 1` on an open direct connection | 1.8 ms |
| `select 1` on an open pooler connection | 3.6 ms |
| Open a direct connection (token already cached), `select 1`, close | 51 ms |
| Same through the pooler, password role | 49 ms |
| Same through the pooler, OAuth token, one client connecting at a time | about 300 ms |
| Generate an OAuth token (`generate_database_credential`) | 62 ms |
| Generate a token, open a direct connection, `select 1`, close | 124 ms |
