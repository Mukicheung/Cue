# Public protocol references

The application is an independent implementation. No private program source,
credentials, resource index, protobuf module or configuration was imported.

- CloudDrive2 official developer guide: https://www.clouddrive2.com/api/CloudDrive2_gRPC_API_Guide.html
- Published CD2 wire schema: https://www.clouddrive2.com/api/clouddrive.proto
- AList filesystem API: https://alistgo.com/guide/api/fs
- BitTorrent v1 metainfo: https://www.bittorrent.org/beps/bep_0003.html

`cd2.py` declares only 12 necessary wire message shapes (27 fields) through the
protobuf descriptor API. Field names/numbers and RPC paths follow the public
protocol. This repository does not redistribute CD2 or its full generated SDK.
It uses user-created API tokens with `authorization: Bearer ...` metadata.

No standalone stable official Douban watchlist API is assumed. The optional
connector parses the user's public movie-list HTML, checks pagination and declared
counts when present, and aborts on access restrictions or structural failures.
There is no CAPTCHA solver, proxy rotation, shared cookie or private API relay.

AList-compatible services must expose `/api/fs/search` and `/api/fs/get` and have
an appropriate index. API tokens are never forwarded to torrent download URLs.
HTTP redirects are not followed automatically: configure the final service URL.

External services retain their respective names, software licenses and terms.

## Quark Cloud Drive

`quark.py` talks to Quark's public web endpoints directly: QR login via the
`uop.quark.cn` CAS ticket flow (poll token status, exchange service ticket at
`pan.quark.cn/account/info`, then complete `__puus` via `/config` or a directory
read), file listing and folder creation on `drive.quark.cn/1/clouddrive`, task
polling via `/task?task_id=`, and offline magnet parse/submit under
`/offline/download/parse|submit`. Offline payloads use Quark's published `wg`
content envelope (two-byte secure number 14100 + AES-128-CBC with the public
protocol key, `X-U-Content-Encoding: wg`). QR codes are rendered locally by the
pure-Python encoder in `qr.py`; no third-party QR service is contacted.

Local iteration: use paginated `ListAllOfflineFiles` for task polling, with a bounded scan that resumes between polls. Legacy listing is only used when the server reports UNIMPLEMENTED. Optional `strip_prefix` maps search-index paths to the filesystem namespace; its value is user configuration.

Optional locally configured AList username/password can renew an expired session through `/api/auth/login`. Credentials remain encrypted and are excluded from connection responses. This uses the user-configured service, with no shared endpoint.
