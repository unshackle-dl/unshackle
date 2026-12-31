# Troubleshooting & Debugging

When a download fails, a service misbehaves, or unshackle cannot get a content key, unshackle gives you three tools to find out why:

- **Debug logging**: verbose `DEBUG`-level console output plus a structured, machine-readable log file.
- **[`unshackle env`](#checking-your-environment)**: make sure that unshackle finds the external tools it depends on, and see exactly which directories and config file are in use.
- **Targeted toggles**: `debug_keys` and `debug_requests` for the two areas (DRM keys and raw HTTP traffic) that are deliberately quiet by default.

The sections below cover how to enable each of them, how to read what they give, and which diagnostic fits which failure mode.

---

## Turning on debug logging

There are two independent ways to enable debug logging, and they do slightly different things.

=== "The `-d` / `--debug` flag"

    The root-level flag turns on verbose logging for a single invocation:

    ```console
    unshackle -d dl SERVICE TITLE_ID
    ```

    It must come **before** the subcommand, because it is an option on the root `unshackle` command, not on `dl`.

    `-d` does three things:

    1. Sets the console log level to `DEBUG`, so every module logs its full detail.
    2. Enables the structured JSON debug log file (see [below](#the-structured-json-debug-log)).
    3. Adds source-path annotations to console log lines (which file and line each message came from).

=== "The `debug` config key"

    To make debug logging the default for every run without typing `-d` each time, set it in your `unshackle.yaml`:

    ```yaml
    debug: true
    ```

    or with the [`cfg`](cli-reference.md#cfg) command:

    ```console
    unshackle cfg debug true
    ```

    !!! note "`debug: true` is not identical to `-d`"
        The `debug` config key enables the **JSON debug log file**, but it does **not** raise the console to `DEBUG` level and does not add source-path annotations. Those only happen when you pass the `-d` flag. Use the flag when you want to *watch* the verbose output live. Use the config key when you want only the log file written every time. Passing `-d` is the most complete option, and you can combine both.

!!! warning "Debug logging can be noisy and revealing"
    Debug output is verbose and includes request metadata, service internals, and stack traces. unshackle automatically redacts secrets, URLs, and local paths (see [Redaction](#what-gets-redacted)), but you should still read a log before you share it publicly.

---

## The structured JSON debug log

Beyond the console output, unshackle writes a structured log in [JSON Lines](https://jsonlines.org/) format: one complete JSON object per line. You can filter, examine, and analyse this file with standard tooling (`jq`, `grep`, a text editor). It is safe to attach to a bug report, because unshackle redacts it.

### Where it is written

unshackle makes the debug log during a `dl` run, and during [`import`](cli-reference.md#import), which wraps `dl`. The path is:

```
<logs directory>/unshackle_debug_<service>_<timestamp>.jsonl
```

For example, `unshackle_debug_EXAMPLE_20260703-142530.jsonl`. With the default file name, each run gets its own file: when two runs of one service start in the same second, unshackle adds `-2`, `-3`, and so on to the name.

!!! tip "Find your logs directory"
    The logs directory defaults to a `logs` folder inside the package data directory, but you can move it with the `directories.logs` config key. To see the exact resolved path on your machine, use [`unshackle env info`](#env-info) and read the **Directories** table.

### What a log entry looks like

Every line is a self-contained JSON object. The first line of each log file records the environment:

```json
{"timestamp":"2026-07-03T14:25:30.123456+00:00","session_id":"a1b2c3d4","level":"INFO","operation":"session_start","message":"Debug logging session started","context":{"unshackle_version":"5.3.0","unshackle_code_hash":"1d22a1e","python_version":"3.12.4 ...","platform":"Linux-6.18.5-x86_64","platform_system":"Linux","platform_release":"6.18.5"}}
```

Quote `unshackle_code_hash` in a bug report. It fingerprints the framework source you operate, so it tells us the exact code state even when you did not install from git. A hash that matches no release means that someone edited the source locally.

Subsequent lines record the operations: service calls, DRM challenges and licences, vault lookups, downloader progress, and errors. Common fields include:

| Field | Meaning |
|---|---|
| `timestamp` | UTC ISO-8601 time of the entry. |
| `session_id` | Short random ID shared by every entry in one run, handy for correlating lines. |
| `level` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |
| `operation` | The action being logged, e.g. `service_call`, `download_init`, `get_license`, `drm_license_request`, `vault_get_key`, `session_end`. |
| `message` | Human-readable description (redacted). |
| `service` | Service tag the entry belongs to, when applicable. |
| `context` | Arbitrary structured detail for the operation. |
| `request` / `response` | HTTP method/URL and response metadata for network operations. |
| `duration_ms` | How long a timed operation took. |
| `success` | Whether the operation succeeded. |
| `error` | On failures: the exception `type`, `message`, and a full `traceback` array (all redacted). |

### Reading and filtering the log

Because each line is independent JSON, `jq` is the natural tool:

```console
# Show only error-level entries
jq 'select(.level == "ERROR")' unshackle_debug_EXAMPLE_20260703-142530.jsonl

# List every operation and whether it succeeded
jq -c '{operation, success}' unshackle_debug_EXAMPLE_20260703-142530.jsonl

# Pull the traceback out of the first error
jq -r 'select(.error) | .error.traceback[]' unshackle_debug_EXAMPLE_20260703-142530.jsonl

# Show only DRM / licensing operations
jq 'select(.operation | startswith("drm_"))' unshackle_debug_EXAMPLE_20260703-142530.jsonl
```

unshackle logs the binary-tool versions (boltcutter, shaka-packager, mp4decrypt, mkvmerge, FFmpeg, FFprobe) near the start of a `dl` run. Often that is the fastest way to make sure that a muxing or decryption failure is really a wrong-version problem.

---

## Debugging DRM keys with `debug_keys`

By default, unshackle redacts the **content keys** in the JSON debug log. It writes any field that looks like a content key as `[REDACTED]`. This keeps logs shareable. When you specifically debug a key-retrieval or decryption problem and need to see the actual KID/KEY values unshackle fetched, enable `debug_keys`:

```yaml
debug_keys: true
```

```console
unshackle cfg debug_keys true
```

With `debug_keys: true`, the debug log stops masking content key fields. You can then see which content keys came back from a licence server or vault, and compare them against what decryption expected.

!!! warning "Keys are sensitive, turn this back off"
    `debug_keys` writes real content keys into the log file in cleartext. Only enable it while you diagnose a content key problem. Never share a log written with it on, and set it back to `false` when you are done. Note that `debug_keys` only affects the **JSON debug log file**. It does not change what the console prints.

Fields that are *always* redacted regardless of `debug_keys` (anything whose name contains `password`, `token`, `secret`, `auth`, or `cookie`) stay masked, so credentials never leak even in a keys-on log.

---

## Debugging HTTP traffic with `debug_requests` { #debug-requests }

`debug_requests` does two things. It keeps the HTTP library logs in the console, and it writes a record of each HTTP request to the JSON debug log, with the request and response bodies as files in a separate folder.

### HTTP library logs in the console

When you pass `-d`, unshackle raises its own modules to `DEBUG` but deliberately **silences** the noisy low-level HTTP libraries (`urllib3`, `requests`, `wreq`, `httpx`, `httpcore`, `hpack`, `h2`) back down to `WARNING`. Without this, a single download would bury the useful output under thousands of connection-pool and HTTP/2 frame messages.

Sometimes a request fails at the TLS or connection layer, and you need the underlying library's own logs. If you need that low-level traffic, enable `debug_requests`:

```yaml
debug_requests: true
```

```console
unshackle cfg debug_requests true
```

With `debug_requests: true`, unshackle leaves those libraries at `DEBUG` level when you operate it with `-d`, so their request/response chatter appears in the console.

!!! note "The console logs need `-d`"
    Without `-d` (verbose console logging), unshackle shows no HTTP library logs. Combine them: `unshackle -d dl ...` with `debug_requests: true` in config.

### Request records in the JSON debug log

`debug_requests` is the one switch that writes request records. With `debug_requests: true` and the JSON debug log on (`-d` or `debug: true`), unshackle writes one `http_request` entry to the [JSON debug log](#the-structured-json-debug-log) for each HTTP attempt, and the bodies to files in a separate [body folder](#the-body-folder). With `debug_requests: false`, the default, a `-d` run writes no `http_request` entry and no body folder. A request that unshackle retries gives one entry for each attempt. A redirect gives one entry for each hop.

An `http_request` entry has no body, only the name of its body file, and unshackle redacts it like each other entry of the JSON debug log (see [What gets redacted](#what-gets-redacted)). A secret query value such as `access_token=SECRET` becomes `access_token=***`. The host and the path stay readable.

| Field | Content |
|-------|---------|
| `request.method` | The HTTP method. |
| `request.host` | The host name and port, with no scheme and no user name or password. |
| `request.path` | The URL path. |
| `request.query` | The query string, with the secret values masked. |
| `request.attempt` | The attempt number, from 1. |
| `request.body_file` | The name of the file in the body folder that holds the request body. |
| `response.status` | The HTTP status, or `null` when no response came back. |
| `response.size` | The `Content-Length` of the response. When the server sent none, the length of the body that unshackle read, else `null`. |
| `response.body_file` | The name of the file in the body folder that holds the response body. |
| `response.body_error` | The failure, when unshackle could not read the body. `request.body_error` is the same for a request body. |
| `body_size`, `body_cut` | In `request` or `response`: the full size of the body in bytes and `true`, when unshackle cut its file to `debug_requests_body_limit`. |
| `duration_ms` | The time from the start of the attempt to the response headers. |
| `failure` | The failure, without the URL, for an attempt that raised. |

The redaction finds a secret query value by the name of its parameter. An id or a token inside the URL path stays in the entry, and so does the value of a query parameter with a name that the redaction does not know.

Core writes no entry for the media requests that it makes. These are the segment and range-probe requests of a track download, and the init segment, index and probe reads before it. A range read that service code makes still writes an entry. Playlist and manifest fetches write an entry.

```console
jq 'select(.operation == "http_request") | [.request.method, .request.host, .request.path, .response.status]' \
  unshackle_debug_EXAMPLE_20260703-142530.jsonl
```

The record covers the HTTP sessions that unshackle builds: the session from the service's `get_session()`, the import and `--remote` sessions, and the sessions of core helpers. A separate `requests.Session` that service code makes itself writes no entry.

On an HTTP session of the `requests` library, `urllib3` retries inside one send. The attempts before the last then have no `duration_ms` and no `response.size`. A request that fails after all its retries gives one entry for the last failure, with `request.attempt` set to `null`.

### The body folder

unshackle writes each body that it records to its own file, in a folder beside the JSON debug log. The folder has the name of the log without `.jsonl`, for example `unshackle_debug_EXAMPLE_20260703-142530/`. unshackle makes the folder at the first body, so a run that records no body has no folder. A file holds the bytes as sent or as received, with no change.

The name of a file has these parts, in this order:

1. A sequence number of four digits, in the order that unshackle records the requests.
2. The HTTP method.
3. The host, and the last segment of the URL path without its extension.
4. `request` for a request body. The response body of the same request has the same number.
5. An extension from the content type: `.json`, `.xml`, `.js`, `.txt`, `.html`, `.png`. A manifest with an `.mpd` or `.m3u8` path, or a DASH or HLS content type, keeps `.mpd` or `.m3u8`. An unknown type has `.bin`.

For example, `0003_POST_api.example.com_login_request.json` and `0003_POST_api.example.com_login.json`. unshackle keeps only letters, digits, `.`, `_` and `-` from the host and the path, and it limits their length, so each name is valid on Windows and each file stays in the folder.

unshackle writes a file for each recorded response, whatever its type: JSON, JSONP, XML, HTML, a manifest, or binary data such as a licence reply or an image. It writes no file for a response with no body, an event stream, a request sent with `stream=True`, or a server process. A request body gets a file when it is JSON, a form, text or bytes. A multipart, file or iterator body gets no file. Neither the log nor the folder contains headers.

On a `serve` server, the entries for the requests of a service stay on the server, and the server writes no body folder. A download job whose `dl` run has the JSON debug log on writes the entries to that log. A remote session writes none, because `serve` opens no JSON debug log for it. unshackle never sends them to a remote client: not in the remote session log, the remote session channel, an API reply or an error. A remote client with its own `debug_requests: true` records its own requests to the server in its own JSON debug log, and their bodies in its own body folder.

!!! danger "The body folder holds secrets"
    unshackle writes the body files as sent and received, with no redaction. They hold the passwords, tokens, cookies, content keys and account data of each request and reply. `debug_keys` does not apply to them. Keep the body folder on your computer. Never attach it to a report.

---

## What gets redacted

unshackle redacts logged strings so that debug output is safe to share. It applies three passes to every logged message, error, and structured value:

- **Secrets**: unshackle replaces passwords, tokens, API secrets, auth values, and cookies with `[REDACTED]`.
- **URLs**: unshackle collapses every `http(s)` URL to `redacted`. It keeps only the file extension, so a manifest still shows as `redacted.mpd` and a segment as `redacted.m4s`. This hides the CDN, manifest, segment, and licence-server locations, but keeps the *type* of resource.
- **Local paths**: unshackle replaces install-root, virtualenv, and home-directory prefixes with tokens, so your username and machine layout do not appear in logs.

The `redact_paths` config key controls path redaction, and it is **on by default**:

```yaml
redact_paths: true   # default - mask local base directories in logged paths
```

Set `redact_paths: false` if you debug a path problem locally and want to see full, unmasked paths in the console and logs. unshackle always applies secret and URL redaction in the JSON debug log, and this toggle does not change that.

---

## Checking your environment

Many "download failed" problems are really missing external tools or a config file that is not where you think it is. The [`unshackle env`](cli-reference.md#env) command group answers both questions before you dig into logs.

### `env check`

`unshackle env check` verifies every external binary unshackle can use and prints a table of what's installed:

```console
unshackle env check
```

It reports each tool's status (`✓` installed / `✗` missing), whether it is **required** or optional, and what it is for. A summary line tells you the installed-vs-total count and, if anything mandatory is absent, exactly which required tools are missing.

The required tools (unshackle will not get far without them) are:

| Tool | Purpose |
|---|---|
| **FFmpeg** | Media processing |
| **FFprobe** | Media analysis |
| **MKVToolNix** (`mkvmerge`) | MKV muxing |
| **mkvpropedit** | MKV metadata |
| **boltcutter** | Downloads and DRM decryption |
| **shaka-packager** | DRM decryption of the tracks that boltcutter refuses, and of WebM tracks |

Optional tools unlock extra capabilities. For example, `mp4decrypt` (alternative decryptor), `dovi_tool` / `HDR10Plus_tool` (Dolby Vision / HDR10+), `SubtitleEdit` / `CCExtractor` (subtitle conversion and CC extraction), `MPV` / `FFplay` (playback preview), and `git` (service repositories) or `docker` (Gluetun VPN, see [Proxies & VPN](proxies-and-vpn.md)).

When the [plugin folder](drm-and-cdm.md#drm-plugins) holds a plugin, a second table shows each loaded plugin with its version, and the reason of each plugin that did not load. A plugin that did not load does not change the exit code.

!!! tip "First thing to run when something breaks"
    If a decryption step errors, a mux fails, or a Dolby Vision title will not process, use `unshackle env check` first. A red `✗` next to the relevant tool is the answer far more often than a bug in unshackle.

### `env info`

`unshackle env info` shows where unshackle reads configuration from and where every working directory lives:

```console
unshackle env info
```

- If unshackle found a config file, it prints the path it was **loaded from**. If it found none, it shows every location it *would* accept one (see [Config file discovery](#why-is-my-config-not-being-picked-up) below). You can then make the file in the right place.
- It then prints a **Directories** table for every configured path: `downloads`, `temp`, `cache`, `cookies`, `logs`, `exports`, `wvds`, `prds`, the `services` search paths, and more.

This is the authoritative way to answer "where do my logs, downloads and cookies go?" The defaults are relative to the installed package. The table also shows any `directories:` overrides from your config.

### `env clear`

Stale cache or leftover temp files can cause confusing behaviour (an old cached title list, a half-written temp file). `env clear` wipes those directories safely:

```console
unshackle env clear cache            # clear the whole cache directory
unshackle env clear cache EXAMPLE    # clear just one service's cache subdirectory
unshackle env clear temp             # clear the temp working directory
```

Each command reports how many files it removed and how much space it freed, then recreates the empty directory. `env clear cache` keeps the [completion archive](../reference/configuration/download.md#completion-archive) of `dl --skip-existing`.

!!! tip "Cache-related weirdness"
    If a service keeps returning stale titles or metadata even after the source changed, clear that service's cache with `unshackle env clear cache <SERVICE>`. See [Vaults](vaults.md) for the separate, persistent key-vault store, which `env clear` does **not** touch.

---

## Common failure modes and how to inspect them

!!! example "A required tool is missing"
    **Symptom:** decryption, muxing, or analysis fails early, sometimes with a "binary not found" style error.

    **Inspect:** use `unshackle env check` and look for a red `✗` on a **required** row. Run `unshackle setup` to install it, or install it by hand, and re-run.

!!! example "Decryption produces garbage or fails"
    **Symptom:** the download completes but the file will not play, or the decrypt step errors.

    **Inspect:** enable `debug_keys` and operate unshackle with `-d`. Then examine the JSON debug log's `drm_*` and `vault_*` operations to see which content keys unshackle fetched, and from where. Also make sure that boltcutter, shaka-packager (or `mp4decrypt`) show a sane version in the `binary_versions` entry. See [DRM & CDM](drm-and-cdm.md).

!!! example "A vault served a wrong content key"
    **Symptom:** a warning shows a `KID:KEY` pair and the vault it came from, either `was bad, trying other vaults` (the decode check failed) or `is flagged bad, skipping` (an earlier run flagged it). The download stops with `The content key from the vault did not decrypt the track; run again`, `was bad and no other source has the key`, or `No vault or CDM produced a content key that decrypts the track` when no source is left to try. If the licence returns the same content key that the check flagged, unshackle keeps the key and the download continues. The warning `Licence returned the same content key for KID <kid>, keeping it` then shows that the decode check failed for a different cause.

    With per-segment decryption, unshackle tests a content key from a vault on the first segments of the track. A track whose check fails after the download downloads again, so its progress starts from zero.

    **Inspect:** while it decrypts a track whose content key came from a vault, unshackle keeps the ciphertext as a `.enc` sibling of the track file in the temp directory, and removes it afterwards; a leftover one is from a killed run and is safe to delete. Read the `bad_keys` table of your local SQLite vault to see which pairs are flagged and which vault each came from. See [Wrong keys from a poisoned vault](vaults.md#wrong-keys-from-a-poisoned-vault).

!!! example "A FairPlay-only track stops after its licence"
    **Symptom:** the download of a FairPlay-only track stops with `No content key for KID <kid> of track <id>`, `No Content Key for KID <kid> was returned by the server CDM`, or `The licence content key of KID <kid> does not decrypt track <id>`, and unshackle keeps no output file.

    **Inspect:** the licence server gave no content key for a key ID of the init segments, or gave a PlayReady or Widevine content key that is not the FairPlay one. unshackle flags a content key that does not decode. The next licence of that key ID clears the flag, so each run licenses and checks the key again. Operate unshackle with `-d` and read the `Key check on` debug line for the result of each window. See [DRM & CDM](drm-and-cdm.md).

!!! example "A DRM plugin does not load"
    **Symptom:** a track stops with `DRM plugin '<id>' failed to load: <reason>`.

    **Inspect:** the plugin is in the plugin folder, but its import failed or its id is in use. An `ImportError` or a `TypeError` often means that the plugin needs a different version of unshackle: update unshackle and the plugin. Use `unshackle env check` to see each plugin that did not load. The warning `DRM plugin <file> failed to load` in the log of the machine that loads the plugin gives the full error. Over `--remote`, that machine can be the server. See [DRM plugins](drm-and-cdm.md#drm-plugins).

!!! example "A plugin DRM track stops after its decryption"
    **Symptom:** the download of a track of a DRM plugin stops with `The <label> content key of KID <kid> does not decrypt track <id>`, and unshackle keeps no output file.

    **Inspect:** FFmpeg could not decode the decrypted track. The content key is wrong, or the platform changed its format and the plugin decrypter no longer fits it. unshackle flags the pair in the local vaults and does not copy it to another vault. Over `--remote`, a pair from a vault of the server goes back to the server, which flags it and licenses again. The track stops only when the new content key fails too, or when the server cannot license. The server stores the content key of its own licence before this check, so a vault of the server can hold a wrong pair. Read the README of the plugin for its other decrypter. See [DRM plugins](drm-and-cdm.md#drm-plugins).

!!! example "The licence of a track fails"
    **Symptom:** the download stops with a line like `EXAMPLE Widevine license failed: HTTPError: 404 Client Error: Not Found for url: <url>`. The content key tree of the track shows the same line.

    **Inspect:** the licence function of the service raised an error, and no vault or earlier licence has the content key of the track. The line gives the service, the DRM system and the error type. A refusal from the licence server often comes from the account: examine the login, the region and the subscription. Operate unshackle with `-d` to see the full traceback in the console, and in the `get_license` entries of the JSON debug log. Over the REST API the job error carries the same line, with `DRM_ERROR` or the code that the error already has.
!!! example "A network request fails at the connection or TLS layer"
    **Symptom:** timeouts, connection resets, or handshake errors, and unshackle's own logs do not give the full cause.

    **Inspect:** set `debug_requests: true` and operate unshackle with `-d` to show the underlying `urllib3` / `wreq` / `httpx` logs. In the JSON debug log, filter for `http_request` operations to see which request failed, with its status, attempt number and failure. If you use a proxy, also read [Proxies & VPN](proxies-and-vpn.md).

!!! example "A segment download fails after every retry"
    **Symptom:** the download stops with a line like `OSError: connection closed before message completed for url: <url>, gave up after 5 failed attempts over 30s`.

    **Inspect:** the connection to the CDN host dropped on every attempt. This is almost always the network, the VPN, or the proxy, not the service. Run the download again: unshackle keeps the segments it already has. Over HTTP/2, all segments share one connection, so one drop fails every segment in flight. Set `network.http1_only: true` (see [Network & proxy](../reference/configuration/network.md)) to spread them over separate connections. Operate unshackle with `-d` to see each retry as a `segment_retry` entry in the JSON debug log.

!!! example "The temp directory is nearly full"
    **Symptom:** the failure line ends with the free space of the temp volume, for example `ToolFailed: shaka-packager failed (exit 2): <reason>; command: ..., 38.0 MB free on C:\unshackle\temp`. A tool such as shaka-packager often reports a full disk only as a write failure. A full disk during the mux gives a line like `mkvmerge failed (exit 2): An exception occurred when writing the destination file. The drive may be full. ..., 38.0 MB free on C:\unshackle\temp`. A hybrid step that fails on a full disk gives a line like `Hybrid 2160p failed, skipping it: [Errno 28] No space left on device, 38.0 MB free on C:\unshackle\temp`.

    Before or during the track downloads, a warning can also show the problem, for example `Temp volume C:\unshackle\temp has 3.1 GB free, the selected tracks need about 9.4 GB`. unshackle gives this warning when the free space is less than two times the estimated size of the video and audio tracks of the title. The factor is two because each encrypted track and its decrypted copy are on the temp volume together.

    For a DASH or ISM track, the estimate is the manifest bitrate multiplied by the playing time, and unshackle checks before the downloads start. An HLS track has no playing time until unshackle reads its media playlist, so unshackle adds its estimate when the playlist is read, before the segments of that track download. The HLS estimate is the sum of the byte ranges when each segment has one, else the bitrate multiplied by the segment durations. An HLS video bitrate includes the audio, so the warning can come early when the free space is near the estimate. A URL track gives no estimate. You get one warning for each title at most. The warning does not stop the download, and `--skip-dl` and `--sample` runs do not check.

    **Inspect:** unshackle adds this part when the volume of `directories.temp` has less than 1 GiB free. Make space on that volume, or set `directories.temp` to a larger volume (see [Directories](../reference/configuration/directories.md)), and run the download again. Over the REST API the job error carries the same line, and a full disk in the downloader gives `DOWNLOAD_ERROR`.

!!! example "A track holds data that is not MP4"
    **Symptom:** a DASH, HLS or ISM track stops with a line like `Video_1a2b3c4d.mp4 holds data that is not MP4 at byte 525648: b'<!DOCTYPE html>\n'`.

    **Inspect:** the server sent something other than a media segment with a success status, for example an HTML error page. The line shows where the data starts in the merged file and its first bytes. With `decrypt_segments` and mp4decrypt, the line can name a segment file instead. A segment that the server cut short can give the same line. When the first bytes are zero bytes, the server adds padding after each segment, and each run gives the same error. Else, run the download again: unshackle downloads every segment of the track again. If the error comes back, open the segment URL with the same proxy to see the answer of the server.

!!! example "FFmpeg could not join the merge blocks of a track"
    **Symptom:** an HLS track stops with a line like `FFmpeg could not join the 3 merge blocks of Video_1a2b3c4d.mp4`, or a download that passes logs `FFmpeg stopped at a damaged merge block of Video_1a2b3c4d.mp4` or `FFmpeg dropped a damaged frame of Video_1a2b3c4d.mp4`.

    **Inspect:** the playlist has discontinuities or more than one init segment, and the server sent damaged data for one of those parts. After the error, run the download again: unshackle downloads every segment of the track again. After a warning, the file can have missing or broken frames at the damaged part. Operate unshackle with `-d` to see what FFmpeg printed. See [Service architecture](../dev/service-architecture.md).

!!! example "The wrong titles/metadata keep coming back"
    **Symptom:** a service returns outdated titles even after the source changed.

    **Inspect:** the title cache is likely serving stale data. Clear it with `unshackle env clear cache <SERVICE>`, or bypass it for one run using the `dl` no-cache / reset-cache options (see the [CLI Reference](cli-reference.md#concurrency-caching-listing)).

!!! example "A config value doesn't seem to apply"
    **Symptom:** a setting you edited has no effect.

    **Inspect:** use `unshackle env info` to see **which** config file unshackle loaded, and `unshackle cfg --list` to dump the effective values. It is common to edit a config file in a location unshackle does not read from. See below.

---

## Why is my config not being picked up?

unshackle loads the **first** `unshackle.yaml` it finds, in the order that [Where the config file lives](../getting-started/configuration-file.md#where-the-config-file-lives) gives.

If you have config in more than one of those locations, an earlier one wins and unshackle silently ignores your edits to a later file. `unshackle env info` prints the path it loaded (or, if none exists, shows every candidate location so you can make the file correctly). See [Configuration](cli-reference.md#cfg) for editing values with the `cfg` command.
