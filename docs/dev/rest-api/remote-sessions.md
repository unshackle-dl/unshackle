# Remote Service Sessions

A **remote session** lets one machine do the hard, service-specific work
(authenticating to a streaming service, listing titles, resolving tracks and
manifests, and, optionally, DRM licensing) while another machine runs the actual
download, decryption, and muxing locally.

This is the mechanism behind unshackle's client/server "remote download" workflow.
A thin local client (`RemoteService`) talks to an unshackle `serve` instance over
HTTP. The server keeps an authenticated service instance alive between requests so
the client can authenticate once and then make many follow-up calls against the
same remote session.

!!! note "Why you'd use this"
    - The server has service accounts, cookies, or a CDM you do not want to copy to
      every machine.
    - You want to do downloads on a fast/local machine but keep credentials and
      licensing centralised.
    - A service is region-locked to where the server lives, and the client is not.

---

## The big picture

```
┌──────────────────────────┐        HTTP (X-Secret-Key)         ┌──────────────────────────┐
│  Local machine (client)  │  ───────────────────────────────▶ │   unshackle serve        │
│                          │                                    │                          │
│  unshackle dl --server   │   POST /api/session/create         │  authenticated Service   │
│                          │   GET  /api/session/{id}/titles    │  instance, kept alive in │
│  • track selection       │   POST /api/session/{id}/tracks    │  an in-memory session    │
│  • download / decrypt    │   POST /api/session/{id}/segments  │  store (TTL-based)       │
│  • mux                   │   POST /api/session/{id}/license   │                          │
│                          │   DELETE /api/session/{id}         │                          │
└──────────────────────────┘                                    └──────────────────────────┘
```

The client implements the same interface `dl` expects from a normal service, but
every service-facing method proxies to the server. Everything after track
selection (downloading segments, decrypting, and muxing) runs locally.

!!! note "Migration: `remote_dl` is gone"
    The `RemoteService` adapter lives inside the ordinary `dl` command and replaces
    the old standalone `remote_dl` command. If you have prior scripts or docs that
    invoke `remote_dl`, use `dl` with a configured remote server instead. The
    functionality now rides on `dl` through `RemoteService`.

For the auth-facing endpoints, header format, and error shapes referenced below,
see [Authentication](authentication.md) and the endpoint reference in
[the REST API index](index.md).

---

## Configuring a remote server (client side)

On the **client**, add a `remote_services` block to your `unshackle.yaml`. Each
entry names a server and provides its URL and API key.

```yaml title="unshackle.yaml (client)"
remote_services:
  my_server:
    url: "https://my-box.example:8786"
    api_key: "your-api-key"
    # Optional: let the server's CDM do the licensing instead of a local CDM
    server_cdm: true
    # Optional: per-service config overrides applied locally (title_map, cdm, server_cdm, etc.)
    services:
      EXAMPLE:
        server_cdm: false        # this service licenses with your local CDM
        title_map:
          "0ABCDEF": "The Show (Renamed Locally)"
```

| Key | Required | Meaning |
|---|---|---|
| `url` | yes | Base URL of the `unshackle serve` instance (no trailing slash needed) |
| `api_key` | no | Sent as the `X-Secret-Key` header on every request |
| `server_cdm` | no | `true` asks for the server's CDM, `false` uses your local device; unset follows the API key's server CDM grant |
| `services` | no | Per-service local config overrides, keyed by service tag in any case; a `server_cdm` here replaces the server entry's value for that service |

!!! warning "Port default"
    The `unshackle serve` default port is **`8786`** (not `8080`). Use the port
    your server binds. Some older example snippets show `8080`, which is
    not the default.

### Selecting a server

If you configure exactly one server, unshackle uses it implicitly:

```bash
unshackle dl --remote EXAMPLE 0ABCDEF
```

If you configure **more than one** server, you must pick one with `--server`:

```bash
unshackle dl --remote --server my_server EXAMPLE 0ABCDEF
```

With no `remote_services` configured at all, unshackle raises a clear error telling
you to add the block shown above.

### Making a service remote by default

To run a service on the server without `--remote`, set `remote` in the
[`services`](../../reference/configuration/services.md#services) block, not in the
`services` sub-dict of `remote_services`. Add `server` to select one of several servers:

```yaml title="unshackle.yaml (client)"
services:
  EXAMPLE:
    dl:
      remote: true
      server: my_server
```

`unshackle dl EXAMPLE 0ABCDEF` and `unshackle search EXAMPLE "query"` then run on
`my_server`. A `--server` on the command line overrides the configured server, and `--local`
runs the local service code for that run. The global
`dl: remote: true` makes every `dl` run remote, but it has no effect on `search`.
The REST API ignores both settings: a job runs remote only when its request asks for it.

---

## What happens during a download

From your point of view the command looks like an ordinary download. Under the
hood the client walks a remote session through its lifecycle.

=== "1. Create + authenticate"

    The client calls `POST /api/session/create`, forwarding whatever it can so the
    server does not have to prompt:

    - Local **credentials** for the service/profile (`{username, password, extra?}`)
    - Local **cookies**, compressed and base64-encoded
    - A resolved **proxy**, or, if you did not set one, your detected
      **client region**. A client that reports no region is not blocked. The
      proxy must be a full proxy URI on a public host unless the operator gives your API key
      `server_proxy`. Without `server_proxy` the server does not resolve country
      codes with its own proxy providers, and it rejects the remote session when
      it sits in a different region from the reported one, asking the client to
      pass `--proxy` with its own proxy, or `--no-proxy` to accept the server's
      own connection. With `server_proxy` the server picks a proxy that matches
      the client region itself. For `--proxy controld:ca` the client points its
      Control D profile at the region and sends only the resolver, as
      `controld://<resolver>@dns.controld.com`. The server counts it as a full proxy
      URI and runs its own forwarder for it. A bare region skips Control D, because its
      proxy is a forwarder on the client. See
      [Control D](../../guide/proxies-and-vpn.md#control-d).
      The client also downloads playlists and segments through the same proxy,
      as a local run does. `--no-proxy-download` and `--proxy-download` change
      that for downloads only.
    - A `--local-proxy` goes as `tunnel:<id>`. The client opens
      `GET /api/tunnel` first, and the server replaces the ID with a loopback SOCKS5
      proxy that relays to the client's own connection. See
      [Send the server's requests through your machine](../../guide/proxies-and-vpn.md#send-the-servers-requests-through-your-machine).
    - Track-selection hints (`range_`, `vcodec`, `quality`, `best_available`,
      `generate_dv`) so the server fetches the right manifests
    - Your language and audio codec selection (`-l`, `-vl`, `-al`, `-a`, `-fs`)
      in a `dl_params` object. Some services fetch one manifest
      for each audio language, and pick the languages from these values
    - Your local per-service **cache files** (e.g. refreshed tokens), including
      files in subdirectories of the service cache directory, but only the files
      for the active profile. The client withholds a file whose path, in any
      directory or file name, embeds a hash of another credential or the name of
      another profile. One profile's tokens
      therefore never reach the server while you use a different profile. At
      worst, a withheld file makes the server authenticate again

    The server uses its own accounts only when the operator lists the service in
    `serve.server_accounts` and gives your API key `server_accounts` in `serve.users`.
    For any other service, a client that sends no credentials or cookies authenticates
    with nothing. For a listed service the client sends no credentials, cookies, or
    cache at all: the server picks one of its own accounts that works in your region and
    rotates through them. `--proxy ca` picks a `ca` account.

    `GET /api/services` advertises the regions those accounts cover. When your own
    region is not one of them and you set no `--proxy`, the client resolves a proxy for
    the first advertised region itself, so both sides sit in a region the account
    works in. This is a bare region query, so it skips Control D. A server-account
    service does not accept a `controld://` resolver from the client.

    The server responds immediately with a session ID and a status. Authentication
    runs in the background on the server.

=== "2. Interactive prompts (if needed)"

    Some services need a one-time code, PIN, or device confirmation. When the
    server's auth flow asks for input, the remote session enters `pending_input`. The
    server sends the prompt to the client, the client shows it to you locally, collects
    your answer, and sends it back. The server's auth thread resumes with your response.

    ```text
    Enter the 6-digit code sent to your email: 483920
    ```

    A client older than the `service_params` change sends service options as
    flat body keys only. A flat key that shares a name with a transport field
    (such as `profile`, which at the top level always means the credentials
    profile) no longer reaches the service; the server logs a warning naming
    the dropped key. Update the client to send service options under
    `service_params`.

    The server also mirrors the service's own log output (`self.log`) into a
    per-session buffer and sends each record to the client, which prints the records
    locally, so you see the server-side reason when a step fails.

=== "3. Titles + tracks"

    Once authenticated, the client fetches the title list, then the tracks for the
    chosen title. The tracks come back with playback URLs, and the server ships
    DASH/ISM manifests as compressed XML so the client can re-parse them locally for
    downloading. A service can build an AdaptationSet of its own that the served
    manifest does not contain. Each such track gets a one-track MPD in
    `track_manifests`, with the content periods after its own, and the client
    re-parses that instead. An HLS track whose service holds its media playlist as text
    gets that text in `hls_playlists`. The client drops the track when the text is not a
    media playlist with absolute `http` or `https` segment URIs. The client skips the same DASH periods as the server. Any
    `session_headers` and cookies the server used are merged into the
    client's local HTTP session. Each cookie in `session_cookie_jar` keeps its
    domain, path and `secure` flag, so it goes only to its own hosts. `session_cookies` carries
    the same cookies as names and values only, for older clients.

    For a music collection (an album, a playlist, an artist listing), the title list reply also
    has `collection`, with the facts of the collection itself, such as its kind, title, artist
    and totals. The client builds its collection with them. It ignores the keys of
    `collection` that it does not know, and stops with an error on a value of the wrong type.
    Without `collection`, for example from an older server, the client has the songs only.

    The tracks response repeats the title. A service can rewrite title fields inside
    `get_tracks`, so the client takes this copy in place of the one from the title
    list. Each track carries the full local field set. After the manifest re-parse the
    client overlays the JSON-safe part of the service-set `track.data`, so a service
    value wins over the parser's. An attachment that the service wrote to a file on the
    server travels as base64, and the client writes it to its own temp directory.

=== "4. Licensing"

    For a DRM-protected title the client either **proxies** its CDM challenge through
    the server, or, if `server_cdm: true`, asks the server to do the full CDM flow
    and return the content keys directly. See
    [Server-side vs. proxied CDM](#server-side-vs-proxied-cdm) below.

=== "5. Download + close"

    The client downloads, decrypts, and muxes locally. While it works, the open
    [remote session channel](#the-remote-session-channel) keeps the remote session alive,
    so a long download does not let the remote session expire. On
    completion, and also when `dl` exits early (`--list`, Ctrl+C, an error), it
    deletes the remote session (see [When the client ends a remote session](#when-the-client-ends-a-remote-session)).
    If the login belongs to the client, the `DELETE`
    request returns the updated cache files (for example a refreshed token) and the
    client saves them locally, so the **next** remote session can skip interactive
    authentication. The login belongs to the client when it succeeds and the
    remote session does not use a server account. This includes a pair code that
    the user approves on another device. A server-account login never does,
    and neither does a remote session on the server's device (see below).
    The client saves only the returned files that pass the same profile check it
    applies before it sends them, so a file for another profile cannot overwrite
    that profile's local file.

!!! tip "Renaming remote titles locally"
    You can rename titles for a remote service you do not have installed locally by
    adding a `title_map` under that service in your client `remote_services.<name>.services`
    config. The server sends raw titles. Your local map wins.

    This is deliberate: the server does **no** `title_map` remapping of its own and
    sends titles exactly as the service returns them. All remapping happens on the
    client, applied to the titles the server sends back. It keeps the final output
    name fully under the client's control and lets you rename titles even for
    services you have no local install of.

---

## Server-side vs. proxied CDM

There are two ways DRM keys get resolved, chosen by the client's `server_cdm` flag.

=== "Proxied CDM (server_cdm: false)"

    Your **local CDM** builds the license challenge. The client sends that challenge
    to `POST /api/session/{id}/license`, the server forwards it to the service, and
    the raw license bytes come back for your local CDM to parse.

    - Keeps your CDM local. The server only relays the license request.
    - Used when `server_cdm` is `false`, or when it is unset and the API key has no server
      CDM for the service.
    - Also used for a run with `dl --cdm <name>`, and, when `server_cdm` is unset, for a
      service whose own entry in your `cdm` config named the loaded device. In each case the client sends
      `server_cdm: false` when it creates the remote session, and the server builds the
      service on your device even when the API key has the server CDM.
    - A service option that the service lists in `SERVER_DEVICE_OPTIONS` keeps the server
      CDM, and the service gets the server's device whatever device you have. From a server
      `cdm` entry with a device for both DRM systems, it gets the device that the entry
      lists first. The server reads the option from `service_params`, or from the top level of
      a request that has no `service_params`. The create response gives the result in
      `server_cdm`, and the client shows a warning when the server did not apply its choice.
    - The service on the server sees your device, not the server's: its DRM system,
      security level, system ID and device type. A CDM call that the service makes
      (for example a session-key exchange at login) goes to your client as a `cdm_call`,
      and your local CDM answers it. See [Your own device identity](#your-own-device-identity).

=== "Server-side CDM (server_cdm: true)"

    The **server's CDM** does everything. The client sends track IDs (or a PSSH),
    the server checks its key vaults, loads the device configured for your API key,
    runs the CDM flow, and returns `KID:KEY` pairs directly. The client needs no
    CDM. When the server's `cdm` entry for the service names a `widevine` and a
    `playready` device, the server loads the device of your local CDM's DRM system.
    See [`cdm`](../../reference/configuration/drm.md).

    - Enable with `server_cdm: true` in the server entry.
    - The server tells the client which DRM type it used
      (`widevine` or `playready`).
    - A content key the server took from its own vault is unproven. The response
      lists its KID in `vault_keys`, the client decrypts and checks that the output
      decodes, and a wrong pair goes back to `POST /api/session/{id}/keys/bad`. The
      server flags the pair in every local vault it holds, reports it to the vault
      that served it, and the next licence for that KID skips the pair and reaches
      the CDM. When the CDM returns the same pair, the server removes the flag,
      because then the client's check was wrong. A server with no local SQLite
      vault cannot store the flag. The server accepts a report only for a pair it
      served to that remote session, and does not flag a pair its CDM licensed.
      The client never learns the server vault names.
    - A content key in the client's own vaults goes first, even when the server
      already answered. The client proves it, and a server key waits as the next
      candidate.
    - When the server licence fails, or the server gives a track no content key, your
      own device licenses the track only when the `cdm` entry for the service names the
      loaded device (see [`remote_services`](../../reference/configuration/services.md#remote_services)).
      Otherwise, or when that device also fails, the run stops at the licence step of
      that track with one `DRM_ERROR` line.

!!! note "A DRM type that the client does not know"
    The client rebuilds the DRM of each track from the track list of the server. When the server
    sends a DRM `type` that the client does not know, the client stops the title with one
    `DRM_ERROR` line that names the type. Update the client to the version of the server.

!!! note "A height limit on the server CDM"
    An API key with `server_cdm_max_height` gets the server CDM only up to that height. The
    session create response tells the client who licenses the session in `server_cdm` and gives
    the limit in `server_cdm_max_height`. In a server CDM session, the batch licence response
    lists each track the server refused to license live under `capped_tracks`. A single-track
    server CDM licence answers `403 SERVER_CDM_CAPPED` for such a track. In both cases the client
    reads its own key vaults first, then licenses those tracks in proxy mode with its own local
    CDM. When the track has no DRM of that CDM's system, the client uses the device that its own
    `cdm` entry names for the track's DRM system. With no such device, the download of that track
    stops. See
    [`server_cdm_max_height`](../../reference/configuration/services.md).

### Your own device identity

A service can need more than a licence challenge from your device: an ESN, model keys, or a
session-key exchange that runs on the CDM. The device never leaves your machine. Only these cross
the wire:

- **Device facts.** When it creates the remote session, the client sends its DRM system, security level,
  system ID and device type. The service sees a stand-in with these facts.
- **CDM calls.** When the service calls the CDM, the server sends a `cdm_call` to the client
  and waits. The client makes the challenge, or parses the licence, on its own CDM. When
  the service closes a CDM session, the server sends a `close` call, because a CDM holds
  only a few sessions. The server sends each call on the remote session channel. Without
  the channel, the client polls for calls during login and while one of its own requests
  runs service code, so an idle remote session sends nothing extra.
- **Session keys only.** A `keys` call returns Widevine `OPERATOR_SESSION` and `SIGNING`
  keys. It never returns a content key, and the client refuses a PlayReady `keys` call.
  So a server cannot use your device to license titles for itself.
- **Identity config.** A service names the config keys a client may send (for example
  `esn`, `Kpe`, `Kph`, `esn_map`). The server lists them in the service listing as
  `client_config`. The client sends only those keys, from its own `services: <TAG>:`
  block in `unshackle.yaml`. When the client sends an identity, the server drops its own
  value for each of those keys, so the two identities never mix. A mapping (such as
  `esn_map`) merges the client's entries over the server's. A client entry replaces a
  server entry with the same key, also when the server's key is a number. The server keeps
  these values in the remote session's memory only.

A service can also offer an option that builds the remote session on the server's own
device and identity, for the quality that device reaches. The session then makes no live
licence at all: each content key comes from the server vault or the client's own vaults,
and a content key that no vault holds stops the download with an error that names its KID,
when the client knows it. The create response sets `server_device` to `true` for such a
remote session. The service then uses the server's own config: the client's identity
values do not apply, but its preferences do (see [Your preferences](#your-preferences)). The client reads the
server vault only when the API key has the `server_vault` grant (or `server_cdm`); without
it, the client reads only its own vaults. The login tokens of such a remote session hold the
server's device identity, so the server keeps them: `DELETE` returns no cache files, and the
HTTP session headers and `track.data` lose their secret-looking keys, as for a server login.

!!! note "The server vault in a session your device licenses"
    With the `server_vault` grant (or `server_cdm`) on the API key, a remote session that your own
    device licenses still takes content keys from the server vault. The server tries the
    vault first. A track that no server vault holds goes back to your device. See
    [`server_vault`](../../reference/configuration/services.md).

### Your preferences

The `preferences` block of a service is the place for user choices, such as a metadata
language or a subtitle format. It is not an identity, so it crosses `--remote` in every
licensing mode, whatever CDM the client has, and no service declares anything for it:

- The client sends each entry of its own `services: <TAG>: preferences:` block in
  `unshackle.yaml` that is a string, a number or a boolean. It leaves out other entries and
  logs one debug line for each.
- The server merges the entries key by key over its own `preferences` block for that
  service. An entry that the client sends replaces the server's value, and a config key that
  the client does not send keeps the server's value. The entries never count as an identity,
  and they stay when the service builds the remote session on the server's device.
- The server refuses a `preferences` value that is not an object of strings, numbers and
  booleans with `INVALID_INPUT`.

A service reads its preferences from `self.config["preferences"]`, locally and over
`--remote` alike. Keep a value that changes the server's account (a profile, an account
type) out of `preferences` unless every client of the server may choose it: a server
account is shared, and the service can store the choice in its cache.

---

## Remote session lifecycle and expiry

Remote sessions live in an **in-memory store on the server**. They expire on a timer, or when their client is gone. You
generally never touch this directly, but it explains behaviour you might observe.

| Behavior | Value | Notes |
|---|---|---|
| Idle session TTL | **300s** (5 min) default | Refreshed on every request to the session and when a `titles` or `tracks` request ends. A remote session does not reach this limit while a request works on it or while its remote session channel is open |
| Client presence | **180s**, **150s** or **90s** | The time that a client can be silent after it lost its channel, after `create`, or after it closed its channel. See [Client presence](#client-presence) |
| Max concurrent sessions | **100** default | When full, the least recently used remote session of the API key that holds the most is evicted. A remote session that a request works on goes last |
| Auth/input timeout | **600s** (10 min) | A remote session that still logs in, a prompt included, can stay idle for the larger of the TTL and this value, unless its client is gone |
| Cleanup sweep | every 5s | Expired sessions are removed and their input prompts cancelled |

!!! note "Auth is never rushed"
    A remote session that is still `authenticating` or waiting on `pending_input` can stay
    idle for the larger of `session_ttl` and 600s. This gives you time to enter an interactive
    code without the remote session vanishing mid-prompt. The client must stay: it keeps its
    channel open, or it polls.

The TTL and max-session limits are read from server config:

```yaml title="unshackle.yaml (server)"
serve:
  session_ttl: 300     # seconds a session may sit idle
  max_sessions: 100    # cap on concurrent sessions
```

---

## Security properties worth knowing

- **API key required.** Every remote session request carries `X-Secret-Key`. The
  server rejects requests without a valid API key (health check aside). See
  [Authentication](authentication.md).
- **IP binding.** A remote session records the creator's IP when the server makes it.
  If a later request for the same remote session comes from a different IP, the server
  returns `403 FORBIDDEN`. Remote sessions are not portable between hosts.
- **Namespaced, isolated cache.** Each remote session gets its own cache directory,
  namespaced by a hash of the API key and the remote session ID, so remote sessions
  cannot read each other's cached tokens. The server deletes the directory when the
  remote session ends. A remote session that uses a server account (`serve.server_accounts`)
  gets a persistent per-account cache instead, so the account's tokens outlive the
  remote session. A service can name cache files that hold its device identity in
  `Service.IDENTITY_CACHE`. A remote session on the server's device, or of an API key with its
  own device config, writes those files to a directory of the API key, outside the remote
  session's directory, so the server never sends them to the client and never takes them from
  the client, and the next remote session of that
  API key reads them again. The server and the client both refuse a forwarded cache file that is not
  JSON or that names a type other than a date or time, and the service then authenticates again.
- **A tunnel belongs to its API key.** The server accepts `tunnel:<id>` only from the API key
  that opened the tunnel. Its SOCKS5 proxy listens on loopback only, and it needs a username and
  password for that tunnel, so a raw `socks5h://127.0.0.1:<port>` proxy from a client fails.
- **Only the client dials.** The server ignores a request from the client to open a
  connection, so a tunnel never gives a client access to the server's network.
- **The server redacts secrets in logs.** It redacts remote session IDs, service tags,
  and other user values before it writes them to the log.

---

## Developer reference

!!! info "This section is for developers"
    The material below documents the server-side implementation and the HTTP
    contract. End users configuring a client can stop at the sections above.

### Remote session endpoints

The server mounts all these routes, even in `--remote-only` mode. Paths use the
`session_id` that `create` returns.

!!! note "Why `--remote-only` exists"
    `--remote-only` narrows the server to only the health, services, search, and
    remote session subset (and emits CORS headers), precisely so it is safe to sit behind
    Cloudflare or serve cross-origin browser clients. That trimmed surface, rather
    than the full `--api-only` mode, is what makes a CORS/Cloudflare-fronted
    deployment practical: reach for it when the server is public-facing or accessed
    from a browser origin, not when you want only the local HTTP API.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/session/create` | Build + authenticate a service instance; returns a session ID immediately |
| `GET` | `/api/tunnel` | WebSocket that relays the connections of a `tunnel:<id>` proxy to the client; `?id=` reconnects, close code 1000 frees the tunnel at once |
| `GET` | `/api/tunnel/check?id=` | Exit IP address and lookup time through the caller's tunnel, for `unshackle tunnel-test` |
| `GET` | `/api/session/{id}/titles` | Fetch and cache the title list |
| `POST` | `/api/session/{id}/tracks` | Resolve tracks, manifests, chapters, headers/cookies for a title |
| `POST` | `/api/session/{id}/segments` | Resolve per-segment/track download descriptors |
| `POST` | `/api/session/{id}/segment_filter` | Unwanted HLS segment URIs for one track (ads, bumpers) |
| `POST` | `/api/session/{id}/samples` | Decrypt the cbcs samples of a track the service decrypts itself |
| `POST` | `/api/session/{id}/license` | DRM licensing (proxy or server CDM) |
| `POST` | `/api/session/{id}/keys` | Store the content keys the client proved on a track |
| `POST` | `/api/session/{id}/keys/bad` | Report a server-vault content key that did not decrypt |
| `GET` | `/api/session/{id}/channel` | WebSocket of the [remote session channel](#the-remote-session-channel): the messages the server starts, and the client's answers; `?since=` is the last log `seq` the client has |
| `GET` | `/api/session/{id}/logs` | Drain the service's server-side log output (polling fallback) |
| `GET` | `/api/session/{id}/prompt` | Poll interactive auth status / pending prompt (polling fallback) |
| `POST` | `/api/session/{id}/prompt` | Submit an answer to a pending prompt (polling fallback) |
| `GET` | `/api/session/{id}` | Session info (validity, TTL, counts) |
| `DELETE` | `/api/session/{id}` | Close the remote session, return updated cache, clean up |

### Create: request and response

`POST /api/session/create` requires `service` and `title_id`. It also accepts `session_id` (the ID of the remote session,
as the canonical text of a version 4 UUID; a create of the same API key and IP with the same ID replaces that remote
session when the new one is stored, and the server answers the ID of another API key or IP with `403 FORBIDDEN`),
`credentials`, `cookies` (base64 of zlib-compressed Netscape cookie file), `proxy`,
`no_proxy`, `profile`, `cache` (a map of `filename → base64(zlib(bytes))`),
`client_region`, `server_cdm` (`false` when the user picked the local CDM), `cdm_type`, `cdm_security_level`, `cdm_relay` (`true` when the client
answers CDM calls; a plugin `cdm_type` gets no relay), `cdm_system_id` and `cdm_device_type` (Widevine only), `service_config`
(the identity config keys the service lists in `client_config`, and the client's
[preferences](#your-preferences)), `plugins` (the version of each DRM plugin of the
client and the values of the plugin device attributes that the plugin names in `device_facts`; see
[endpoints](endpoints.md#post-apisessioncreate)), `client` (a freeform identity
object the dashboard shows as sent), and the track-selection hints `range_`, `vcodec`,
`quality`, `best_available`, `generate_dv`, plus arbitrary service CLI options
(`additionalProperties: true`).

`dl_params` holds the `dl` track selection: `lang`, `v_lang`, `a_lang` and `s_lang`
(arrays of language strings), `acodec` (an array of audio codec names, such as
`EC3`), and `forced_subs` and `exact_lang` (booleans). The server gives these values to the
service in `ctx.parent.params`, never as service options, so a service option
with the same name, such as an own `--lang`, does not get them. The server uses
the `dl` default for each absent value: `lang` is `["orig"]`,
`v_lang`, `a_lang` and `acodec` are `[]`, and `forced_subs` and `exact_lang` are `false`. The
server refuses a malformed value and an unknown codec or range name with
`INVALID_PARAMETERS`. An empty array is a valid value and stays empty.

The server does not forward the `dl` mode flags: `video_only`, `audio_only`,
`subs_only`, `chapters_only`, `list_`, `skip_dl`, `sub_format`,
`no_attachments`, `audio_description`, `audio_description_only` and
`forced_subs_only`. A service that reads one of them to skip work fetches more on
the server, but the result is the same.

In a client-login session (not a server account), the server gives the service
the client's `profile` in `ctx.parent.params`, the same as a local run with that
profile. The profile name keys the service's token cache, so the cache files
the client sends and gets back belong to that profile. A service can also use
the name to select per-profile entries in the server's service config, such as
a per-profile ESN.

The response returns **before** authentication finishes:

```json
{ "session_id": "...uuid4...", "service": "EXAMPLE", "status": "authenticating",
  "server_cdm": false, "server_cdm_max_height": null, "server_vault": true, "server_device": false }
```

`server_vault` tells the client that the server vault serves a remote session its own device
licenses. `server_device` tells it that the service runs on the server's device, so every
content key comes from a vault.

Authentication runs on a background thread (`asyncio.to_thread(authenticate, ...)`).
The remote session starts in `AUTHENTICATING`. The client opens the remote session
channel and waits on it until the login state is `authenticated` (or `failed`). A client
without the channel polls the prompt endpoint for that state.

### Interactive auth: the `InputBridge`

When the service calls its input function during `authenticate()` on the server
thread, an `InputBridge` pauses that thread and exposes the prompt to the HTTP
layer.

- `AuthStatus` values: `authenticating`, `pending_input`, `authenticated`, `failed`.
- `InputBridge.request_input(prompt, timeout=600, qr=None)` blocks the sync auth thread on a
  `threading.Event` until `submit_response()` or `cancel()` fires.
- A timeout raises `TimeoutError`. The remote session becomes `FAILED` when that error ends the login.
- A prompt after authentication (in `get_titles()`, `get_tracks()` or licensing) goes to
  the client on an open remote session channel. Without the channel it raises `RuntimeError`
  at once: the client polls for prompts only during authentication, so no answer can come.
- A CDM call (`InputBridge.request_cdm`) works during and after authentication, because the
  channel carries it, or the client polls while its own requests run. A call that no client fetches within 10 seconds
  fails then, because no client is listening. A fetched call waits 60 seconds for its answer.
  The call leaves the auth status as it was. An answer never marks the remote session as client-authenticated.
- `AUTH_INPUT_TIMEOUT = 600.0` seconds. An `AUTHENTICATING` remote session expires in the store after
  the larger of `session_ttl` and this value, or when its client is gone. A remote session that waits on a prompt stays `AUTHENTICATING`.

`GET /api/session/{id}/prompt` returns one of:

```json
{ "status": "authenticated" }
{ "status": "authenticating" }
{ "status": "pending_input", "prompt": "Enter code: " }
{ "status": "pending_input", "prompt": "Scan the code, then press Enter", "qr": "https://login.example/scan" }
{ "status": "pending_input", "prompt": "...", "cdm_call": { "op": "challenge", "drm": "widevine", "init_data": "...", "license_type": "OFFLINE", "privacy_mode": true, "service_certificate": "..." } }
{ "status": "failed", "error": "...message..." }
```

A `cdm_call` comes first, in any auth state. The client answers it with a JSON object in
`response`: `{"session": "...", "challenge": "<base64>"}` for `challenge`,
`{"keys": [{"kid", "type", "key", "permissions"}]}` for `keys`, `{}` for `close`, or
`{"error": "..."}` when its CDM refuses. An older client refuses `close`, and the server
ignores that refusal. An answered call stops being pending at once, so a client that polls again
straight away does not see it twice.

A missing remote session returns `404 SESSION_NOT_FOUND`. An IP mismatch returns
`403 FORBIDDEN`. `POST /api/session/{id}/prompt` takes `{ "response": "..." }` and
returns `{ "status": "accepted" }`. A post with no pending prompt is an
`INVALID_INPUT` error.

### The remote session channel

`GET /api/session/{id}/channel` is a WebSocket that carries only the messages the server
starts. Titles, tracks, licences, samples, the segment filter, bad content key reports, create
and delete stay HTTP requests. The route takes the same API key and ownership checks as the
other remote session routes.

Each message is a JSON text frame with a `type` field:

| `type` | From | Fields | Meaning |
|---|---|---|---|
| `prompt` | server | `id`, `prompt`, `qr` | The service asks the user for input; `qr`, when present, is the text of a QR code to draw with it |
| `cdm_call` | server | `id`, `call` | The service calls the client's CDM; `call` has the shape of the prompt route's `cdm_call` |
| `log` | server | `seq`, `level`, `message`, `ts`, `qr` | One record of the service log, with the same redaction as `GET /logs`; `qr`, when present, is the text of a QR code to draw under the message |
| `status` | server | `status`, `error` | The login state, as the `status` of `GET /prompt` |
| `drain` | server | `draining` | The operator started or stopped a drain before a restart |
| `answer` | client | `id`, `response`, `error` | The answer to the `prompt` or `cdm_call` with this `id`; `error` says why the client cannot answer a prompt, and the service stops at once |

When the client connects, the server first sends the log records after `since`, the drain
state, the prompts and CDM calls that the client did not answer, and the login state. A log
record can arrive twice, after a reconnect; the client skips a `seq` it already has. Each
prompt and CDM call goes to one path only: the channel, or the prompt routes.

The server closes the channel with code `4404` when the remote session ends: a delete, an
expiry, an eviction, or a server shutdown. The client then stops reconnecting, and its next
request finds the remote session gone.

The client polls the prompt and logs routes, and sends keep-alive requests, in these cases:

- A gateway in front of the server refuses the WebSocket upgrade, or the connection fails, when
  the client creates the remote session. The client polls for the life of the process and logs
  the refusal at debug level only.
- The channel drops. The client polls until it reconnects, with a backoff from 1 to 30 seconds.

### `SessionStore` internals

Source: `unshackle/core/api/session_store.py`. A singleton you get from
`get_session_store()`.

- **Config-driven limits.** `serve.session_ttl` (default `300`) and
  `serve.max_sessions` (default `100`) are read as properties, so config changes
  take effect without recreating the store.
- **`creating()`** holds the ID of a remote session while its `create` handler works, and refuses an ID that another API
  key or IP has. **`end_pending()`** ends such a create for a `DELETE`, and then `create()` stores nothing.
- **`create()`** evicts the least-recently-accessed remote session of the API key that holds the most when at capacity,
  then stores a complete `SessionEntry` from the fields of the `create` handler and publishes the `create` event.
- **Expiry.** `get()` and `cleanup_expired()` use one rule. A remote session expires when its client is gone
  ([Client presence](#client-presence)), also while a request holds it. A remote session that no request holds
  also expires when it is idle for longer than `ttl`. While its login runs (`AUTHENTICATING`), the limit is
  the larger of `ttl` and `AUTH_INPUT_TIMEOUT`.
- **`get()`** refreshes `last_accessed` and `idle_since` through `touch()`. It returns `None` and
  deletes the entry when the remote session has expired.
- **`cleanup_expired()`** runs every 5s and removes each expired remote session.
- **Removal.** Eviction, expiry and `delete()` end the remote session the same way: they cancel its
  `InputBridge`, close its channel, send the `delete` dashboard event, schedule a staged service reload
  and delete its cache directory (pruning empty parent dirs up to, but not including, the cache root). A request
  that waits for the remote session then answers `SESSION_NOT_FOUND` and starts no service code. So does a request
  whose service code waits on the client for a prompt or a CDM call, whatever that code does next. A service thread
  that runs can still write to the cache directory, so a task deletes the directory again after the last request.
- **`track_login(task)`** keeps each login task of `session/create`, and each task that deletes a cache directory
  again, until it ends.
- **Shutdown.** First, `close_channels()` cancels each `InputBridge` and closes each channel, so no request waits
  for a client while the server waits for its requests. Then the server calls **`close()`**. It ends each open
  remote session and deletes the cache directory of each one. It sends no dashboard event
  and schedules no reload. It then waits up to 5 seconds for each tracked task that still runs, and stops the sweep.
  Within that time, a login that ends deletes its cache directory again.
- **Relay.** A server that relays to a `remote_services` server runs **`end_remote_pool()`** after `close_channels()`.
  It starts the end of each remote login that waits, and of all idle pooled remote sessions at the same time. A list
  call whose login it ends, or whose login comes later, gets `SERVER_DRAINING`. A request in flight finishes first. Every
  5 seconds until it has stopped, the server ends each request that opens its lost remote session again. Then
  **`close_remote_pool()`** ends the rest and waits up to 5 seconds for each `DELETE` request. The exit of the process
  waits for an end that still runs.
- **Signals.** The first `SIGTERM` starts the shutdown, and the server ignores each later one. A second Ctrl+C forces
  the end. On Windows only Ctrl+C starts the shutdown.

`SessionEntry` fields:

| Field | Description |
|---|---|
| `session_id` | UUID4 string: the one of the create request, else one that the server makes |
| `service_tag` | Normalized service tag |
| `service_instance` | The authenticated service object kept alive between calls |
| `titles` / `title_map` | Result of `get_titles()` and a `title_id → Title` map |
| `tracks` / `tracks_by_title` / `chapters_by_title` | Cached resolved tracks and chapters |
| `creator_ip` | IP recorded at create time for IP-binding checks |
| `cache_tag` | Per-session cache directory tag |
| `input_bridge` | `InputBridge` for interactive auth, if any |
| `auth_status` / `auth_error` | Current `AuthStatus`, read from `input_bridge` (`AUTHENTICATED` without one), and last error message |
| `presence` | `ClientPresence`: the state of the client and its last sign of life |
| `created_at` / `last_accessed` | Timestamps; `last_accessed` drives LRU eviction |
| `idle_since` | Monotonic time of the last access; it drives the TTL, so a step of the system clock expires no remote session |

### Client presence

Source: `unshackle/core/api/client_presence.py`. The server knows a client by its channel, its requests and its
`create`. Each state has a limit for the silence of the client. At the limit, the server ends the remote session.

| State | When | Limit |
|---|---|---|
| awaited | The client gave the remote session its ID in `create`, and has sent no request and opened no channel since | 150s |
| polling | The client has had no channel | The TTL rule only |
| present | The channel is open | None |
| away | The channel closed with any code except 1000, the connection broke, or the server closed the channel | 180s, or half of `session_ttl` when that is more |
| left | The client closed the channel with code 1000 | 90s |

- **Sign of life.** A request of the client for the remote session, or a new channel, starts the time again. The end
  of a request does not. A request after the state left makes the state away.
- **Work in progress.** A request that still works for the client does not keep the remote session past the limit.
- **Login.** A client that is away or left does not get the 600s of a login. Its login ends with the remote session.
- **TTL.** The limit never makes a remote session stay for longer than the TTL rule lets it.
- **The `DELETE`.** The client closes its channel and then sends the `DELETE`, whose answer has the login cache.
  Thus the close does not end the remote session at once.
- **A silent loss.** A client that the network cuts off sends no close. The server sends a ping after 20s without
  data, and counts the client as away when no answer comes in 10s.

### Per-session cache namespacing

The `create` handler builds a `Cacher` namespaced as:

```text
_sessions/<pbkdf2_hmac(sha256, X-Secret-Key, "unshackle-session-ns", 100000)[:12]>/<uuid4>/<service>
```

The server makes a new UUID for each `create`, so a `create` that takes over a session ID never shares a directory
with the one before it.

The handler writes forwarded `cache` files into that directory before authentication.
On `DELETE`, when the login belongs to the client (`client_auth`) and the remote
session does not run on the server's device, the handler harvests updated cache files from the whole directory tree (compressing each
with zlib and base64-encoding, **excluding** `titles_*` files) and returns them
under a `cache` field, so the client can keep refreshed tokens. A remote session on the
server's device keeps the files of the service's `IDENTITY_CACHE` in
`_identity/<namespace>/<service>` instead, so they are never in that tree. Each cache key
is the file path relative to that directory, with `/` separators and no `.json`
suffix, which is the `Cacher` cache key the service reads it with:

```json
{
  "status": "ok",
  "cache": {
    "tokens": "...base64(zlib(bytes))...",
    "session_web/<sha1>": "...base64(zlib(bytes))..."
  }
}
```

Both sides reject a cache key with a drive letter, a root, a `..` segment, an empty
segment, or more than 8 segments before it becomes a path, so a peer cannot write
outside the cache directory. Both sides also refuse a `cache` map with more than
256 entries, and the server refuses the request body of a remote session creation or of a search when it is larger than 8 MiB. The server also refuses a `cache` map whose files inflate to more than 16 MiB in total, with `400 INVALID_INPUT`. It checks every entry before it writes a file, and it removes the cache directory of a remote session creation that fails. The client gives a warning when it has more than 256 cache files or more than 16 MiB to send. It also stops saving the cache files that a server returns at 16 MiB. The server skips a cache key it cannot write, such as one that names an
existing file as a directory, and logs a warning.

### Remote session info response

`GET /api/session/{id}`:

```json
{
  "session_id": "...",
  "service": "EXAMPLE",
  "valid": true,
  "expires_in": 300,
  "draining": false,
  "track_count": 12,
  "title_count": 40
}
```

`draining` is `true` after the operator starts a drain before a restart. The client checks
it before each title, so it knows of the restart before it occurs. With an open remote session
channel the client reads the `drain` message and sends no request.

!!! warning "`expires_in` is the configured TTL, not time remaining"
    The `expires_in` value reports the store's configured `session_ttl`, not the
    seconds left before this specific remote session expires.

### Reference client: `RemoteService`

Source: `unshackle/core/remote_service.py`. This is the canonical consumer of the
remote session API and a good template for any client. The routes, the `AuthStatus` values,
the error codes and the request and reply shapes that it shares with the server are in
`unshackle/core/remote_protocol.py`.

- **`RemoteClient.request`** sets `X-Secret-Key` and `User-Agent: unshackle/<version>`,
  uses the server's `timeout` from `remote_services` (default 120s) as the read timeout,
  and treats any `status_code >= 400` as fatal: it logs `Server error [<error_code>]: <message>`
  and raises `SystemExit(1)`. A `200` body with `"status": "error"` is also fatal (see
  the heartbeat below).
- **Heartbeat.** The `titles`, `tracks` and `license` routes send a newline every 30s while
  the service works. The read timeout starts again at each byte, so a slow request stays
  open for as long as the server works on it, and a reverse proxy does not close it as
  idle. A route that answers within 30s sends the usual response. After 30s the status
  is already `200`, so a failure after that time arrives as the usual error body with
  status `200`. Your client must check `status` in the body. JSON parsers ignore the
  leading newlines. The server does not gzip-compress a heartbeat response, because gzip
  output cannot start before the body is ready.
- **Retries.** The download-side HTTP session mounts an adapter with
  `Retry(total=5, backoff_factor=0.2, status_forcelist=[429, 500, 502, 503, 504])`.
- **Flow.** `authenticate()` → `create` (+ open the remote session channel, or poll `prompt`
  every 2s without it, up to a 600s deadline, answering `pending_input` prompts. With stdin closed the client logs an
  error and raises `SystemExit(1)` instead of posting an empty answer) → `get_titles()` → `get_tracks()`
  (merging returned `session_headers`/`session_cookie_jar`, re-parsing `manifests`) →
  get the licence in proxy mode or `server_cdm` mode → `close()` (`DELETE`, saving any returned
  `cache`).
- **ID.** The client gives the remote session its ID: a version 4 UUID in the `session_id` of `create`. It uses
  the ID of the reply, so a server that ignores the field also works.
- **Server restarts.** The server keeps remote sessions in memory only, so a restart
  loses them all. The client recovers in two ways:
    - A drain announced through `draining`: the client finishes the current title, then
      deletes its remote session, so the drain can end and the refreshed cache comes back.
      It waits until `/api/health` reports the restarted server without `draining`,
      opens a new remote session, and continues with the next title.
    - A lost remote session (`SESSION_NOT_FOUND`, a connection error, an answer cut off
      after its headers, a timeout, a closed tunnel or a gateway error page): the client waits
      for `/api/health`, then checks the old remote session. A live remote session takes the
      call again only after a connection error, because a timed-out call can already have run.
      A cut-off answer counts as a connection error, so the server can run that call twice. A lost one is replaced: the
      client deletes the old one when the server did not answer `SESSION_NOT_FOUND` for the call, and
      saves the cache that comes back. It then opens a new remote session, sends `titles` and the current title's `tracks`
      again, and then sends the failed call again. A title or track that the new remote session
      gives another ID keeps its old ID on the client, and the client sends the new ID. The client matches a title by season and episode number, and a track by its
      attributes.

    The client waits up to 30 minutes for the server, which covers a deploy's drain. A Ctrl+C
    ends this wait. The client stops with an error if the new remote session licenses differently from the old one,
    for example after a change to the API key's `server_cdm` grant. An interactive login
    asks for its input again.
- **Server resolution.** `resolve_server()` reads `config.remote_services.<name>`
  into `{url, api_key, services, server_cdm}`. It puts the `server_cdm` flag into a
  copy of the services map as `_server_cdm`, and never changes the loaded config.
- **Optional routes.** A call to a route that an older server can lack (the segment filter,
  bad content key reports, the log poll) counts as empty only when the server answers 404
  with no `error_code`. Any other error stops the call: a segment filter that fails on the
  server stops the track download, and the client never keeps every segment in its place.

### When the client ends a remote session

Source: `unshackle/core/remote_lifetime.py`. One owner holds the remote session, its tunnel and its channel
from before the first request until the server answers the `DELETE`. It closes the channel, sends the `DELETE`,
saves the returned cache and then stops the tunnel. It does so:

- when `dl` has finished every title, before the run post-scripts
- when the process exits: `--list`, an error, or Ctrl+C in any step, also before `create` answers
- when a signal or a closed console stops the process, or the cancel of a download job stops its worker
- when the login or any other step of the opening fails, or `create` times out or its answer is cut off
- when a serve that relays for a REST client closes its pooled remote session
- when such a serve stops: each remote login that waits, and all idle pooled remote sessions at the same time

The `DELETE` has a connect and read timeout of 15s each. The client sends it again only once, when a gateway answers with
an error page or asks for the API key in the other header. It does not wait for a rate limit.

A Ctrl+C during the downloads cancels the run. The client waits for the download threads and for the content keys that
still go to the vaults, and then ends the remote session. The cancel ends each wait of a download thread within 0.5s:
the wait for a server that restarts, for a rate limit and for a login. A cancelled thread opens no new remote session,
and the client deletes a remote session that a thread opens at that moment. The cancel does not stop a request that the
server already has: the client waits for its answer. A failed track is no cancel, so the next title can open
a new remote session.

While the client ends a remote session, it ignores the first Ctrl+C, so it does not lose the returned cache. The next
Ctrl+C stops the wait at once, and the process then waits for no other end. The count of Ctrl+C is one for the process.
When the run itself called the end, after the last title, that Ctrl+C also stops the run. On Windows, a Ctrl+C
counts when the network read that blocks returns, so the 15s timeout limits the wait. After the end, no thread of the
client opens a remote session again.

`SIGHUP` (a closed terminal) and `SIGTERM` stop `dl`, `search` and `tunnel-test` as Ctrl+C does, with an exit code other
than 0. Three things are different:

- The `DELETE` goes first: before the wait for the download threads, for a CDM call and for the channel.
- The process ends 8s after the first signal at the latest, also when the server does not answer.
- A later signal changes nothing, and Ctrl+C keeps its own count.

After `SIGHUP` the process writes nothing more to a terminal. A redirected output gets each line. `nohup` keeps its effect.
Source: `unshackle/core/process_exit.py`.

On Windows, a closed console window and Ctrl+Break send the `DELETE` and then end the process, without the rest of the
Ctrl+C steps. The system gives a closed window about 5s. A kill (`SIGKILL`, a Windows task end, the cancel of a download
job on Windows) sends no `DELETE`, so only the server ends the remote session, at its own limits.

A cancelled job that uses a remote server sends the `DELETE` for at most 4s, then its worker ends.

The `DELETE` can arrive while the server still works on `create`. The server then answers `200` with no cache, and
the `create` makes no remote session, starts no login and answers `404 SESSION_NOT_FOUND`.

---

## Troubleshooting

!!! example "\"Could not connect to remote server at ...\""
    The client could not reach the URL. Make sure that `unshackle serve` operates on
    the server, the `url`/port in `remote_services` are correct (default port `8786`),
    and any firewall or reverse proxy allows the connection.

!!! example "`403 FORBIDDEN` mid-download"
    The request came from a different IP than the one that made the remote session.
    Remote sessions are IP-bound. Do not move between networks (or NAT egress IPs) during a
    remote download.

!!! example "Auth times out or the prompt never resolves"
    Interactive auth allows up to 600s. If you miss that window, the server marks the
    remote session `failed` and cleans it up. Operate the download again. If the server
    never prompts you, make sure that the credentials and cookies the client forwarded
    are valid for the service.

!!! example "\"Multiple remote services configured. Use --server ...\""
    You have more than one entry under `remote_services`. Pass `--server <name>`
    to pick one.
