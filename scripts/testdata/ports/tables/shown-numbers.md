| App | Port | The setting that changes it | What answers there |
| --- | --- | --- | --- |
| alpha | `9468` | `LISTEN_ADDR`, such as `9470` | `/metrics` on `9999` |
| delta | 9190 and `09190` | `PORT=9191` | The API |
| wrapper | `:9738`, `80, 443` | none | Your sites on `443` and `70000`, and 9 more. QUIC on UDP/9443, `udp/9999` and `tcp/9738`. Plain web on HTTP/8080, http/9443, HTTP/9999 and `HTTP/65535`, and a mirror at .9998 and _9997_ |
