# Ports

A block outside the table is not read:

```markdown
| App | Port |
| --- | --- |
| echo | `1` |
```

| App | Port | The setting that changes it | What answers there |
| --- | --- | --- | --- |
| alpha | none, `9468` once set, `29211` from 1.0 | `LISTEN_ADDR` | `/metrics`, and `9999` in this column is prose |
| bravo | none | none | Nothing |
| delta | `9190` | none | The API |
| wrapper | `80`, `443` and `443/udp` | `HTTP_PORT=8080` | Your sites |

Text after the table holds `29999`, which is not read either.
