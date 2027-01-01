# Download & Processing { #download-processing }

## `dl`

- **Type:** `dict` &nbsp;·&nbsp; **Default:** `{}`

Persistent defaults for the `dl` command. unshackle uses the block as Click's `default_map`,
so you can give any `dl` flag a default here, except the `--<word>` flag of a
[DRM plugin](../../guide/drm-and-cdm.md#drm-plugins). See the
[CLI Reference](../../guide/cli-reference.md#dl) for what each flag does.

**Config key naming.** A config key is the flag's long name with dashes replaced by
underscores (`--best-available` → `best_available`, `--sub-format` → `sub_format`). A few
config keys use the flag's internal destination and not its visible name. Set these exact
config keys:

| Flag | Config key |
|------|-----------|
| `-r` / `--range` | `range` |
| `--list` | `list` |
| `--tmdb` | `tmdb_id` |
| `--tvdb` | `tvdb_id` |
| `--imdb` | `imdb_id` |
| `--anilist` | `anilist_id` |
| `-naa` / `--noatmos` | `no_atmos` |
| `-o` / `--output` | `output_dir` |
| `--cdm-only` / `--vaults-only` | `cdm_only` (`true` for `--cdm-only`, `false` for `--vaults-only`) |
| `--cdm` | `cdm_name` |

**Precedence** (highest first): an explicit CLI flag → a per-service
[`services.<TAG>.dl`](services.md) override → this global `dl:` block → the built-in
default. In other words, config only fills in options you did not set on the command line.

Common config keys. This is a useful subset, and every `dl` flag works:

| Key | Type | Default | Sets |
|-----|------|---------|------|
| `lang` | list | `["orig"]` | Video/audio language(s); `orig` = original language. A `-` prefix excludes, e.g. `[all, -es]`. |
| `a_lang` / `v_lang` | list | `[]` | Audio- / video-only language override. A `-` prefix excludes. |
| `s_lang` | list | `["all"]` | Subtitle language(s). A `-` prefix excludes, e.g. `[all, -es]`. |
| `quality` | list | `[]` (best) | Resolution(s), e.g. `[1080]`. |
| `vcodec` | list | `[]` (any) | Video codec(s), e.g. `[H265]`. |
| `acodec` | list | `[]` (any) | Audio codec(s), e.g. `[EC3]`. |
| `range` | list | `["SDR"]` | Colour range(s): `SDR`, `HLG`, `HDR10`, `HDR10P`, `VIVID`, `DV`, `HYBRID`. |
| `channels` | float | *(unset)* | Audio channels, e.g. `6` for 5.1. |
| `sub_format` | str | *(unset)* | Convert subtitles to this format (`srt`, `vtt`, `original`, ...). |
| `sub_font` | str | *(unset)* | Font for subtitles converted to ASS; implies `sub_format: ass`. Ignored when `sub_format` is another format. |
| `forced_subs` | bool | `false` | Include forced subtitle tracks. |
| `forced_s_lang` | list | `[]` | Forced subtitle language(s); implies `forced_subs`. A `-` prefix excludes. |
| `forced_subs_only` | bool | `false` | Keep only forced subtitle tracks; implies `forced_subs`. |
| `audio_description` | bool | `false` | Include descriptive (audio-description) tracks. |
| `audio_description_only` | bool | `false` | Keep only descriptive (audio-description) tracks. |
| `no_subs` / `no_audio` / `no_chapters` / `no_attachments` | bool | `false` | Skip that track type. `no_attachments` also skips attaching subtitle fonts. |
| `downloads` | int | `1` | Video and audio tracks downloaded concurrently. Up to four subtitles download beside them; with `--skip-subtitle-errors`, the subtitles download one at a time after them. |
| `workers` | int | CPU threads + 4, at most `16` | Threads per track, and the limit on the requests at a time of a track, unless `max_adaptive_workers` is higher. Without it, a track can open more connections, up to `max_adaptive_workers`, and a track of small segments can run up to 16 requests on each HTTP/2 connection. |
| `adaptive_workers` | bool | `true` | Change the connections of a track while it downloads, in segments or as one file in ranged parts: more while more are faster, fewer when fewer are as fast or the server answers 429, a 5xx or a reset, but never fewer than `workers` except on a 429. A single file never gets fewer than `workers`. It starts at `workers` and goes no higher than `max_adaptive_workers`. A segment that waits 1 second for the response hooks takes its track back to `workers`. It does nothing under a `speed_limit`. The CLI flags are `--adaptive-workers` and `--no-adaptive-workers`. |
| `max_adaptive_workers` | int | `workers`, else `64` | The most connections of a track. The connections above the workers of each track come from one budget of the run (this value minus the workers), which the tracks that download at the same time share equally. unshackle refuses a value below `workers` (or the default worker count). The CLI flag is `--max-adaptive-workers`. |
| `speed_limit` | str | *(unlimited)* | Total download speed cap across all downloads combined, e.g. `500k`, `5M`, `1.5G` or plain bytes/sec. Values are bytes, not bits (`5M` = 5.0 MB/s). |
| `slow` | str | *(unset)* | Inter-title delay in seconds, e.g. `"20-40"`. At most `3600`. |
| `best_available` | bool | `false` | Warn instead of failing when a requested resolution, range, video language, or audio language is missing, or when one DRM system does not license under `--all-drm`. The CLI flag is `--best-available`, also spelled `--warn-only`. |
| `skip_missing` | bool | `false` | Skip a title that misses a required language (`require_audio`, `require_video`, `require_subs`) or a track that a filter asks for, and continue with the next title. A run with one title, or a run that skips every title, still fails. The CLI flag is `--skip-missing`. For REST API jobs, set it in the [`serve`](services.md#serve) block. |
| `license_first` | bool | `false` | Get the content keys of every track of a title before any track of that title downloads. A failed licence stops the run before that title downloads data. The CLI flag is `--license-first`. A `false` value does not turn off the [`LICENSE_FIRST`](../api/service.md) of a service. For REST API jobs, set it in the [`serve`](services.md#serve) block or send `license_first` in the request. |
| `generate_dv` | bool | `false` | With `-r HYBRID`, make Dolby Vision from the HDR10+ metadata or the decoded video when a title has no DV track. With `-r HDR10` or `-r HDR10P`, make it for that base and ignore a DV track. See [Dolby Vision without a DV track](../../guide/downloading.md#dolby-vision-without-a-dv-track). |
| `proxy` | str | *(unset)* | Default proxy URI or 2-letter country. |
| `no_folder` | bool | `false` | Do not create a per-title folder. |

!!! note "How unshackle runs boltcutter"
    unshackle downloads every batch with the `boltcutter` binary ([boltcutter](../../getting-started/installation.md#boltcutter)). It looks for the binary in the scripts folder of its Python environment, then in the binaries folders, then on PATH, and takes a binary of its job protocol first. Without the binary, or with only a binary of another job protocol, the run stops with one line before the first download. A REST API job stops in the same way.

    - The binary sends each request as the HTTP session would. From a requests session it takes each request as requests prepares it, with query params, auth, cookies, the proxy from the environment, the CA bundle or a folder of CA certificates with OpenSSL hash names, and the client certificate of the session, over HTTP/1.1. For the first request and for each redirect hop it takes the adapter that requests mounts for that URL. From an `SSLCiphers` adapter it takes the cipher list, the security level and the client certificate, and from another adapter the default TLS settings. From a `WreqSession` it takes the browser preset and the fields of a `wreq.Emulation`, the headers, cookies, proxy, CA bundle, timeouts and HTTP version.
    - The cookies that a server sets go back into the HTTP session.
    - It follows redirects as the HTTP session does: `max_redirects` of a requests session with the cookies and the netrc login of each new host, and nine for a `WreqSession`.
    - It refuses a certificate below the OpenSSL security level of the HTTP session.
    - It runs the response hooks of a requests session on each response, each redirect hop included, before it reads the body. A hook gets the status, the headers, the request that `boltcutter` sent, and the body of an error response (status 400 or higher) up to 1 MiB. A hook that raises fails the request, and `boltcutter` tries the request again. When the tries run out, the batch fails with the exception of the hook.
    - It runs the response hooks of a `WreqSession` on the final response of each request, as that HTTP session runs them. The wreq client follows the redirects, so a hook sees no redirect hop. A status that the HTTP session retries reaches no hook. A hook gets the response cookies before it runs, as `WreqSession` stores them before its hooks.
    - It runs a segment batch with hedged tail segments, debug-log records and the adaptive worker count of `adaptive_workers`. It races a slow segment with a second request. A segment that stops sending bytes is raced sooner, after 1 second or 3 times the median segment time, whichever is longer. When idle workers outnumber the segments that did not start, it splits each big segment that is still running into ranged parts on the idle workers (tail boost). With the default worker count, a track of small segments runs more requests per worker: up to 16 on one HTTP/2 connection, or over HTTP/1.1 up to 4 connections per worker. A low `speed_limit` allows fewer, and a response that waits 1 second for the response hooks ends the extra requests for the track. A track with response hooks gets none when its `WreqSession` has a `timeout`, because a wait for the hooks counts into it. The connections above the workers come from the run budget of `max_adaptive_workers`, which all tracks that download at the same time share. A `workers` value is a hard limit on the requests at a time, unless `adaptive_workers` is on and `max_adaptive_workers` is higher. It splits a single file of 16 MiB or more into ranged parallel parts, whose connections follow `adaptive_workers` too, and keeps to `speed_limit`. URL attachments download in the same way as tracks.
    - Each batch that runs at the same time has its own `boltcutter` process. The next batch of an HTTP session runs on the process that ended its batch last, so it reuses the connections that the process left open. A failed or cancelled batch ends its process, and the processes of an HTTP session end with it or when unshackle exits.

!!! note "Where boltcutter differs from the HTTP session"
    - The order of the cookies in a Cookie header can differ from the order that requests uses.
    - A requests session reads the proxy again for each redirect hop. `boltcutter` keeps the proxy of the first request.
    - A netrc login with a character outside Latin-1 stops a requests session on the redirect hop to its host. `boltcutter` sends that hop with no netrc login.
    - A requests session picks the adapter of a redirect hop by the URL with the default port when the `Location` header gives one, such as `:443`. `boltcutter` removes a default port before it picks the adapter.
    - `boltcutter` has its own copy of the browser presets. The TLS profile is equal, but the values and the order of some default headers differ, and `boltcutter` sends no `Upgrade-Insecure-Requests` or `Sec-Fetch-User` header of a preset. A preset that it does not know (`Chrome150` to `Chrome154`, `Firefox152`) fails the batch with one line that names it.
    - The Python cookie jar sends a cookie of the domain `localhost` only to the subdomains of `localhost`. `boltcutter` sends it only to `localhost`.
    - The security-level check of a certificate runs after the response arrives, so the request has already gone out. A weak root that only the local CA bundle holds is not checked.
    - The ClientHello of an `SSLCiphers` adapter has no `DHE-RSA-CHACHA20-POLY1305` suite, because BoringSSL does not have it.
    - `boltcutter` does not check that the file name of a certificate in a CA folder matches the hash of the certificate. A CA folder with no hashed certificate file fails the batch at once with an `OSError`.
    - A response hook that returns a new response fails the batch with one line that names the hook.
    - A response hook that reads the body of a response below status 400, or an error body over 1 MiB, fails the batch with one line that names the hook.
    - The response hooks run one at a time in the unshackle process, and each response waits for them.
    - The `reason` that a response hook reads is the standard phrase of the status, not the phrase that the server sent.
    - A response hook of a `WreqSession` reads the HTTP version as `HTTP/1.1`. The cookies of its response keep only the name, the value, the domain, the path and the Secure flag.
    - On Windows, `boltcutter` tries a refused rename again for about 0.6 seconds when another program holds the file open.

!!! note "When a batch fails before it starts"
    A batch fails before its first request when `boltcutter` cannot send its requests as the HTTP session would:

    - An auth that changes the request for a URL of the batch, with the headers of the batch item and the cookies of the HTTP session, such as an auth that signs each request or digest auth, which adds a response hook. An auth that gives back each request as it got it works with the binary.
    - A session, or a session class, that replaces a method on the way a request is sent: `send`, `request`, `get` or `get_adapter`, `send_attempt` of a `WreqSession`, or a redirect method of a requests session such as `rebuild_auth` or `should_strip_auth`. To check or refuse a response, add a response hook to `session.hooks["response"]` instead.
    - An adapter of another type on any prefix of the HTTP session.
    - An `SSLCiphers` adapter with a client certificate that unshackle cannot read again, that `boltcutter` cannot use, or that differs from the client certificate of the session. `boltcutter` uses RSA keys, ECDSA keys on P-256, P-384 and P-521, and Ed25519 keys.
    - A client certificate file of the HTTP session that unshackle cannot read or that `boltcutter` cannot use.
    - A batch item that gives a request argument other than its headers and proxies.
    - An HTTP session that is not a requests session or a `WreqSession`, a `wreq.Emulation` with no readable preset, or a `verify` value of a `WreqSession` that is not a boolean or a path.

    The download fails with one line that gives the reason: `boltcutter cannot run the batch: <reason>`. A REST API job reports it as `DOWNLOAD_ERROR`.

!!! note "`no` and `yes` are language tags"
    YAML reads a bare `no` as `false` and a bare `yes` as `true`. unshackle puts both back to
    the tags `no` (Norwegian) and `yes` (Nyankpa) in every config key that takes a language: `lang`,
    `v_lang`, `a_lang`, `s_lang`, `forced_s_lang`, `require_audio`, `require_video`,
    `require_subs`, [`language_priority`](#subtitle), [`muxing.default_language`](#muxing) and
    the [`language_tags`](#language_tags) rules. Quotes (`lang: "no"`) work as well.

```yaml title="Global download defaults"
dl:
  lang: [en]
  quality: [1080]
  range: [HDR10]
  vcodec: [H265]
  sub_format: srt
  downloads: 2
```

!!! note "Language exclusions in YAML"
    The language keys accept the same `-` exclusion tokens as the command line. Give them
    as a list or as one comma-separated string.

    ```yaml
    dl:
      s_lang: [all, -es]
      a_lang: "orig,-es"
    ```

    See [Excluding languages](../../guide/downloading.md#excluding-languages) for the rules.

!!! note "Per-service overrides"
    A `dl` block nested under a service in [`services`](services.md) takes the same keys and
    applies to that service only.

    ```yaml
    dl:
      lang: [en]
    services:
      EXAMPLE1:
        dl:
          lang: [en, ja]
          range: [DV]
    ```

!!! note "`serve` uses these same keys"
    The [`serve`](services.md#serve) block accepts most of the same `dl` option keys at its top level
    to set server-wide download defaults for every request it handles. The API ignores the
    config keys it does not know there, `speed_limit` for example. `serve` has its own
    `global_speed_limit`. Only a request body sets `plugin_drm`: the API ignores it and the plugin
    flag words in `serve` and in `services.<TAG>.dl`. A `serve` or `services.<TAG>.dl` value that the API refuses in a
    request body, `workers: 0` for example, makes each job that uses it fail at submit with
    `400 INVALID_PARAMETERS`. The API maximum of `workers`, `max_adaptive_workers` and `downloads`
    does not apply to these values.

### Service option defaults

A service can have its own options, which `unshackle dl <TAG> --help` lists. To give one a
default, add a block under `dl:` and name it with the service tag.

- **Block name:** the tag exactly as you type it on the command line. A `dl:` block named
  `EXAMPLE1` applies to `dl EXAMPLE1` and not to `dl example1`.
- **Config key:** the option's long name with dashes replaced by underscores (`--<word>-<word>` →
  `<word>_<word>`). Do not use the short flag, and do not keep the dashes: the run ignores an
  unknown config key without a warning.
  A service option can store its value under another name, as some `dl` options do.
  When a config key has no effect, look for that name in the option's definition in the service code.
- **Value:** `true` for a flag, or the value that you would type after the option.

`unshackle dl <TAG> --help` ends with an `unshackle.yaml` block that lists the config key of each
option of that service and the values that it takes.

```yaml
dl:
  EXAMPLE1:
    extra_mode: true
    video_profile: ALL
```

The defaults also apply when the service runs on a [remote server](services.md#remote_services),
with `--remote` or with `services.<TAG>.dl.remote`. An option that you type on the command line
replaces the default. A flag that the config sets to `true` stays on unless the service gives the
flag an off form. To turn it off for one run, remove it from the config.

Do not put service options in [`services.<TAG>.dl`](services.md). That block takes only `dl`
options, and it ignores a service option with an `Ignoring unknown dl option` warning.
A setting from the service's own `config.yaml` is not an option: it goes in the service's block
in [`services`](services.md#services).

### Completion archive

`dl.skip_existing: true` opts CLI downloads into a completion archive under
`directories.cache/download-archive/cli.jsonl`. `--skip-existing` enables it for one run;
`--force` bypasses its check and still records successful full outputs when the archive is enabled.

A receipt holds the canonical service tag, title ID (string or integer), and the resolved video
quality, range and codec. It also holds the title name for
[`unshackle archive list`](../../guide/cli-reference.md#archive); the name takes no part in a match.
Selection runs normally before checking the archive: a best-available
720p result can match 720p again, but a later 1080p selection downloads. A different quality,
range or codec does not match. All selected variants must have receipts to skip the title.
A higher resolution does not satisfy an explicitly lower request.

Receipts are written only after a full movie/episode has been muxed and its output files have
been published. Samples, `--skip-dl`, `--no-mux`, track-only and omitted-track modes do not check
or update the archive. Unknown video metadata, non-string/non-integer IDs, music, stereoscopic
and generated/hybrid video outputs also fall back to normal downloading. So does
`--skip-subtitle-errors`, which can publish incomplete output. `--include-sample` still records
the complete output, not the sample.

With `--max-downloads N`, a run downloads the next N titles that have no receipt. A title
that the archive skips does not count. A mode above that does not update the archive writes no
receipt, so each run downloads the same first N titles again.

This is a completion log, not a media inventory: deleting or moving an output does not remove
its receipt. It does not compare audio or subtitle choices or inspect existing files. Use
`--force` to download an archived variant again in one run, or
[`unshackle archive remove`](../../guide/cli-reference.md#archive) to delete the receipts of a title.
It does not import job history, and history trimming or deletion does not affect it. A clear of the
cache directory keeps these receipts. To start again with an empty archive, delete its file.
Concurrent writers lock only local archive I/O; simultaneous downloads may both proceed.

API jobs use separate files named `api-<SHA-256 of caller key>.jsonl` in the same directory.
They never consult the CLI archive or another caller's archive. Enable this with the request's
`skip_existing: true`, a `serve.skip_existing` default, or a `services.<TAG>.dl.skip_existing`
default. API callers cannot choose a scope or archive path. An ownerless internal job does not
use the archive. Remote service selection uses the local job's completion archive, not a remote
server's library. Skipped receipts are reported as `already_present` and complete successfully;
this does not change the separate missing-track `skipped_titles` behaviour.

## `continue_downloads`

- **Type:** `bool` &nbsp;·&nbsp; **Default:** `false`

Keep a failed download's completed segment files so the next download resumes from where it
stopped instead of restarting from byte zero.

unshackle keeps the segments of a failed track in a `resume` directory inside the temp
directory, and the next download of the same track takes them back from there. It removes a
kept entry after 7 days, and `unshackle env clear temp` removes them all. A process that is
killed, and a job that the REST API cancels, keep their completed segments too. The next run
moves them into the `resume` directory, and the next download of the track takes them from
there. A merge during the download records its progress only when the download fails, so after
a kill the next download keeps only the segments that the merge had not appended yet.

unshackle reuses only whole, fully downloaded segments. It always discards partially written
segments, and no partial-byte (`Range`) resume across runs takes place. Reuse is possible only
with proof that the segmentation did not change. The manifest URL, segment count, and byte
ranges must all match the previous download, or the download silently restarts clean.

!!! note "What can and cannot resume"
    - Segmented DASH, ISM, and HLS tracks resume.
    - Single-file (non-segmented) downloads and DASH tracks collapsed to a single ranged
      download never make segment files, so this option does not apply to them (the
      downloader has its own in-flight partial-file handling for those). A one-file DASH track
      that [`decrypt_segments`](drm.md#decrypt_segments) decrypts during the download has
      ranges in place of segments, and resumes after a cancel, a full disk or an HTTP error such as 403. A
      network failure restarts it in one pass.
    - HLS resumes Widevine/PlayReady titles, unencrypted titles, titles of a DRM plugin
      that decrypts each segment, and SAMPLE-AES titles that
      [`decrypt_segments`](drm.md#decrypt_segments) decrypts. An AES-128 title always restarts. An HLS failure after the post-download merge step starts to join or decrypt
      segments also restarts, and so does a failure of a multi-period DASH WebVTT subtitle
      during its merge step. A failure before that point, such as a failed init segment
      fetch, keeps the downloaded segments.
    - A track of any protocol restarts when a decryption of the whole output file, or a check
      after it, fails: the output file then no longer holds the downloaded bytes.
    - A track downloaded with [`merge_segments`](#merge_segments) or
      [`decrypt_segments`](drm.md#decrypt_segments) resumes too. A merge during the download
      keeps its output file up to the last segment it appended, and the next download cuts the
      file back to that point and appends from there. A segment that
      [`decrypt_segments`](drm.md#decrypt_segments) or a DRM plugin decrypted stays decrypted. The next
      download reuses it only with the same content key, and downloads it again when the
      content key changed. For CENC, unshackle also records the KIDs of each decrypted segment beside
      the segments, because the check for a wrong content key needs them. It downloads a decrypted segment
      again when it has no such record, as after a run of an older version, or when the record names a
      KID that only the segment names.
    - A multi-period DASH track whose periods restart their timeline does not resume with
      `merge_segments`: the merge moves the decode times of each period, and the next
      download cannot continue that from the middle.
    - A multi-period DASH track whose content key changes at a period keeps its segments
      encrypted until the merge. The next download reuses them only when the periods of each
      content key are the same, and else starts again.
    - A service that puts a session token in the path of its segment URLs, or in the URL
      of an HLS variant playlist, gives the track new URLs on each run. Its downloads always
      restart.

For a one-off resume without changing config, pass `dl --continue-downloads` on the
command line (the flag can only enable resume, never disable it).

```yaml title="Resume failed downloads"
continue_downloads: true
```

## `merge_segments`

- **Type:** `bool` &nbsp;·&nbsp; **Default:** `true`

Appends each segment to the output file as soon as it and every segment before it have
arrived, instead of joining all the segment files after the last one lands. The join runs
during the download, so the "Merging" step after the last segment goes away. The video and audio
data is the same either way.

Segments arrive out of order because the workers run in parallel. On a track that the
downloader of unshackle downloads, boltcutter writes the output itself: one writer appends the
segments in order. A finished segment waits in memory until the writer reaches it, up to 64 MiB of
segments in each boltcutter process. A segment that does not fit waits in its segment file, and
the writer reads that file back. With [`decrypt_segments`](drm.md#decrypt_segments) also on and
[`decryption`](drm.md#decryption) set to `boltcutter`, boltcutter decrypts each segment before
the writer appends it, and the "Decrypting" step goes away too. When a segment holds up the
writer while later segments wait, boltcutter also requests it on a second connection. On Linux,
with the output on ext4 or XFS, up to 8 threads copy the segments into the output when the writer
cannot keep up with the download.

unshackle merges the track itself, with a cursor on the next segment it needs, when a plugin or
service reads each segment file as it arrives, when the downloader is not the one of unshackle,
when boltcutter does not decrypt an encrypted ISM track, or when boltcutter refuses to decrypt a
segment in the middle of the track. That last track downloads again. boltcutter also merges a DASH
track with more than one period when its content key does not change at a period, and unshackle then
moves the decode times of its periods in the finished file. Such a track keeps the merge of
unshackle when it is encrypted and a period has segments longer than 30 seconds on average. An HLS
video with `EXT-X-DISCONTINUITY` gets the same treatment, as the next paragraphs say. With
[`decrypt_segments`](drm.md#decrypt_segments) also on, each segment is
appended after its decryption completes, never before.

This option is on by default. On an SSD and a local server, a clear DASH track of 934 MB took 0.48 s
in place of 0.65 s on Linux, and 0.68 s in place of 0.98 s on Windows. There is no measurement on a
hard disk. If a download gets slower with the option on, set it to `false`.

This applies to video and audio tracks from DASH, ISM, and HLS. An HLS track qualifies
only when every segment shares one init segment and one `EXT-X-KEY`, with no
`EXT-X-DISCONTINUITY`, and the DRM is Widevine, PlayReady, or none. A track of a DRM plugin that
decrypts each segment needs no init segment and no `EXT-X-KEY`, only no `EXT-X-DISCONTINUITY`.
An HLS AES-128 track qualifies when [`decrypt_segments`](drm.md#decrypt_segments) is on,
[`decryption`](drm.md#decryption) is `boltcutter`, and every segment uses AES-128 with one init
segment or none. boltcutter then decrypts it during the download. A track with more than one
content key qualifies only with no init segment. Other AES-128 tracks, other tracks with
discontinuities, and subtitle tracks keep the merge after the download. The segments of such an AES-128 track can still
[decrypt during the download](drm.md#decrypt_segments).

A fragmented MP4 video with `EXT-X-DISCONTINUITY` qualifies when all of these are true:

- Every segment shares one init segment, which holds one track, and one `EXT-X-KEY` or none.
- The track is clear, or it has Widevine or PlayReady, [`decryption`](drm.md#decryption) is
  `boltcutter`, and no segment is longer than 30 seconds.
- [`continue_downloads`](#continue_downloads) is off.

unshackle then moves the decode times in the finished file, so that each part starts where the part
before it ends. When it cannot do that, for example because media is missing inside a part or a part
has H.264 parameter sets of its own, it cuts the file back into its segments and joins the parts with
FFmpeg, with no second download. A track downloads again when boltcutter refuses a segment, or when
the server sends gzip segments with no `Content-Encoding` header.

An ISM track merges during the download. With [`decrypt_segments`](drm.md#decrypt_segments)
on and [`decryption`](drm.md#decryption) set to `boltcutter`, boltcutter also decrypts it
there. A resumed ISM track downloads its first segment again, because the init segment that
decrypts the other segments comes from it.

With [`continue_downloads`](#continue_downloads) on, a failed track keeps its output file and
the number of segments in it, and the next download continues from there. boltcutter records that
point about every 5 seconds, after the bytes are on the disk, so a killed process loses at most a
few seconds of merged data. Each finished segment that the output does not hold yet stays in its
segment file. An AES-128 track does not resume.

```yaml title="Merge after the download"
merge_segments: false
```

## `subtitle`

- **Type:** `dict` &nbsp;·&nbsp; **Default:** `{}`

Subtitle handling: SDH stripping, format conversion, and whether unshackle muxes the subtitles
in or writes them as sidecar files. See [Subtitles](../../guide/subtitles.md) for the full guide.

| Sub-key | Type | Default | Description |
|---------|------|---------|-------------|
| `strip_sdh` | bool or str | `true` | `true` adds a stripped copy of an SDH or CC track when its language has no plain track, and keeps the SDH or CC track too. `replace` removes the SDH and CC tracks of a language that has a plain track, and turns one SDH or CC track into a stripped plain track for a language that has none. Forced tracks stay. `false` makes no stripped copy. A different value, `null` included, gives a warning and acts as `true`. Read [Automatic SDH stripping](../../guide/subtitles.md#automatic-sdh-stripping). |
| `sdh_method` | str | `"auto"` | The engine that strips SDH cues: `auto`, `subby`, `subtitleedit` or `filter-subs`. See [SDH engines](#sdh-engines). |
| `preserve_formatting` | bool | `true` | Pass WebVTT cue text through as written. `false` re-encodes it through pycaption, which merges identical cues but flattens styling. unshackle removes WebVTT-only cue markup either way. |
| `convert_before_strip` | bool | `true` | Convert a subtitle that is not SRT to SRT before `subby` (under `sdh_method: auto` or `subby`) or `filter-subs` strips SDH cues, also when `filter-subs` runs as the fallback of another engine. With `false`, a subtitle that is not SRT stays as it is, unless it has [full-width brackets](#full-width-brackets). |
| `conversion_method` | str | `"auto"` | The first conversion backend to try: `auto`, `subtitleedit`, `subby`, `pysubs2` or `pycaption`. `auto` ranks the backends for each conversion. A named backend goes first, and unshackle uses the others only when it cannot convert the pair. See [Conversion backends](#conversion-backends). |
| `output_mode` | str | `"mux"` | `mux` embeds subtitles in the MKV; `sidecar` writes separate files; `both` writes sidecars and still muxes. |
| `sidecar_format` | str | `"srt"` | Format for sidecar files when `output_mode` is `sidecar` or `both`. |
| `type_priority` | list | *(unset)* | Ordered ranking of subtitle types (`forced`, `normal`, `sdh`; CC counts as SDH). Types you leave out fall to the end. Unset keeps the order forced, normal, SDH. |
| `group_by` | str | `"type"` | Which key groups the subtitle tracks. `type` puts all forced tracks together, then all normal, then all SDH. `language` keeps each language next to its own variants. |
| `language_priority` | list | *(unset)* | Languages to sort to the top, in the order you give. The rest keep the default order: original language first, then alphabetical. Nothing is removed. |
| `ass_style` | dict | *(unset)* | Style for subtitles converted to ASS, as pysubs2 or ASS style fields (`fontname`, `fontsize`, `primarycolor` or `PrimaryColour`, ...) for a 1080-line picture. Makes ASS the output format when `sub_format` is unset. See [Custom font and style](../../guide/subtitles.md#custom-font-and-style). |
| `dedupe_codecs` | list | *(unset)* | Subtitle codecs in order of preference, by value or name, for example `[VTT, STPP, WVTT]`. When tracks of the same language, forced/SDH/CC type and name come in several listed codecs, unshackle drops the ones in a later codec. It always keeps codecs you leave out. Unset keeps every track. |

```yaml
subtitle:
  strip_sdh: true
  output_mode: sidecar
  sidecar_format: srt
```

### SDH engines { #sdh-engines }

Every engine removes bracketed sound effects (`[MUSIC PLAYING]`, `(door creaks)`), speaker
labels (`MAN:`) and font tags, and keeps plain dialogue and inline `<i>` styling. They differ
on music and lyric lines. unshackle compares the value case-sensitively, and an unknown value
gives `filter-subs`.

| `sdh_method` | Engine that runs | Lyric lines (`♪ ... ♪`) |
| --- | --- | --- |
| `auto` | `subby` for an SRT track. For any other format, SubtitleEdit when you install it and `conversion_method` is `auto` or `subtitleedit`. Otherwise unshackle converts the track to SRT and strips it with `subby`. `filter-subs` runs only when `subby` fails. | Kept, unless the fallback reaches `filter-subs`. |
| `subby` | `subby`. unshackle converts a track that is not SRT to SRT first. `filter-subs` runs only when `subby` fails on such a track. | Kept, unless the fallback reaches `filter-subs`. |
| `subtitleedit` | SubtitleEdit when you install it, otherwise `filter-subs`. | Kept with SubtitleEdit, removed without it. |
| `filter-subs` | `filter-subs` always. | Removed. |

#### Full-width brackets { #full-width-brackets }

Japanese and Chinese SDH tracks put sound effects and speaker labels in full-width brackets:
`（雷鳴）`, `（美咲）はい`, `［音乐］`, `【笑声】`, `〔旁白〕`. No engine reads these brackets, so
unshackle removes them before the engine runs, for each `sdh_method`:

- unshackle converts a track that has full-width brackets to SRT, also with
  `convert_before_strip: false`. The track stays SRT, unless `ass_style` converts it back to SSA/ASS.
- unshackle removes each full-width bracket group. Then it removes each line that has no text
  left (music notes and `～` are not text), and each cue that has no line left.
- ASCII brackets stay, because a Japanese track writes its ruby readings in them: `寒(さみ)い`.
- A Japanese track then skips the engine, because each engine also removes ruby readings. A
  Chinese track goes to the engine, which removes ASCII brackets such as `(敲门声)`.

Dialogue in full-width brackets, such as whispered speech, goes with the sound effects. A Japanese
track with no full-width brackets goes to the engine, which can remove its ruby readings.

### Conversion backends { #conversion-backends }

| `conversion_method` | Best at | Requires |
| --- | --- | --- |
| `subtitleedit` | Highest fidelity; keeps positioning and italics | SubtitleEdit installed |
| `subby` | SRT output with clean-up | - |
| `pysubs2` | Best fidelity for styled SSA/ASS | - (pure Python, always available) |
| `pycaption` | TTML input; elsewhere a last-resort fallback that flattens styling | - |

What each backend keeps of the styling is in
[What each backend preserves](../../guide/subtitles.md#what-each-backend-preserves).

!!! note "`group_by` track order"
    | `group_by` | Result |
    |---|---|
    | `type` | Danish, Finnish, French, … Danish SDH, Finnish SDH, French SDH |
    | `language` | Danish, Danish SDH, Finnish, Finnish SDH, French, French SDH |

    `type_priority` still sets the order of the variants, so with `group_by: language` it
    controls the order inside each language.

!!! note "`language_priority` sorts languages, it does not select them"
    ```yaml
    subtitle:
      group_by: language
      language_priority: [en, es, fr]
    ```

    | | Result for an English title |
    |---|---|
    | Default | English, Arabic, Bulgarian, Spanish, French, Japanese |
    | With the list above | English, Spanish, French, Arabic, Bulgarian, Japanese |

    unshackle removes nothing, unlike `-sl`, which drops every subtitle language it does not name.

    Use `orig` in the list for the title's original language. A base tag puts the variant it
    means first and its other regional forms after it, so `en` sorts `en-US` and then
    `en-GB`, but `zh` does **not** cover `zh-Hant`, which you must name. A tag with a region sorts only that variant, so
    `[en-US]` puts `en-US` before `en-GB`. The sort ignores entries that match no track, and
    it ignores entries that are not valid language tags.

    `--exact-lang` applies here too: with it, `en` sorts only the variant it means, and
    `en-GB` falls to the alphabetical tail with the rest. Name each tag you want when you use
    that flag.

!!! note "`type_priority` alone does not pick the default subtitle"
    At mux time the `default` flag goes to every forced subtitle whose language matches the
    default audio track, so a full dialogue track never becomes default on its own.
    `type_priority` changes the order of the tracks in the file. It decides the flag only
    between the tracks of one language, when you set `muxing.default_language.subtitle`. Set
    [`muxing.default_subtitle_type`](#muxing) to name the type that gets the flag:

    ```yaml
    muxing:
      default_subtitle_type: [normal, sdh, forced]
      default_language:
        subtitle: en
    ```

    Here the flag goes to the full English track, then to the English SDH track when the
    title has no full one, then to the forced one. Without `default_language.subtitle`, the
    first track of the type in file order gets the flag, in any language. A forced track is
    the exception: it gets the flag only in the language of the default audio track.

## `audio`

- **Type:** `dict` &nbsp;·&nbsp; **Default:** `{}`

Audio handling options. The most notable sub-key is **`codec_priority`**, an ordered list of
audio codecs used to break ties in track selection. **`language_priority`** is an ordered list
of languages that sort to the top of the audio tracks.

```yaml
audio:
  codec_priority:
    - EAC3
    - AC3
  language_priority:
    - orig
    - en
```

!!! note "`codec_priority` is a soft priority: nothing is dropped"
    `codec_priority` outranks bitrate: any listed codec sorts above every unlisted one, and among
    listed codecs the list order decides. Bitrate order survives only within a single codec rank.
    Nothing is ever removed. Two higher-level rules still override it: **Atmos
    tracks always take precedence over `codec_priority`**, and **audio-description tracks are
    always forced to the end** regardless of it. When `codec_priority` is unset, tracks sort by
    bitrate alone, with those same Atmos/descriptive rules still applied.

## `muxing`

- **Type:** `dict` &nbsp;·&nbsp; **Default:** `{}`

Matroska (MKV) muxing options.

| Sub-key | Type | Default | Description |
|---------|------|---------|-------------|
| `set_title` | bool | `true` | Write a human-readable title into the MKV container. |
| `default_language` | dict | `{}` | Force which language is flagged *default* per track type (`video`, `audio`, `subtitle`), e.g. `{audio: en, subtitle: en}`. A tag with a region, such as `en-US`, matches only that variant. |
| `default_subtitle_type` | str or list | unset | The subtitle types that can take the *default* flag, in order: `forced`, `normal`, `sdh` (CC counts as SDH, and `cc` is the same as `sdh`). The first subtitle track of the first type that the title has gets the flag. With `default_language.subtitle`, only the tracks in that language count. unshackle ignores a different word with a warning. `normal` is the value for players that read the forced flag. Read [Muxing](../../guide/output-and-naming.md#muxing-options). |
| `merge_audio` | bool | `true` | Merge all audio into one file. `--split-audio` on the CLI flips this off. |
| `merge_video` | bool | `false` | Merge video tracks that share height, range, and codec into one file, so only language varies inside a file. `--merge-video` on the CLI flips this on. |
| `track_names` | str | `english` | The language of the name unshackle gives a track that the service left unnamed: `english` (`Chinese (Traditional)`), `native`, the name in the language itself (`中文（繁體）`), or `none`, which leaves the track unnamed. Read [Track names and language tags](../../guide/output-and-naming.md#track-names-and-language-tags). |
| `original_label` | str | unset | Text that unshackle adds after the name of an audio or subtitle track in the title's original language, such as `[Original]`. Read [Track names and language tags](../../guide/output-and-naming.md#track-names-and-language-tags). |
| `concurrency` | int | `4` | How many mkvmerge processes run at the same time when a title muxes more than one output file (one per video variant or audio codec). Each process uses one CPU core, so this shortens the mux step on an SSD. Set it to `1` on a hard disk, where parallel writes are slower. |
| `during_download` | bool | `false` | Mux the title while its video and audio tracks download. Read [Mux during the download](#mux-during-the-download). |

```yaml
muxing:
  set_title: true
  concurrency: 4
  default_language:
    audio: en
    subtitle: en
  default_subtitle_type: normal
```

### Mux during the download { #mux-during-the-download }

With `during_download: true`, FFmpeg reads each video and audio file while boltcutter writes it,
and writes the MKV file at the same time. After the download, mkvpropedit sets the title, the track
names, languages and flags, the chapters, the attachments and the track statistics. These come from
the same data as the mkvmerge mux.

A title uses it only when all of these are true:

- [`merge_segments`](#merge_segments) is on, as it is by default. An encrypted track also needs
  [`decrypt_segments`](drm.md#decrypt_segments) on and [`decryption`](drm.md#decryption) to give
  `boltcutter` for its service. With `mp4decrypt` or `shaka`, the mux of an encrypted title uses
  mkvmerge.
- [`downloads`](#dl) is at least the number of video and audio tracks of the title, so that they
  download at the same time. `--skip-subtitle-errors` downloads the subtitles last, so a title with
  subtitles then uses mkvmerge.
- Each video and audio track comes from DASH or HLS and is H.264, H.265, AAC, AC-3 or E-AC-3.
- The title makes one output file, and its subtitles are SRT or ASS (`sub_format: srt` or `ass`).

A `--sample` run, `-r HYBRID`, a track with Dolby Vision only in its supplemental codecs, 3D video,
closed captions in the video, a DASH track with more than one period, an HLS track with
`EXT-X-DISCONTINUITY` and a missing FFmpeg, FFprobe or mkvpropedit use mkvmerge. Also, the mux uses mkvmerge
after the download when a track or subtitle file changed after FFmpeg read it, a track file holds a
second track (for example closed captions), a track failed its checks, FFmpeg or mkvpropedit failed,
FFmpeg left out the Dolby Vision configuration, the title or the track list did not fit at the start
of the file, or FFmpeg had read less than three quarters of the tracks when the download ended. The
debug log gives the reason.

The MKV file has the same packets, tracks and track properties as the mkvmerge file, with these
differences:

- The writing application is `Lavf`, and the statistics tags name `no_variable_data` as their
  writing application, with an empty date.
- The file has no `ENCODER` tag.
- H.265 keyframes do not repeat the parameter sets that mkvmerge adds, and the H.265 codec data is
  the one of the source, where mkvmerge makes it again from the parameter sets.
- The default duration of a video track can be some microseconds different.
- An ASS track keeps the line ends of its file, where mkvmerge writes CRLF in its header. An SRT
  cue with more than one line has LF between its lines, where mkvmerge writes CRLF.
- An audio track has no default duration, where mkvmerge sets one for some codecs.
- Some timestamps and the duration can be 1 ms different.
- The start of the file has some kB of empty space, which lets mkvpropedit write the track list
  there.

The option uses more CPU time: about 2.3 s more for each GB of tracks. In a measurement of a 944 MB
title on an SSD at about 270 MB/s, the title was ready 0.31 s sooner (3.91 s against 4.22 s). At
1.1 GB/s, FFmpeg could not keep up and the mux used mkvmerge: the title was ready at the same time,
and FFmpeg wrote about 220 MB that unshackle then deleted.

## `language_tags`

- **Type:** `dict` &nbsp;·&nbsp; **Default:** `{}`

Language-tag remapping and the rule engine behind the `{lang_tag}` filename variable. When a
`rules` list is present, unshackle evaluates each rule in order and uses the first match's
`tag`. Every condition of a rule must match. When no rule matches, `{lang_tag}` is empty. A
rule can examine:

| Condition | Meaning |
|-----------|---------|
| `audio` | At least one audio language matches. |
| `audio_contain_all` | Every listed language must be present in the audio. |
| `subs_contain` | At least one subtitle language matches. |
| `subs_contain_all` | Every listed language must be present in the subtitles. |
| `dual` / `multi` / `dubbed` | `true` matches when that filename variable is set, `false` when it is not. |

Each language condition takes one language tag or a list of them. A list matches when **any**
entry matches, except `audio_contain_all` and `subs_contain_all`, which need them all. An empty
list never matches. An entry that is not a valid language tag (for example `japanese`) never
matches. A tag with a region matches only that variant, so `audio: es-419` does not match
`es-ES` audio. `dual`, `multi` and `dubbed` take a bare `true` or `false`, not a quoted string.
unshackle skips a rule with a condition name it does not know, or with any other value in a
boolean condition. It logs a warning in each of these cases and tries the next rule.

`orig` is the title's original language, as in `-al orig`. It also matches another regional form of
that language in the same script, and it matches nothing when the title has no language. On a German
title, one German track satisfies both entries of `[orig, de]`. The rules do not support `all` and
`best`.

`dual`, `multi` and `dubbed` carry the same meaning as the
[filename variables of those names](#dual_multi_mode). Pair one with a language to name a
release yourself, in place of the fixed `DUAL`, `MULTi` and `DUBBED` text. A rule that names
`dubbed: true` and a language tags a localised dub without tagging a native release the same way.

```yaml
language_tags:
  rules:
    - audio: [ja]
      subs_contain: [en]
      tag: "SUBBED"
    - audio: th
      dubbed: true
      tag: "THAIDUB"
    - audio: th
      dual: true
      tag: "THAIDUAL"
```

unshackle examines the rules in order, so put a rule that needs more languages before a rule that
needs fewer. Here, a release with both French dubs gets `VF2`, not `VFQ`:

```yaml
language_tags:
  rules:
    - audio_contain_all: [fr-FR, fr-CA]
      tag: "VF2"
    - audio: fr-CA
      tag: "VFQ"
    - audio: fr-FR
      tag: "VFF"
```

!!! tip "Give regional tags in an `_all` list"
    A tag without a region also matches a regional track, so one `fr-CA` track satisfies both
    entries of `[fr, fr-CA]`. Use `[fr-FR, fr-CA]` to require two different tracks.

!!! note "Put `{lang_tag}` where you want the name"
    These rules fill `{lang_tag}`. To use your own name in place of the fixed text, keep
    `{lang_tag?}` in the template and leave out `{dual?}`, `{multi?}` and `{dubbed?}`.

## `dual_multi_mode`

- **Type:** `str` &nbsp;·&nbsp; **Default:** `strict`

Rule set for the `{dual}`, `{multi}`, and `{dubbed}` filename variables.

=== "`strict` (default)"

    | Variable | Set when |
    |----------|----------|
    | `{dual}` | Exactly two audio languages **and one is the title's original language**. |
    | `{multi}` | Three or more audio languages, even without the original. |
    | `{dubbed}` | A single audio language that is not the title's original language (requires a known original). |

=== "`count` (legacy)"

    | Variable | Set when |
    |----------|----------|
    | `{dual}` | Exactly two audio languages (original language ignored). |
    | `{multi}` | Three or more audio languages. |
    | `{dubbed}` | Never set. |

```yaml
dual_multi_mode: strict
```

!!! note "Dialects count as one language"
    Regional variants of the same base language (e.g. `en-US` and `en-GB`) collapse to a single
    language in both modes, so they never trigger `{dual}` on their own. An individual language
    counts as its macrolanguage: `cmn` and `zh` are one language, and so are `arb` and `ar`.
    Norwegian `nb` (Bokmål) and `nn` (Nynorsk) count as `no`.
    Cantonese (`yue`) stays separate, so `cmn` and `yue` audio give `{dual}`.

## `filename_audio`

- **Type:** `str` &nbsp;·&nbsp; **Default:** `original`

The audio track that gives the `{audio}`, `{audio_channels}`, `{audio_full}` and `{atmos}`
filename variables.

| Value | Track |
|-------|-------|
| `original` (default) | The track in the original language of the title. When no track has that language, the first audio track of the file. `{atmos}` is set when any audio track of the file has Atmos. |
| `first` | The first audio track of the file. `{atmos}` is set only when that track has Atmos. |

```yaml
filename_audio: first
```

The language order of the audio tracks in the file comes from `audio.language_priority`, then from `-al`.
For example, `-al pl,en` on an English title puts a Polish DDP 2.0 dub first and the English
DDP 5.1 Atmos track second. With `original`, the file name has `DDP5.1.Atmos`. With `first`, it
has `DDP2.0`.

The setting does not change `{dual}`, `{multi}`, `{dubbed}` or `{lang_tag}`, the track order, or
the default flag. unshackle reads any other value as `original`.

## `hdr10plus_probe`

- **Type:** `bool` &nbsp;·&nbsp; **Default:** `true`

Find the HDR10+ tracks that a service labels as HDR10. Before unshackle lists or selects tracks, it
reads the first fragment of HEVC and VVC (H.266) HDR10 tracks from DASH, HLS (fMP4 and MPEG-TS) and one-file
sources. A track
whose first frame carries HDR10+ (SMPTE ST 2094-40) metadata becomes `HDR10P`. Then `-r HDR10P`,
`--list` and [`--generate-dv`](../../guide/downloading.md#dolby-vision-without-a-dv-track) use it.

unshackle also probes HEVC Dolby Vision tracks. A DV track that carries HDR10+ keeps its `DV`
range, so `-r DV` selects it, and `--list` shows it as `DV+HDR10P`. `-r HYBRID` uses it as the
[hybrid](../../guide/downloading.md#colour-range) of its resolution, with no base track, unless `-r DV`
also delivers it. The
HDR10 tracks and the DV tracks of a title are sampled as two separate sets.

When two HDR10 tracks have the same resolution, they can be an HDR10 encode and an HDR10+ encode
side by side, so unshackle probes every track. When each track has its own resolution, unshackle
probes the two highest and the two lowest bitrates first:

| Result | Action |
|--------|--------|
| All four carry HDR10+ | Every HDR10 track of the title becomes `HDR10P`. |
| Some carry HDR10+ | The title has HDR10 and HDR10+ encodes side by side, so unshackle probes every track. |
| None carry HDR10+ | Every track stays `HDR10`. |

The probe also finds HDR Vivid in HEVC and VVC HDR10 and HLG tracks. A track becomes `VIVID`, so
`-r VIVID` selects it, when its first frame carries CUVA HDR Vivid metadata, or when its MPEG-TS
program map table (PMT) has the `cuvv` registration. An HLG track never becomes `HDR10P`,
and an HDR Vivid track with an HLG base never makes a hybrid. An audio
track with no codec gets its codec from the PMT of an MPEG-TS first segment: the `AVSA`
registration or `stream_type` `0xD5` gives `Audio Vivid`. In an MPEG-TS segment, the probe reads the SEI of the
first video frame, so it also finds HDR10+ and HDR Vivid metadata in a track with no `cuvv` registration.

A probe that fails, or a fragment whose metadata is encrypted, keeps the label from the service.
unshackle does not probe ISM tracks. Each probe makes one to three small requests: the 64 KiB
fragment, plus the playlist of an HLS track or the header of a one-file track. An HLS playlist that the service
saved as a local file needs no request. When a server sends the whole file for a request from byte 0, unshackle
reads only the first 64 KiB and closes the connection. The probes run in
parallel, with no more at a time than `--workers` (or `dl.workers`) sets for a track download.

```yaml
hdr10plus_probe: true
```

A remote server probes its tracks before it sends them, so the setting on the server applies to
remote sessions and to the REST API.

## `generate_dv_mode`

- **Type:** `str` &nbsp;·&nbsp; **Default:** `v29`

How [`--generate-dv`](../../guide/downloading.md#dolby-vision-without-a-dv-track) sets the Level 1 brightness
values of the Dolby Vision it makes from HDR10+. All modes make one shot per HDR10+ scene and keep the
same peak and letterbox area. They differ in the scene average, which the TV uses to tone-map.

| Mode | Scene average |
|------|---------------|
| `v29` (default) | unshackle's average from the HDR10+ brightness distribution, at least about 2.4 nits. Closest to the pixels. |
| `v40` | The same average, at least about 10 nits, as in studio Dolby Vision (CM v4.0). Dark scenes read brighter than `v29`. |
| `legacy` | The `dovi_tool generate --hdr10plus-json` average. Most scenes read brighter than the pixels. |

```yaml
generate_dv_mode: v29
```

Dolby Vision that unshackle measures from the decoded video uses its measured average in all modes.
`v40` raises the lowest average to about 10 nits, and `legacy` is the same as `v29`.

The setting applies on the machine that runs the hybrid step: the client for a remote session, the
server for a REST API job.
