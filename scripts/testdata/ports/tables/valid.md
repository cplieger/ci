# Ports

A block outside the table is not read:

```markdown
| App | Port |
| --- | --- |
| echo | `1` |
```

| App | Port | The setting that changes it | What answers there |
| --- | --- | --- | --- |
| alpha | none, `9468` once set, `29211` from 1.0 | `LISTEN_ADDR` | `/metrics` on `9468`, served over IPv4 and IPv6 |
| bravo | none | none | Nothing |
| delta | `9190` | none | The API, which answers 2xx |
| wrapper | `80`, `443` and `443/udp` | `HTTPS_PORT`. `METRICS_PORT=0` turns off `29418` | Your sites, over HTTP/2 on `443/tcp` and HTTP/3 on `443/udp`, HTTP/1.1, http/1.0 and http/2 on `80`, `HTTP/2` on 127.0.0.1, _HTTP/2_ in italics |

Text after the table holds `29999` and 29999, which are not read either.
