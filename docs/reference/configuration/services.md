# Services & Authentication { #services-auth }

## `services`

- **Type:** `dict` keyed by service tag &nbsp;·&nbsp; **Default:** `{}`

Per-service configuration, keyed by the service tag in any case (for example `EXAMPLE1`, `EXAMPLE2`,
`EXAMPLE3`). unshackle reads several well-known sub-keys out of each service's block:

- **`proxy_map`**: remaps the region query you passed to `--proxy` for this service.
  A config key is that query, or `"provider:query"` when the flag also named a proxy provider, in any case. The value is
  the query asked of the proxy provider instead. When no proxy provider answers it, unshackle logs a warning and asks
  the original query. It has no effect when you give `--proxy` a full proxy URL.
  `dl`, `search` and a REST API download job apply it. The other REST API routes and a `--remote` remote session do not.
- **`title_map`**: an exact-match rename map applied to fetched titles (source name →
  desired name), so a service that names a title differently from your library still matches.
- **`dl`**: per-service download defaults, using the same keys as the global
  [`dl`](download.md#dl) block. A service's own options go in the global `dl` block, see
  [service option defaults](download.md#service-option-defaults). Set `remote: true` to send the `dl` and `search` runs of that
  service to a [remote server](#remote_services) without `--remote`. Add `server` to select one of
  several servers, and `local_proxy: true` to also
  [send the server's requests through your machine](../../guide/proxies-and-vpn.md#send-the-servers-requests-through-your-machine).
  On the command line, `--local` and `--server` override these keys. The flag word of a
  [DRM plugin](../../guide/drm-and-cdm.md#drm-plugins) set to `true` (`<word>: true`) makes each command-line run of
  the service license with that plugin, as `--<word>` does. `false` or an empty value does nothing. Two words set to
  `true` log one warning, and neither applies. A plugin flag on the command line wins, and `--no-<word>` turns the
  word off for one run. A REST API job ignores these keys, the plugin flag words and `plugin_drm`.
  A REST API job takes the other keys that it accepts as download parameters as its defaults,
  above the `serve` defaults and below the values that the request sends.
  See [making a service remote by default](../../guide/remote-sessions.md#making-a-service-remote-by-default).

A service can also read settings of its own, such as a preferred metadata language. The service's own
`config.yaml` and its README, when it has one, name them. To change one, copy its config key into this
block with the same nesting. unshackle merges this block over the service's `config.yaml` and gives
the result to the service as `self.config`. A nested config key replaces only that value, so the
other values in the same section stay.

Over `--remote`, the server builds the service from its own config. The client sends only the
config keys that the service lists for a client identity, see
[your own device identity](../../guide/remote-sessions.md#your-own-device-identity),
and the strings, numbers and booleans of its `preferences` block. Each preference that you set
replaces the server's value for that config key, in every licensing mode, see
[your preferences](../../guide/remote-sessions.md#your-preferences).
For every other setting, the value in the server's config applies.

User- or device-specific values (API keys, account IDs, device attributes) belong in this block
rather than in the service's own `config.yaml`, which holds shared defaults. See
[creating a service](../../dev/creating-a-service.md).

```yaml
services:
  EXAMPLE1:
    proxy_map:
      us: us-nyc
      "nordvpn:ca": ca-toronto
    title_map:
      "My Show: The Movie": "My Show Presents The Movie"
    preferences:
      language: ko
```

## `credentials`

- **Type:** `dict` keyed by service tag &nbsp;·&nbsp; **Default:** `{}`

Per-service login credentials. Each value is a `username:password[:extra]` string, the same
data as a `[username, password]` (or `[username, password, extra]`) list, or a dict of profile
name to either of those. With the dict form, `-p/--profile` selects the entry, and unshackle
uses the `default` config key when you give no profile, or when the named profile is missing.
unshackle parses these into `Credential` objects. It also uses the credential's SHA-1 as an
account hash for cache keys.

```yaml
credentials:
  EXAMPLE2: user@example.com:hunter2
  EXAMPLE1:
    default: primary@example.com:pw1
    second: secondary@example.com:pw2
```

!!! tip "Cookies vs credentials"
    unshackle stores cookies as files under [`directories.cookies`](directories.md), not in this config key.
    A service's `authenticate()` accepts cookies, credentials, or both.

## `firefox_cookies`

- **Type:** `dict` keyed by service tag &nbsp;·&nbsp; **Default:** `{}`

Settings for extracting cookies directly from a local Firefox profile. A service block must give
`hosts`, a list of cookie hostnames. unshackle ignores an entry shorter than 3 characters, to
prevent a broad match dumping most of the profile. With an optional `local_storage` boolean,
unshackle also pulls matching entries from `webappsstore.sqlite`, which only services that keep
auth tokens in localStorage rather than in HTTP cookies need. Extraction is read-only.

!!! note "Firefox does not need to be closed"
    The extractor copies **both** `cookies.sqlite` **and** its WAL file into a `0700` temp
    directory, so the copy holds the writes Firefox has not yet flushed to the main DB. Extraction
    fails only if Firefox holds an exclusive write lock at the instant of the copy. The live
    profile is not modified.

!!! warning "Extraction falls back silently to file cookies"
    If extraction yields no cookies or fails for **any** reason, unshackle silently falls back
    to the normal file-based cookie path (`cookies/<SERVICE>.txt` or
    `cookies/<SERVICE>/<profile>.txt`), with no error reported.

## `remote_services`

- **Type:** `dict` &nbsp;·&nbsp; **Default:** `{}`

Definitions of remote unshackle service servers, used by the `--remote` mode. Each entry is
named by you (pick it with `--server`, or do not write that flag when you configure only one) and gives
the server's `url` (required), an optional `api_key`, an optional `auth_headers` list, an
optional `server_cdm` boolean, an optional `timeout` in seconds, and an optional `services` sub-dict of per-service local
overrides such as `title_map`, keyed by service tag in any case. A `server_cdm` in a `services` entry replaces the `server_cdm` of
the server entry for that service.

Leave `server_cdm` unset and the client follows the server: it uses the server CDM for each
service the API key has it on, and the local CDM for the others. `true` asks for the server CDM
and falls back to the local CDM when the server refuses; `false` always uses the local CDM.
`dl --cdm <name>` on a remote run has the same effect as `false` for that run: the device you
name licenses the remote session, and it takes priority over `server_cdm: true`. When
`server_cdm` is unset, a [`cdm`](drm.md#cdm) entry for the service has the same effect for that
service when it names the device that unshackle loaded. The `default` entry does not count.
With `server_cdm: true`, the server CDM licenses the remote session, and the device of the entry
licenses only when the server refuses. Thus the entry applies to local runs and the server CDM
applies to remote runs:

```yaml
cdm:
  EXAMPLE1: my_device          # local runs of EXAMPLE1

remote_services:
  my_server:
    url: https://example.com
    server_cdm: true           # remote runs of EXAMPLE1 use the server CDM
    services:
      EXAMPLE2:
        server_cdm: false      # remote runs of EXAMPLE2 use your own device
```

When the server refuses the server CDM for a service whose `cdm` entry loaded the device,
unshackle logs the fallback to that device as info, not as a warning.

The same device licenses a track when the server licence for that track fails, for example with a
server error or an answer with no content key for the track. unshackle logs one info line that
gives the server failure and the device. Without a `cdm` entry for the service that names the
loaded device, a failed server licence stops the run with one `DRM_ERROR` line: unshackle never
falls back to the device of the `default` entry. When the fallback device also fails, the run
stops at the licence step of that track.

The server has the last word. When it keeps the server CDM for a remote session that your
device was to license, unshackle shows a warning. This occurs with a server that does not read
your choice, and with a service option that runs the remote session on the server's device.

`auth_headers` lists extra header names to send the API key in, tried before the defaults
`X-Secret-Key` and `X-Api-Key`, which unshackle always appends as fallbacks. It sends the
first name. If the server answers `401`, it retries the same request with the next name, and
keeps the one that works for the rest of the HTTP session. After a request succeeds, a `401`
does not move the API key to another name. Names you give keep your spelling and
are not repeated in the fallbacks, so unshackle tries
`auth_headers: ["Authorization", "x-secret-key"]` as `Authorization`, `x-secret-key`, `X-Api-Key`.

When the server answers `401` to each name, or `403` with a JSON body and no `error_code`, the
run stops with one line: `Remote server <url> rejected the API key (HTTP 401)`. When the server
does not answer, `dl --remote` keeps a service command with no service options, so `--help` still
works.

The API key goes only to the host in `url`. When the server redirects to a different host, port or
scheme, the new host gets no API key, and unshackle refuses a redirect that would send a login
again. A redirect from `http` to `https` on the default ports keeps the API key. Set `url` to the
final address.

`timeout` is the time in seconds that the client waits for data from the server. The
default is `120`. The server sends a heartbeat every 30 seconds while it gets titles, tracks
or licences, so a slow service does not cause a timeout. Give a number of seconds. With a
value below 30 the client can time out before the first heartbeat. `0` means the default.

In `--remote` mode unshackle turns the server's service list into synthetic CLI
commands that operate against it, falling back to the tags in that `services` sub-dict when
unshackle cannot fetch the list. Each synthetic command carries the server-side service's options and
documentation, so `unshackle dl --remote <TAG> -h` shows the same help text as it does on the
server. unshackle resolves a service tag against the server's tags and aliases, not your local services.
If the server does not offer a name to your API key, unshackle rejects the name and lists the
tags it does offer. See [remote sessions](../../guide/remote-sessions.md) for the
full setup.

## `serve`

- **Type:** `dict` &nbsp;·&nbsp; **Default:** `{}`

Configuration for the `serve` command (the built-in REST API server). The full server guide
is the [Server](../../dev/rest-api/index.md) section of the user guide. These are the config keys.

| Sub-key | Type | Default | Description |
|---------|------|---------|-------------|
| `api_secret` | str | *(unset)* | Master secret the server accepts in the `X-Secret-Key` header. Required unless you start the server with `--no-key`. |
| `users` | dict | `{}` | Per-user API keys and their allowlists (see below). |
| `tiers` | dict | `{}` | Named settings that `users` entries reference by name (see below). |
| `services` | list | *(unset)* | Global service allowlist. Omit to allow all. |
| `remote_only` | bool | `false` | Expose only the [remote session routes](../../dev/rest-api/remote-sessions.md#routes) and disable the rest of the REST API. |
| `dashboard` | dict | *(unset)* | Server dashboard: `key` is the API key for the read-only `/api/dashboard/` endpoints (status, remote sessions, remote session logs, jobs, keys, services, health, logs, SSE events). Unset leaves those routes unregistered, and a reload that removes the key makes them answer `404`. See [dashboard endpoints](../../dev/rest-api/dashboard.md). |
| `session_ttl` | int (s) | `300` | Seconds a remote session can stay idle before it expires. An open session channel, or a request that works on the remote session, keeps it from expiring, so it does not expire during a long download. A remote session that still logs in can stay idle for the larger of this value and 600 seconds. A client that closes or loses its channel and does not come back loses its remote session sooner: see [Client presence](../../dev/rest-api/remote-sessions.md#client-presence). |
| `max_sessions` | int or null | `100` | Maximum concurrent remote sessions. At the cap, a new remote session ends one: the server picks first among the remote sessions that no request works on, then among those of the API key that holds the most (on an API key with `shared: true`, of the person that holds the most), and takes the least recently used. Set it to `null` or `0` for no limit, which is also what `/api/dashboard/status` then reports, so a dashboard can tell "no cap" from a cap that happens to sit at the default. |
| `max_concurrent_downloads` | int | `2` | How many download jobs run at the same time. The rest wait in the queue. Each running job is a process with its own memory and connections. |
| `job_retention_hours` | int (h) | `24` | How long a finished job stays in the job list. The on-disk history is separate: see `history_limit`. |
| `history_limit` | int | `100` | How many finished jobs to retain in history. |
| `compression_level` | int | `1` | gzip level for responses to a client that takes neither zstd nor brotli. Any level above `0` gives the same zstd and brotli output: the level sets gzip only. `0` turns off response compression. |
| `services_refresh_interval` | int (s) | `0` | How often the server pulls the git-backed service repositories in `directories.services` and hot-reloads the services that changed. `0` turns it off. A service with a running or queued job, or a live remote session, is staged and swaps to the new code as soon as its last job and session finish. |
| `services_staged_max_age` | int (s) | `0` | How long a staged service waits for its jobs and sessions before the server swaps it in anyway. `0` waits forever. Set it on a server whose popular services never have a quiet moment. A session that is live at the swap keeps the old code until it ends; a running job keeps its old code too. |
| `global_speed_limit` | str | *(unlimited)* | Server-wide download speed cap, e.g. `10M`, `1.5G` or plain bytes/sec (same format as `speed_limit`). Each download job gets an equal share: the cap divided by `max_concurrent_downloads`. A job that runs alone still gets only its share. The server ignores per-job speed limits while it is set. |
| `cdm_overrides` | list or bool | *(unset)* | Allowed per-request CDM overrides: a list of permitted device names, or `true` for any. Unset rejects every override. |
| `allow_job_credentials` | bool | `false` | Permit clients to supply credentials per job. |
| `server_accounts` | dict | `{}` | Services whose remote sessions use the server's own `credentials` and cookie files instead of the client's (see below). |
| `devices` | list | *(auto)* | Widevine devices offered; auto-filled from `directories.wvds`. |
| `playready_devices` | list | *(auto)* | PlayReady devices; auto-filled from `directories.prds`. |

Each entry under `users` uses that user's API key as its name, and can set its own `services`,
`devices`, and `playready_devices` allowlists, narrowing the global ones, plus an optional
`username` used as the log label for that API key (defaults to a truncated form of the API key).
A user with no `playready_devices` config key gets no PlayReady access at all, not the global
list.

!!! info "Reload `serve` settings without a restart"
    Send `SIGHUP` to a running server (`systemctl reload` with
    `ExecReload=kill -HUP $MAINPID` in the unit) after you edit the file. The server reads
    the whole file again, globs the device directories again, and swaps in the new `users`,
    `tiers`, `services` and device lists in one step. Open CDM sessions and remote sessions
    continue; an API key you removed gets `401` on its next request. A file that does not parse
    or validate keeps the running settings and logs the reason. Each download job starts in a
    new process that reads the file on disk, so a job fails until you correct a rejected file.

    A change to `remote_only`, `services_refresh_interval`, `max_concurrent_downloads`, the first
    PlayReady device, a `dashboard.key` on a server that started without one, or any command-line
    flag needs a restart. When a reload finds such a change, the server applies nothing from the
    file and the log names the setting. A reload that removes `dashboard.key` closes the dashboard:
    its routes answer `404` and an open `/api/dashboard/events` connection ends.

    A new `global_speed_limit` applies to jobs that start after the reload; running jobs keep their
    share. A new `job_retention_hours` applies to all jobs at the next hourly cleanup.
    Windows has no `SIGHUP`: restart the server there.

`server_cdm` decides whether the server runs the CDM licensing for that API key. Set it to
`true` to enable every service, or to a list of service tags to enable only those. It is `false`
unless the entry sets it. For a service the API key does not cover, the server tells a remote
client configured with `server_cdm: true` to license with its own local CDM instead, and a
client that asks anyway gets a `FORBIDDEN` error. Because a download job always licenses with the server's CDM,
an API key without `server_cdm` for that service also cannot submit or retry `/api/download`
jobs. Keys that have no `users` entry, such as `api_secret`, keep server CDM access.

A remote client that picks its own device licenses the remote session with that device. It picks
with `dl --cdm`, with `server_cdm: false` in its `remote_services` entry or in the `services`
entry for the service, or with a `cdm` entry for the service when `server_cdm` is unset. The server CDM makes no licence for that remote session, with or without
a limit. A service option that runs the remote session on the server's device, such as a
server-identity flag, keeps the server CDM.

`server_cdm_max_height` limits the live licences the server's device makes for that API key.
Set it to a height in pixels for every service, or to a map of service tag to height with an
optional `default` entry. A service the map does not name or sets to `null` gets the `default`, and
with no `default` it has no limit. The server compares the limit with the lowest `-q` that selects
the track, by the rule of `dl -q`: the track height, the 16:9 height from the width, or the standard
resolution of a padded or cropped encode (the nearest standard height within 10%). Thus the server
never refuses a track that `-q` at the limit selects: a padded `2048x1088` track passes a `1080`
limit. The server reads the remote client's `-q` when the remote session starts:

- With no `-q`, or a `-q` at or below the limit, the server CDM licenses the remote session. The server
  refuses a live licence for a video track taller than the limit, and the client licenses that
  track with its own local CDM.
- With a `-q` above the limit, the client's own local CDM licenses every track of the remote session.
  The service sees the DRM system and security level of the client's device. A client with no
  local CDM gets a `SERVER_CDM_CAPPED` error.
- A download job must pass a `quality` at or below the limit, and must not set `best_available` or
  a `HYBRID` range. `HYBRID` can keep the lowest Dolby Vision track, at any quality. A job with
  no `quality`, with a higher one, with `best_available`, or with `HYBRID` gets a `SERVER_CDM_CAPPED`
  error. The server checks the values the job runs with, after it applies the service defaults
  and the `serve:` download defaults.

The limit protects the server's device, not the content keys. A server vault still supplies a
content key at every height: for a Widevine track, the key of the track's own KID or of every KID in
its header; for a PlayReady track, only the key of the track's own KID. A PlayReady track whose
own KID the server does not know always goes to the client's device above the limit. A licence for a lower track can carry the
content key of a higher track when the service shares one content key between them. With server
accounts enabled, a client that reports a stronger device than it holds makes the server's
account request those manifests; the licence server still refuses its challenge.

`server_cdm_drm` limits the `server_cdm` grant of a service to DRM plugins that license through the
service. Set it to a map of service tag to a list of plugin ids, for example `{EXAMPLE: [<plugin id>]}`.
For a service in the map, the client's own device licenses the remote session, as with `server_vault`,
and the server's Widevine and PlayReady devices make no licence for it. The server still licenses the
`EXT-X-KEY` tags of the named plugins through the service, after its vault and under `server_cdm_max_height`,
and it names their `KEYFORMAT` values in the create response, so the client keeps those tracks in the
selection. A client with no local CDM gets a remote session with no device. A download job for the
service gets a `FORBIDDEN` error, because a job has no client device. The server refuses the file at
startup or reload when the map is not a map of lists, when it names a service that `server_cdm` does
not cover, or when it names an id that is not a loaded plugin that licenses through the service.
A remote session keeps the served plugins of its create until it ends, as it
keeps `server_vault`. Without `server_cdm_drm`, `server_cdm` works as before.

`server_vault` lets a remote session that the client's own device licenses take content keys
from the server vault. Set it to `true` for every service, or to a list of service tags. It is
`false` unless the entry sets it, and `server_cdm` for a service implies it. The server looks up
the track's own KID in its vault, or every KID of the track when it does not know that KID, and
makes no live licence. A track that the vault does not
hold goes back to the client's device. When the service runs the remote session on the server's
own device (a service option, such as a server-identity flag), the client's own vaults, and the
server vault with this grant, are the only source, and a missing content key stops the download.

`cdm` gives the API key its own CDM device for a service. It maps a service tag to a device
name, or to `widevine`, `playready` and `default` sub-entries that name a device for each DRM
system. In place of the DRM system sub-entries, the mapping can have a sub-entry for each client kind
of the service, such as `tv` and `web`: the service of a remote session of the API key then gets
these client kinds (see [`cdm`](drm.md#cdm)). A quality key, a `default` service tag, and DRM system
sub-entries together with client kind sub-entries are not available here: name each service tag. The entry replaces the whole top-level [`cdm`](drm.md#cdm) entry for that service,
both for the device the service sees when it starts and for the device that licenses its tracks.
A remote session keeps the API key's entry it started with until it ends, also after a reload. A
device name that names no device the server has, or any other sub-entry, stops the server at
startup or refuses the reload.

`service_config` gives the API key its own service config. It maps a service tag to config keys,
which the server merges over the service's `config.yaml` and the top-level `services` entry. A
section of the service config that sets one of the same plain (not mapping or list) keys, such as
a profile section with its own device identity, takes the API key's value too, so a client cannot
select another identity through its profile name. The values stay on the server: no response sends
them to a client. The cache that the service builds from them stays on the server only for a
service that lists its identity cache keys, and the server logs a warning for a service that lists
none. The server deletes that cache when a reload removes the API key.

```yaml
serve:
  users:
    "key-1":
      server_cdm: [EXAMPLE]
      cdm:
        EXAMPLE: example_device_1
      service_config:
        EXAMPLE:
          device_id: DEVICE-1
          device_key: KEY-1
```

An API key with its own `cdm` or `service_config` entry for a service cannot submit
`/api/download` jobs for that service, because a job runs on the top-level config. On a server
account, it shares the account's login with the other API keys but keeps its own device identity
cache.

`admin` is a boolean that lets the API key run the maintenance endpoints (clear-cache, clear-temp, refresh-services). It is `false` unless the entry sets it. Keys that have no `users` entry, such as `api_secret`, keep that access.

`shared` is a boolean for an API key that a gateway in front of the server gives to many people.
The gateway puts its own ID for each person in the `X-Client-Id` header. The server then
counts the `--local-proxy` tunnels of that API key for each person, binds each remote session to
the person that created it, and shows that ID as `client.discord_id` of the remote session on the
dashboard. Without `shared: true` the
server ignores the header, because a client that connects to the server directly can set any
value. Set it only when the gateway always replaces the header that the client sends.

A `tier` names an entry under `serve.tiers`, which holds the settings that several API keys
share. Today a tier carries `rate_limit`, the requests per hour that API key may make; an API
key can also set its own `rate_limit`, which wins over its tier's. An API key with neither has
no limit. Going over the limit answers `429` with a `Retry-After` header, and a `--remote`
client waits that time before it tries again. The server keeps a
fixed window rather than a sliding one: it opens on the first request and resets an hour
later. A `tier` that names no entry under `serve.tiers`, or a `rate_limit` that is not a
positive whole number, stops the server at startup, because the alternative is an API key that
silently gets no limit. The rate limit never applies to the dashboard key, and never to
`/api/health`.

`server_accounts` lists, per service, the accounts the server lends to remote sessions. A remote
session for a listed service ignores the credentials, cookies, and cache the client sends and
uses one of the server's own profiles from `credentials`. For a service that is not listed the
server never uses its own accounts: a client that sends nothing authenticates with nothing.

```yaml
credentials:
  EXAMPLE1:
    ca_main: user1@example.com:pw1
    eu_box: user2@example.com:pw2
    shared: user3@example.com:pw3

serve:
  server_accounts:
    EXAMPLE1:
      ca_main: ca             # one country
      eu_box: [gb, fr, de]    # a list of countries
      shared: global          # any region
    EXAMPLE2: true            # every profile (or the single credential), any region
```

Each entry under a service is the name of a profile from `credentials`, or of a cookie file
`cookies/<TAG>/<profile>.txt` for a service that has no credentials. Its value is the region or
regions that account works in: a two-letter country code, a list of them, or `global`. Quote
`no` (Norway), because YAML reads the bare word as `false`.

The region of a remote session is the country the client asked for with `--proxy` (`ca`, `ca1`,
`provider:ca`), the server's own region with `--no-proxy`, or the client's own region otherwise.
A full proxy URI carries no country, so with one only a `global` account matches. The server
picks the profiles that cover that region (or are `global`) and rotates through them
round-robin, one account per remote session. With no matching account it rejects the remote
session. These services ignore the client's `-p/--profile`.

Cookies come only from the profile's own file (`cookies/EXAMPLE1/ca_main.txt`; the server does
not read a bare `cookies/EXAMPLE1.txt`), and each account keeps its own persistent cache under
`cache/_accounts/EXAMPLE1/<profile>/`, so refreshed tokens survive the remote session but never
cross accounts. `serve` refuses to start when a listed profile has neither an entry under
`credentials` nor a cookie file.
`/api/search`, `/api/list-titles` and `/api/list-tracks` use the same pool, matched on the
client's reported region, and return `FORBIDDEN` to an API key without the opt-in. Rotation is
per process and does not track which accounts are in use, so concurrent remote sessions can
share one account.

A `users` entry opts in to those accounts with `server_accounts: true` (every listed service)
or a list of service tags. It is off unless set: an API key without it authenticates with the
credentials the client sends, as for any other service, and `/api/services` does not advertise
the server's accounts to it. API keys with no `users` entry, such as `api_secret`, keep access.

`server_proxy` decides whether that API key may use the proxy providers the server has
configured. There is no implicit access: only the boolean `true` on the API key's `users` entry
grants it, and an API key without a `users` entry has no access either. Without the opt-in the
server never spends its own proxy subscriptions on a remote client: not to resolve a country code
in `proxy`, not to match the client's region, and not for a service geofence. This applies to
remote sessions, search, title lists, and `/api/download` jobs alike. Such a client must send a
full proxy URI, or `no_proxy` to accept the server's own connection. Set `server_proxy: true`
to let that API key send a country code or a `provider:country` value, and to let the server
pick a proxy for the client's region and for a service geofence. The client reports its own
region; a client that reports none is not blocked.

Without `server_proxy`, the server refuses a proxy URI whose host is not a public address:
loopback, private, link-local and other special-purpose addresses, and `localhost`. It also
refuses a host name that does not resolve. This also applies to a server on a LAN, so a client
proxy on that LAN needs `server_proxy` or an admin key. The server checks the proxy values the
job uses, including a `proxy` default from the server's own config, when you submit the job and
again when the job starts. A job whose proxy host does not resolve at that time fails with
`INVALID_PROXY`; submit it again. The checks read the DNS answer at that time only, so a host
name that a client controls can still answer another address when the server connects. Give
`server_proxy` only to API keys you trust with your network.

```yaml
serve:
  api_secret: change-me
  remote_only: true
  services: [EXAMPLE1, EXAMPLE2]
  services_refresh_interval: 3600   # pull the service repositories hourly and reload what changed
  # server-wide download defaults (same keys as the `dl:` block)
  downloads: 3
  best_available: true
  tiers:
    bot: { rate_limit: 600 }      # requests per hour, for every key on this tier
  users:
    a1b2c3d4:                     # this user's API key
      services: [EXAMPLE1]        # may only use EXAMPLE1
      tier: bot                   # 600 requests/hour; 429 with Retry-After once over
    e5f6a7b8:
      server_cdm: true            # this key may have the server do the licensing
      server_cdm_max_height: 1080 # above 1080p the client licenses with its own device
    c9d0e1f2:
      services: [EXAMPLE1, EXAMPLE2]
      server_cdm: [EXAMPLE1]      # the server licenses only EXAMPLE1; EXAMPLE2 needs a local CDM
      server_accounts: [EXAMPLE1] # may authenticate EXAMPLE1 with one of the server's own accounts
      server_proxy: true          # this key may also use the server's proxy providers
    b1c2d3e4:
      server_cdm: [EXAMPLE1]
      server_cdm_drm:             # the client's device licenses EXAMPLE1; the server licenses only
        EXAMPLE1: [myplugin]      # the key tags of this plugin, through the service
    f3a4b5c6:
      services: [EXAMPLE1]
      server_vault: [EXAMPLE1]    # the client's device licenses; the server vault still serves keys
    d7e8f9a0:
      shared: true                # a gateway gives this key to many people; tunnels and sessions are per X-Client-Id
```

!!! note "`dl` keys inside `serve`"
    Most [`dl`](download.md#dl) flag keys (`downloads`, `workers`, `best_available`, and so on)
    can be set directly inside `serve`, where they apply to every request the server handles.
    The server recognises a fixed subset of download parameters, so a few CLI-only flags are
    ignored here.
