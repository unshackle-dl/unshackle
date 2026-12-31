# CLI Reference

A complete reference for every `unshackle` command, subcommand, and flag. This page groups the commands by purpose:

- **[`dl`](#dl)**: the download pipeline (the command you use most).
- **[`search`](#search)**: find titles on a service.
- **[`import`](#import)**: rebuild a download from an export file.
- **[`archive`](#archive)**: list and remove the receipts that `dl --skip-existing` reads.
- **[`setup`](#setup)**: install the external tools and make a first config.
- **[`cfg`](#cfg)**, **[`env`](#env)**: manage configuration and the environment.
- **[`kv`](#kv)**: Key Vault operations.
- **[`wvd`](#wvd)**, **[`prd`](#prd)**: Widevine / PlayReady device management.
- **[`serve`](#serve)**: operate the local CDM and REST API server.
- **[`util`](#util)**: helper media utilities.

!!! note "Running commands from a clone"
    This page uses the bare `unshackle` command. From a git clone, the recommended install, run each command as `uv run unshackle ...`.

!!! tip "Getting help on any command"
    Every command accepts `-h`, `--help`, or `-?`. For example `unshackle dl --help` or `unshackle wvd new --help`. Each service defines its own arguments for `dl` and `search` (such as a title ID or a query), so examine `unshackle dl SERVICE --help` for those.

---

## Root command

```
unshackle [OPTIONS] COMMAND [ARGS]...
```

> unshackle: Modular Movie, TV, and Music Archival Software.

Every invocation prints a banner and, when you enable `update_checks` in your config, checks for a newer release.

| Option | Description |
|---|---|
| `-v`, `--version` | Print version information and exit. |
| `-d`, `--debug` | Enable `DEBUG`-level logs and JSON debug logging. Silences noisy HTTP libraries unless `debug_requests` is set in config. |
| `-h`, `--help`, `-?` | Show help and exit. |

Commands are auto-discovered, so third-party command modules dropped into the commands directory appear automatically. A command file that fails to load does not stop the other commands. Its error shows in the command list of `unshackle --help` and when you call that command.

---

## `dl`

The download command. It is itself a group whose **subcommands are the installed streaming services**, so an invocation always has three layers:

```
unshackle dl [OPTIONS] SERVICE [SERVICE ARGS...]
```

- `OPTIONS`: every flag below, parsed at the `dl` level.
- `SERVICE`: a service tag (for example `EXAMPLE1` or `EXAMPLE2`). Tags are case-insensitive and honour each service's aliases (`example+`, `EXAMPLE2`, and the other alias forms all give the same tag).
- `SERVICE ARGS`: the title, URL, or ID, plus any service-specific options. These belong to the service, not to `dl`.

```shell title="Typical downloads"
# Best available 1080p SDR of a title
unshackle dl -q 1080 EXAMPLE 81234567

# 4K HDR10, English audio + subs, from a URL
unshackle dl -q 2160 -r HDR10 -l en EXAMPLE "https://www.example.com/..."

# A season range, HEVC video, EC3 audio
unshackle dl -w S01-S03 -v H.265 -a EC3 SERVICE TITLE-ID
```

[Downloading](downloading.md) shows how these flags work together for common tasks.

!!! note "Defaults from the configuration file"
    You can give any `dl` flag a default in the [`dl`](../reference/configuration/download.md#dl) block of `unshackle.yaml`, and for one service under `services.<TAG>.dl`. A REST API download job takes most of these options: [`POST /api/download`](../dev/rest-api/endpoints.md#post-apidownload) lists them.

### Quality, codec, bitrate & range

| Flag | Default | Description |
|---|---|---|
| `-p`, `--profile` | - | Profile for credentials and cookies. |
| `-q`, `--quality` | best | Resolution(s), comma-separated, e.g. `1080,720`. `-q 1080` also matches anamorphic tracks by 16:9 canvas, and padded encodes by standard resolution. |
| `-v`, `--vcodec` | any | Video codec(s). Accepts names or values: `AVC`/`H.264`/`H264`, `HEVC`/`H.265`/`H265`, `VVC`/`H.266`/`H266`, `VC1`/`VC-1`, `VP8`, `VP9`, `AV1`, `LCEVC`. unshackle selects an LCEVC track only when you name it, because it cannot play without its base video track. |
| `-a`, `--acodec` | any | Audio codec(s), comma-separated. Accepts a name or a value from [Audio codec values](#audio-codec-values), and the aliases `eac3` and `ddp` (`EC3`) and `vorbis` (`OGG`). |
| `-vb`, `--vbitrate` | highest | Exact video bitrate in kbps. |
| `-ab`, `--abitrate` | highest | Exact audio bitrate in kbps. |
| `-vb-range`, `--vbitrate-range` | - | Video bitrate range in kbps, e.g. `6000-7000`; picks highest within. Mutually exclusive with `--vbitrate`. |
| `-ab-range`, `--abitrate-range` | - | Audio bitrate range in kbps, e.g. `128-256`. Mutually exclusive with `--abitrate`. |
| `-r`, `--range` | `SDR` | Colour range(s): `SDR`, `HLG`, `HDR10`, `HDR10P` (HDR10+), `VIVID` (HDR Vivid), `DV`, `HYBRID`. `HDR10+` and `"HDR Vivid"` also work. |
| `--generate-dv` | off | With `-r HYBRID`, make Dolby Vision from the HDR10+ metadata or the decoded video when a title has no Dolby Vision track. With `-r HDR10` or `-r HDR10P`, make it for that base and ignore a Dolby Vision track. See [Dolby Vision without a DV track](downloading.md#dolby-vision-without-a-dv-track). |
| `-c`, `--channels` | - | Audio channels, e.g. `5.1` or `2.0`; matches sub-layouts (5.1 ≈ 6.0). An immersive layout such as `5.1.4` matches its total number of channels (`-c 10`). |
| `-naa`, `--noatmos` | off | Exclude Dolby Atmos audio tracks. |
| `--worst` | off | Pick the lowest-bitrate video at each requested resolution, or at the lowest resolution if none is set. |
| `--best-available`, `--warn-only` | off | Warn and continue when a requested resolution, range, video language, or audio language is absent, instead of failing. With `--all-drm`, also when one DRM system does not license. |
| `-rvb`, `--real-video-bitrate` | off | Probe real media size for true video bitrates, overriding the manifest. |
| `-rab`, `--real-audio-bitrate` | off | Same for audio (slower). |

#### Audio codec values

| Name | Value | Codec |
| --- | --- | --- |
| `AAC` | `AAC` | Advanced Audio Coding |
| `AC3` | `DD` | Dolby Digital |
| `EC3` | `DD+` | Dolby Digital Plus |
| `AC4` | `AC-4` | Dolby AC-4 |
| `OPUS` | `OPUS` | Opus |
| `OGG` | `VORB` | Vorbis |
| `DTS` | `DTS` | DTS |
| `DTSX` | `DTS-X` | DTS:X Profile 2 (DTS-UHD) |
| `DTSHD` | `DTS-HD` | DTS-HD High Resolution, Master Audio and Express |
| `MPEGH` | `MPEG-H` | MPEG-H 3D Audio |
| `AV3A` | `Audio Vivid` | Audio Vivid (AVS3-P3) |
| `ALAC` | `ALAC` | Apple Lossless |
| `FLAC` | `FLAC` | FLAC |
| `MP3` | `MP3` | MPEG-1 Audio Layer III |
| `PCM` | `PCM` | Pulse-code modulation |

!!! note "`HYBRID` range"
    `-r HYBRID` fetches both an HDR10/HDR10+/HDR Vivid base and Dolby Vision and merges them with `dovi_tool`. See [Colour range](downloading.md#colour-range) for what it needs.

### Language & subtitles

| Flag | Default | Description |
|---|---|---|
| `-l`, `--lang` | `orig` | Language(s) for **both** video and audio. `orig` = the title's original language; e.g. `orig,en`. A `-` prefix excludes, e.g. `all,-es`. |
| `-vl`, `--v-lang` | - | Video-only language (overrides `-l` for video). A `-` prefix excludes. |
| `-al`, `--a-lang` | - | Audio-only language (overrides `-l` for audio). A `-` prefix excludes. |
| `-sl`, `--s-lang` | `all` | Subtitle language(s). A `-` prefix excludes, e.g. `all,-es`. |
| `--require-audio` | - | Audio langs that must exist. The title fails even with `--best-available`. Does not select tracks. |
| `--require-video` | - | Video langs that must exist. The title fails even with `--best-available`. Does not select tracks. |
| `--require-subs` | - | Subtitle langs that must exist. Fails the title if one is missing. `--s-lang` still decides what to keep. |
| `--skip-missing` | off | Skip a title that misses a required language or track, and continue with the next title. A run with one title, or a run that skips every title, still fails. |
| `--skip-existing` | off | Skip a resolved video variant recorded in the completion archive. Does not verify that files still exist: to download one title again, use [`archive remove`](#archive). |
| `--force` | off | Bypass the completion archive check for this run; does not change overwrite behaviour. |
| `-fs`, `--forced-subs` | off | Include forced subtitle tracks. Without it, unshackle drops them. |
| `-fso`, `--forced-subs-only` | off | Keep only forced subtitle tracks; drop the other subtitles. Implies `-fs`. A title with no forced track downloads without subtitles; `--require-subs` fails a title with no forced track in its languages. |
| `-fsl`, `--forced-s-lang` | none | Language(s) wanted for forced subtitles; implies `-fs`. A `-` prefix excludes. Independent of `--s-lang`: `-sl all -fsl en` keeps every full subtitle and only the English forced track. |
| `--exact-lang` | off | A tag without a region selects only the variant it means and never falls back to another: `-l es` does not select `es-419`. A tag with a region, such as `es-419`, is always exact. Applies to selection and to sort order. |
| `--sub-format` | - | Output subtitle format, converted only when necessary: a subtitle codec name or value, case-insensitive (`SRT`, `VTT`/`webvtt`, `ASS`, `SSA`, `TTML`, `SMI`, ...), or `original` to keep the source format. |
| `--sub-font` | - | Font for subtitles converted to ASS, with the rest of the look from `subtitle.ass_style`. Implies `--sub-format ASS` and overrides a `sub_format` from the configuration file; a typed `--sub-format` of another format is an error. |

!!! tip "These flags select languages, they do not order them"
    Naming languages with `-l` or `-sl` removes the others. To keep every language but put
    your preferred ones first, use `audio.language_priority` and
    [`subtitle.language_priority`](../reference/configuration/download.md#subtitle) in your
    configuration file.

The language flags and `language_priority` accept the special language tokens `orig`, `all`, and `best`.

### Title & episode selection

| Flag | Description |
|---|---|
| `-w`, `--wanted` | Wanted episodes, e.g. `S01-S05,S07`, `S01E01-S02E03`. Supports exclusions with a leading `-` (e.g. `-S03`). For a [split episode](downloading.md#split-episodes), `.N` picks one part (`S01E01.2`), a range must stay inside the episode (`S01E01.1-S01E01.3`), and `S01E01` on its own takes every part. For a [dated episode](downloading.md#daily-and-date-based-content), a token can also be an ISO air date (`2026-08-11`) or a date range with a colon (`2026-08-01:2026-08-31`). For a [music release](downloading.md#songs), a token is a number of the track list (`1-5`, `1,3,7`), or `{disc}x{track}` (`2x3`) when the release has more than one disc. |
| `--select-titles` | Interactively select what to download: episodes of a series, or films when a title has more than one. **Cannot combine with `-w`.** |
| `--latest-episode` | Download only the single most recent episode. `-w` has no effect with it. |
| `--latest-episodes N` | Download only the N most recent episodes, which can come from more than one season. A split episode counts as one episode, and all its parts download. `-w` has no effect with it. |
| `--max-downloads N` | Stop after N titles have downloaded. A skipped title, or a title already in the completion archive, does not count. With `--skip-dl` or `--no-mux`, a title counts when its run completes. Each part of a split episode counts as one title. unshackle does not open the titles after the limit. |
| `--list-titles` | List every title the service returned, then stop. `-w`, `--latest-episode` and `--latest-episodes` do not apply to this list. |

### Track-type inclusion / exclusion

Keep only certain track types, or skip certain track types.

| Flag | Description |
|---|---|
| `-V`, `--video-only` | Keep only the video tracks. |
| `-A`, `--audio-only` | Keep only the audio tracks. |
| `-S`, `--subs-only` | Keep only the subtitle tracks. |
| `-C`, `--chapters-only` | Keep only the chapters. |
| `-nv`, `--no-video` | Skip the video tracks. |
| `-na`, `--no-audio` | Skip the audio tracks. |
| `-ns`, `--no-subs` | Skip the subtitle tracks. |
| `-nc`, `--no-chapters` | Skip the chapters. |
| `-nt`, `--no-attachments` | Skip the attachments: cover art, subtitle fonts, and files the service attaches. |
| `-ad`, `--audio-description` | Include descriptive (audio-description) tracks. Without it, unshackle drops them. |
| `-ado`, `--audio-description-only` | Keep only descriptive (audio-description) tracks; drop the standard audio. Does not need `-ad`. |
| `--skip-subtitle-errors` | Skip a failed subtitle instead of aborting the title. Video/audio failures remain fatal. |

### Output, muxing & files

| Flag | Description |
|---|---|
| `--split-audio` | Write a separate output file per audio codec instead of merging. Defaults to config `muxing.merge_audio`. |
| `--merge-video` | Mux video tracks that share a height, range, and codec into one file, so only language varies inside a file. Defaults to config `muxing.merge_video`. |
| `-o`, `--output` | Override the output directory for this run. |
| `--no-folder` | Write the files directly in the output directory, with no folder for the title. Applies to every kind of title. |
| `--no-source` | Remove the source tag from the filename/path. |
| `--no-mux` | Do not mux; keep individual track files. |
| `--sample` | Download a short sample and write it with a `SAMPLE` tag on the filename in a `Sample` folder inside the output folder. Bare `--sample` = 60 seconds from 2 minutes in; `--sample 0-60` = a custom window in seconds. |
| `--include-sample` | Download the full title, then also cut a 60 second sample from each muxed file into a `Sample` folder next to it. |
| `--tag` | Group tag override. |
| `--repack` | Add a `REPACK` tag to the filename. |
| `--postscript` | Run a command after each output file, with `{variable}` placeholders substituted. Repeatable. Replaces the `post_scripts` config for this run. See [Post-scripts](../reference/configuration/post-scripts.md). |
| `--no-postscript` | Run no post-script for this run, neither the configured ones nor `--postscript`. |

### Metadata & tagging

| Flag | Description |
|---|---|
| `--tmdb` | TMDB ID (integer). Used for the tags. Skips the title search. `--enrich` reads it too. Needs `tmdb_api_key`. |
| `--imdb` | IMDb ID, e.g. `tt1375666`. Used for the tags. Skips the title search. `--enrich` reads it too. Needs no API key. |
| `--tvdb` | TVDB ID (integer). Used for the tags. Skips the series lookup that `--tvdb-order` would otherwise do. `--enrich` reads it too. Needs `tvdb_api_key`. |
| `--anilist` | AniList ID (integer), e.g. `--anilist 21`. A MyAnimeList ID is accepted as `mal:12345` and resolved to the AniList entry. Used for the tags. Skips the title search. `--enrich` reads it too. Needs no API key. |
| `--enrich` | Overwrite show title, year and original language with the external source's. **Requires** one of `--tmdb`, `--imdb`, `--tvdb`, or `--anilist`. |
| `--daily` | Treat the title as daily/date-based content and fill missing episode air dates from TVDB. The fill needs `--enrich` and a TVDB ID. See [Daily and date-based content](downloading.md#daily-and-date-based-content). |
| `--tvdb-order` | Renumber episodes to a TVDB season order: `official` (aired), `dvd`, `absolute`, `alternate`, or `regional`. Needs `tvdb_api_key`. See [Episode ordering](downloading.md#episode-ordering). |
| `-ce` / `--continuous-episodes` | Number each season on from the season before it. After a season one of four episodes, season two starts at `S02E05`. Season 0 and episode 0 keep their numbers. |

!!! note "One ID at a time"
    You cannot combine `--tmdb`, `--imdb` and `--tvdb`. Give one and unshackle finds the
    others from it, and writes all three to the tags. `--anilist` is outside that rule and pairs
    with one of them, which is how you set the western ID of an anime title yourself.
    An ID with no metadata provider that can find it, such as `--tmdb` with no `tmdb_api_key`
    or an ID whose providers `metadata_providers` leaves out, fails before the download starts. `--anilist` needs no API key, so it never fails this check.

### DRM, keys & decryption

| Flag | Description |
|---|---|
| `--cdm-only` | Read no key vault, and get each content key that the run does not already hold from a licence. Over `--remote`, your own CDM licenses each track, and the run uses neither the server CDM nor the server vault. A run with no local CDM fails, and so does a remote session on the server's device. The exception is a [DRM plugin](drm-and-cdm.md#drm-plugins) run whose plugin licenses through the service: the server vault or the server CDM gives its content keys. |
| `--vaults-only` | Get no licence. A content key that no key vault, export or earlier track gives fails the title. With both flags, the last one wins. |
| `--cdm <name>` | Use the named CDM device for this run, and ignore the `cdm` config mapping, its quality and Widevine/PlayReady entries included. Over `--remote`, that device licenses the remote session, not the server CDM. |
| `--skip-dl` | Skip the download but still retrieve keys. |
| `--license-first` | Get the content keys of every track of a title before any track of that title downloads. A failed licence then stops the run before that title downloads data. Over `--remote` it applies on the client. No effect with `--skip-dl`. A service can turn it on for every run with [`LICENSE_FIRST`](../reference/api/service.md). |
| `--<word>` | The flag of a loaded [DRM plugin](drm-and-cdm.md#drm-plugins) that declares one: get the licences from that plugin, and load no Widevine or PlayReady device at the start. `dl --help` lists the flags of the loaded plugins. Over `--remote` the run also takes the flag of a plugin that only the server loads; `dl --help` does not list it. The service must have a licence path for the plugin. |
| `--no-<word>` | Ignore the plugin flag word that [`services.<TAG>.dl`](../reference/configuration/services.md) sets to `true` for the service, for this run. Each `--<word>` flag has one. |
| `--all-drm` | License each track with both Widevine and PlayReady. Needs a CDM for each DRM system. Key Vaults are read first; `--cdm-only` sends a challenge for each system. Not for use with `--cdm`. Ignored, with a warning, for a service that licenses every track with one DRM plugin, and for a remote session that the server CDM licenses. |
| `--export` | Write an [export](downloading.md#keys-vaults-and-export) of each title's tracks, DRM init data and content keys to the exports directory. |

### Network & proxy

| Flag | Description |
|---|---|
| `--proxy` | Proxy URI, a country or location code resolved from configured providers, or `provider:region` (e.g. `nordvpn:ca`, `gluetun:us`, `protonvpn:de:berlin`, `controld:yul`). |
| `--local-proxy` | With `--remote`, send the server's service requests through your machine's own connection, or through a `--proxy` that your machine connects to. Check it first with `unshackle tunnel-test`. See [Proxies & VPN](proxies-and-vpn.md#send-the-servers-requests-through-your-machine). |
| `--no-proxy` | Force-disable all proxy use. |
| `--no-proxy-download` | Bypass the proxy for **all downloads** (manifest, licence, and auth stay proxied). |
| `--proxy-download` | Use a different proxy for **all downloads**, in the same forms as `--proxy` (manifest, licence, and auth stay on `--proxy`). |
| `--remote` | Use a remote unshackle server. See [Remote sessions](remote-sessions.md). |
| `--local` | Use the local service code, also when the config sets `remote: true`. |
| `--server` | Name a remote server from the `remote_services` config. |

### Concurrency, caching & listing

| Flag | Default | Description |
|---|---|---|
| `--workers` | CPU threads + 4, at most 16 | Per-track download threads, and the limit on the requests at a time of a track, unless `--max-adaptive-workers` is higher. Without it, a track can open more connections, up to `--max-adaptive-workers`, and a track of small segments can run up to 16 requests on each HTTP/2 connection. |
| `--adaptive-workers` / `--no-adaptive-workers` | on | Change the connections of a track while it downloads, in segments or as one file in ranged parts: more while more are faster, fewer when fewer are as fast or on 429, 5xx or resets, but never fewer than `--workers` except on a 429. A single file never gets fewer than `--workers`. It starts at `--workers` and goes no higher than `--max-adaptive-workers`. It does nothing under `--speed-limit`. |
| `--max-adaptive-workers` | `--workers`, else 64 | The most connections of a track. The connections above the workers of each track come from one budget of the run, which the tracks that download at the same time share. unshackle refuses a value below the workers. |
| `--continue-downloads` | off | Keep completed segment files across runs and resume a previously failed download. One-off enable of the [`continue_downloads`](../reference/configuration/download.md#continue_downloads) config option. |
| `--downloads` | `1` | Number of video and audio tracks downloaded concurrently. Up to four subtitles download beside them; with `--skip-subtitle-errors`, the subtitles download one at a time after them. |
| `--speed-limit` | unlimited | Cap total download speed across all threads and tracks, e.g. `500k`, `5M`, `1.5G` or plain bytes/sec. Values are bytes, not bits (`5M` = 5.0 MB/s). `off` disables a configured limit. |
| `--no-cache` | off | Bypass the title cache. |
| `--reset-cache` | off | Clear the title cache. |
| `--list` | off | List the tracks of each title, then stop before track selection. |
| `--slow` | - | Delay between titles. Bare `--slow` = 60-120 s; `--slow MIN-MAX` (e.g. `--slow 20-40`) = a custom range in seconds, with MIN at least 5 and not more than MAX, and MAX at most 3600. |

!!! warning "Some flags cannot be combined"
    `--select-titles` and `--wanted` are mutually exclusive. `--vbitrate` and `--vbitrate-range` (and the audio equivalents) are mutually exclusive.

!!! info "Exit codes"
    `dl` exits with code 1 when a track download or a mux fails, or when a missing track or language stops the run. A signal gives code 128 plus the signal number: 143 for SIGTERM. A run that ends without a failure, a `--list` run included, exits with code 0.

---

## `search`

Find titles on a service. Like `dl`, `search` is a group whose subcommands are the installed services, and it reuses `dl`'s authentication, cookie, and proxy machinery.

```
unshackle search [OPTIONS] SERVICE [QUERY...]
```

Each service defines its own query syntax. unshackle prints the results as a tree of titles with their title IDs. Feed an ID straight into `dl`.

unshackle logs in to the service before the search. A service that declares a search with no login is the exception: unshackle then reads no cookies and no credentials, and `--profile` has no effect.

| Option | Description |
|---|---|
| `-p`, `--profile` | Profile for credentials and cookies. |
| `--proxy` | Proxy URI, country or location code, or `provider:region` (e.g. `controld:ca`). |
| `--local-proxy` | With `--remote`, send the server's search requests through your machine's own connection, or through a `--proxy` that your machine connects to. |
| `--no-proxy` | Force-disable all proxy use. |
| `--remote` | Search on a remote unshackle server. The server logs in to the service. unshackle sends it your credentials, cookies and cache for the profile, and saves the cache that the server sends back. A service that searches with no login gets none of them. |
| `--local` | Search with the local service code, also when the config sets `remote: true` for the service. |
| `--server` | Name a remote server from the `remote_services` config. |

```shell title="search examples"
unshackle search EXAMPLE "My Show"
unshackle search -p myprofile EXAMPLE "Another Show"
unshackle search --proxy nordvpn:ca SERVICE "query"
unshackle search --remote --server my_server SERVICE "query"
```

---

## `import`

Reconstruct a download (download → decrypt → mux) from an `--export` JSON file without re-contacting the service. It uses the DASH or ISM manifest that the export saved, or fetches the manifest again when the export has none. It injects the stored keys and then runs the normal `dl` pipeline. The service tag is read from the export file, not passed by you.

```
unshackle import EXPORT_FILE [DL_ARGS...]
```

unshackle forwards any `dl` options after the file verbatim, so you can override quality, range, proxy, and so on. The import selects tracks with the `dl` defaults, not with the selection of the export. Give the selection options of the export again, for example `-r HYBRID` for an export of HDR tracks.

```shell title="import examples"
unshackle import export.json
unshackle import export.json -r HDR10 --proxy US
```

The export file can be an export from `dl --export`, an export from an older version of unshackle, or an export from unidl. The file must name the service it came from.

---

## `archive`

Manage the [completion archive](../reference/configuration/download.md#completion-archive) that `dl --skip-existing` reads.

```
unshackle archive COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| `unshackle archive list [SERVICE]` | List the archived titles, or only those of one service. |
| `unshackle archive remove SERVICE TITLE_ID` | Delete every receipt of one title, so that the next `dl --skip-existing` downloads it again. |

`list` prints the title name and the archived variants, and below them the service tag and the title ID that `remove` takes:

```
My Show S01E01 Pilot  2160p DV H.265, 1080p SDR H.264
EXAMPLE 81234567
```

A receipt from an older version of unshackle has no title name, so `list` prints only its variants and its ID.
`remove` exits with code 1 when the archive has no receipt of that title. Both commands read only the archive of the
CLI, not the archives of API keys.

```shell title="archive examples"
unshackle archive list
unshackle archive list EXAMPLE
unshackle archive remove EXAMPLE 81234567
unshackle archive remove EXAMPLE -- -a1b2c3   # an ID that starts with "-"
```

---

## `tunnel-test`

Check `--local-proxy` before a real `--remote` run. The command finds the IP address that this
machine exits from, opens a tunnel to the server, and makes the server look up its exit IP address
through the tunnel. It stops at the first step that fails.

```
unshackle tunnel-test [--server NAME] [--proxy VALUE]
```

| Flag | Description |
|---|---|
| `--server` | Name of the remote server from `remote_services` config, if you configure more than one. |
| `--proxy` | Test the route through this proxy, as `--local-proxy --proxy` uses it. Takes any `--proxy` value. |

See [Proxies & VPN](proxies-and-vpn.md#send-the-servers-requests-through-your-machine).

---

## `setup`

Install the external tools and make a first config.

```
unshackle setup
```

The command takes no options and asks its questions at the prompt. It shows the missing [external tools](../getting-started/installation.md#external-tools-on-your-path) and downloads the ones you accept. It puts them in a `binaries` folder, in the package folder of a git clone or in your user data directory for a `uv` tool install. If no `unshackle.yaml` exists, it writes a first one: inside the clone, or to your user config directory for a `uv` tool install. It then makes the data folders and imports `.wvd` and `.prd` devices, one file or folder per answer, until you give an empty answer. It ends with a summary of the tools, the path of a config that it wrote, and a pointer to `env check`. You can run it again: it skips the tools it finds and never overwrites a config. [Installation](../getting-started/installation.md#what-unshackle-setup-does) gives the full steps and where each file goes.

```shell title="setup examples"
uv run unshackle setup   # from a git clone
unshackle setup          # from a uv tool install
```

---

## `cfg`

Read, set, delete, or show configuration values in `unshackle.yaml` without hand-editing YAML.

```
unshackle cfg [KEY] [VALUE] [OPTIONS]
```

| Argument / Option | Description |
|---|---|
| `KEY` | Dotted path into the config, e.g. `tag`, `serve.api_secret`, `directories.downloads`. |
| `VALUE` | Value to set. Parsed as a Python literal when possible, so `true`, `123`, `['a','b']`, and `{'k':1}` become real types; bare words stay strings. |
| `--unset` | Remove the configuration value. |
| `--list` | List all set configuration values. |

!!! warning "Comments are stripped"
    Writing a value through `cfg` rewrites the configuration file and **removes all comments** from it. If your config relies on comments, edit it by hand instead. Setting a value and using `--unset` together is an error. If a config key is set twice in the same block, every command warns with the line numbers of the two copies and uses the later copy. `cfg` stops without a change.

```shell title="cfg examples"
unshackle cfg --list                        # print entire config
unshackle cfg serve.api_secret              # read a nested key
unshackle cfg tag MYGROUP                    # set a string
unshackle cfg update_checks false           # literal → boolean False
unshackle cfg directories.downloads /mnt/dl # set a nested path
unshackle cfg tag --unset                    # remove a key
```

---

## `env`

Inspect and manage the project environment.

```
unshackle env COMMAND [ARGS]...
```

### `env check`

```
unshackle env check [--verbose]
```

| Option | Description |
|---|---|
| `--verbose` | Adds a Path column with the file that unshackle loads for each tool. Use it to find a tool that you want to replace. |

Prints a dependency table (Category / Tool / Status / Version / Req / Purpose) that shows which external tools unshackle finds on your `PATH` and the version that each one reports. The version is `-` when a tool does not report one. It also gives a summary of how many required tools are present. If a required tool is missing, it tells you to run [`unshackle setup`](#setup).

When `directories.plugins` holds a [plugin](drm-and-cdm.md#drm-plugins), a second table (Plugin / Status / Version / dl flag / Failure) shows each loaded plugin with its version and the `dl` flag that it gives, and each plugin that did not load with the reason.

| Category | Tools |
|---|---|
| Core | FFmpeg*, FFprobe*, MKVToolNix*, mkvpropedit*, boltcutter*, MP4Box |
| DRM | shaka-packager*, mp4decrypt |
| HDR | dovi_tool, HDR10Plus_tool |
| Subtitle | SubtitleEdit, CCExtractor |
| Player | FFplay, MPV |
| Network | HolaProxy, Caddy, Docker, git |
| Service | The tools that a loaded service declares |

<small>* required. All others are optional.</small>

### `env info`

```
unshackle env info
```

Shows the location unshackle loaded the configuration file from. If it found no file, it shows the candidate locations instead. It then prints a table of every configured directory (downloads, temp, cache, cookies, logs, exports, WVDs, PRDs, services, and more).

### `env theme`

```
unshackle env theme [NAME]
```

Without `NAME`, lists every theme with its source (shipped or user), its colours and the active
mark. A theme file that is not valid shows with the reason. The list also shows the folder of your
theme files. With `NAME`, prints a sample of that theme: a rule with its name, the banner, colour
swatches, help text with option rows, a track listing, log lines, a progress bar and a pulse bar.
In a terminal at least as wide as the console output (see
[`wide_output`](../reference/configuration/misc.md#appearance)), the sample moves for 5 seconds. Set your choice with
the [`theme`](../reference/configuration/misc.md#appearance) config key. See [Themes](themes.md).

### `env clear`

Clear an environment directory. unshackle empties the directory, except the task folders of a download that still runs, makes it again, and reports the number of files and bytes it freed.

| Command | Description |
|---|---|
| `unshackle env clear cache [SERVICE]` | Clear the cache directory, or only one service's cache subdirectory. A clear of the whole directory keeps the [completion archive](../reference/configuration/download.md#completion-archive). |
| `unshackle env clear temp` | Clear the temp directory. |

```shell title="env examples"
unshackle env check
unshackle env info
unshackle env theme
unshackle env clear cache
unshackle env clear cache EXAMPLE   # one service only
unshackle env clear temp
```

---

## `kv`

Manage Key Vaults. You configure vaults under [`key_vaults`](../reference/configuration/vaults.md) in `unshackle.yaml`. unshackle normalises service tags automatically.

```
unshackle kv COMMAND [ARGS]...
```

### `kv copy TO_VAULT FROM_VAULT...`

Copy content keys from one or more source vaults into a destination vault. unshackle skips rows whose KIDs match, unless the existing row has no content key. unshackle never alters or deletes existing data.

A vault argument is the name of a vault in the config, or the path to an SQLite vault file. Use a path to import a vault file that is not in the config.

| Option | Description |
|---|---|
| `-s`, `--service` | Only copy data for a specific service. |
| `-l`, `--local-only` | Only copy data for services installed locally. Mutually exclusive with `--service`. |

### `kv sync VAULT...`

Make sure that two or more vaults hold the same set of content keys, essentially a chained bidirectional copy. More than one vault is necessary. Accepts the same `--service` / `--local-only` options as `copy`.

### `kv add KEY...`

Add content keys to vaults. Each `KEY` is a `KID:KEY` pair (32 hex : 32 hex; unshackle removes dashes from the KID), or the path of a UTF-8 file with one `KID:KEY` pair per line. unshackle skips every file line that is not a pair. An argument that is not a pair or an existing file stops `kv add` with an error.

unshackle sends the content keys to each vault, also when another vault already holds them, and reports how many each vault already held.

| Option | Description |
|---|---|
| `-s`, `--service` | The service to add the content keys to. Without it, unshackle writes them to the `generic` table. |
| `-v`, `--vault` | A vault name from the config, or the path to an SQLite vault file. Repeat it for more vaults. Without it, unshackle writes to every configured vault that does not set `no_push`. |

### `kv search KID`

Find a KID (32 hex characters; unshackle removes dashes) in the configured vaults and report its content key.

| Option | Description |
|---|---|
| `-s`, `--service` | Limit the search to a specific service tag. |
| `-v`, `--vault` | Limit the search to a specific configured vault by name. |

!!! note
    unshackle cannot enumerate remote vaults without a service, so pass `--service` when you examine them.

### `kv prepare VAULT...`

Make service tables on vaults that use tables, for every installed service, where they do not already exist.

```shell title="kv examples"
unshackle kv copy main backup1 backup2
unshackle kv copy main backup -s EXAMPLE
unshackle kv copy main ~/Downloads/key_store.db -s EXAMPLE
unshackle kv sync main mysql_vault
unshackle kv add 0123456789abcdef0123456789abcdef:fedcba9876543210fedcba9876543210
unshackle kv add keys.txt -s EXAMPLE -v main -v backup
unshackle kv search 0123456789abcdef0123456789abcdef -s EXAMPLE -v main
unshackle kv prepare main mysql_vault
```

---

## `wvd`

Manage Widevine Device (`.wvd`) files. Devices live in the configured WVDs directory.

```
unshackle wvd COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| `wvd add PATHS...` | Validate and move one or more `.wvd` files into the WVDs directory. |
| `wvd delete NAMES...` | Delete `.wvd` files by name (without extension). Prompts for confirmation. |
| `wvd parse PATH` | Parse a `.wvd` and print its System ID, security level, type, flags, and client info. Relative paths resolve against the WVDs directory. |
| `wvd dump WVD_PATHS... OUT_DIR` | Extract a device's contents (metadata, private key, client ID, VMP) into `OUT_DIR/<name>/`. With no paths, dumps every WVD in the WVDs directory. `dump` skips a device whose `OUT_DIR/<name>/` folder is not empty. |
| `wvd new NAME PRIVATE_KEY CLIENT_ID [FILE_HASHES]` | Create a new `.wvd` from a PEM private key and a `ClientIdentification` blob, optionally with a VMP (`FileHashes`) blob. |

`wvd new` options:

| Option | Default | Description |
|---|---|---|
| `-t`, `--type` | `Android` | Device type. |
| `-l`, `--level` | `1` | Security level (1-3). |
| `-o`, `--output` | WVDs dir | Output directory. |

```shell title="wvd examples"
unshackle wvd add device.wvd
unshackle wvd parse nexus_6p_1234_l1
unshackle wvd dump device.wvd ./out_dir
unshackle wvd new "Nexus 6P" private_key.pem client_id.bin vmp.bin -t ANDROID -l 3
```

---

## `prd`

Manage PlayReady Device (`.prd`) files. Devices live in the configured PRDs directory. Each command runs the matching `pyplayready` command.

```
unshackle prd COMMAND [ARGS]...
```

### `prd new PATHS...`

Make a new `.prd`. Give either a single folder that contains `zgpriv.dat` (group key) and `bgroupcert.dat` (group certificate), or two file paths (group key, then group certificate). `prd new` refuses a certificate chain that has a device certificate already or that has expired.

| Option | Description |
|---|---|
| `-e`, `--encryption_key` | Optional device ECC private encryption key (generated if omitted). |
| `-s`, `--signing_key` | Optional device ECC private signing key (generated if omitted). |
| `-o`, `--output` | Output directory or `.prd` file path. The default is the folder that you give, else the PRDs directory. |

`prd new` does not overwrite an existing file.

### `prd reprovision PRD_PATH`

Reprovision an existing device by replacing its leaf certificate and keys. Only a provisioned device of version 3 or higher can do reprovisioning. Accepts the same `-e` / `-s` / `-o` options. By default it overwrites the device in place.

### `prd test DEVICE`

Do a test of a device against the Microsoft PlayReady demo server and print the returned content keys.

| Option | Default | Description |
|---|---|---|
| `-c`, `--ckt` | `aesctr` | Content key encryption type: `aesctr` or `aescbc`. |
| `-sl`, `--security-level` | `2000` | Minimum security level: `150`, `2000`, or `3000`. |

If the server refuses the licence, `prd test` logs the server reply and exits with code 0.

### `prd export PRD_PATH`

Write the group key (`zgpriv.dat`) and the group certificate (`bgroupcert.dat`) of a device into `OUT_DIR/<name>/`. `-o` sets `OUT_DIR`; the default is the current directory. A version 2 device has no group key, so `export` writes only the certificate. If the folder is not empty, `export` writes nothing.

### `prd inspect`

Show each certificate of a certificate chain: type, security level, expiry date, name, features and keys. Give `-d` with a `.prd` file, or `-c` with a chain file such as `bgroupcert.dat`.

```shell title="prd examples"
unshackle prd new ./device_folder/
unshackle prd new zgpriv.dat bgroupcert.dat -o /out/dir
unshackle prd reprovision mydevice.prd
unshackle prd test mydevice.prd -sl 3000 -c aescbc
unshackle prd export mydevice.prd -o ./out_dir
unshackle prd inspect -d mydevice.prd
```

---

## `serve`

Serve your local Widevine/PlayReady devices and the REST API for remote access. Built on `aiohttp`.

```
unshackle serve [OPTIONS]
```

| Option | Default | Description |
|---|---|---|
| `-h`, `--host` | `127.0.0.1` | Host to serve from. `0.0.0.0` accepts connections from other machines. |
| `-p`, `--port` | `8786` | Port to serve from. |
| `--caddy` | off | Also serve through Caddy as a reverse proxy, with the `Caddyfile` in your user config directory. Needs the `caddy` binary. |
| `--api-only` | off | Serve only the REST API, not the CDM endpoints. Incompatible with `--no-widevine`/`--no-playready`. |
| `--cdm-only` | off | Serve only the Widevine/PlayReady CDM endpoints, plus `/api/health` and the dashboard: no REST API, no remote sessions and no Swagger UI. Incompatible with `--api-only` and `--remote-only`. |
| `--no-widevine` | off | Disable the Widevine CDM endpoints. |
| `--no-playready` | off | Disable the PlayReady CDM endpoints. |
| `--no-key` | off | Disable API-key authentication (allows all requests). |
| `--debug-api` | off | Include tracebacks/stderr in API error responses. |
| `--debug` | off | Enable debug logging for API operations. |
| `--remote-only` | off | Expose only the [remote session routes](../dev/rest-api/remote-sessions.md#routes) and the dashboard routes when `serve.dashboard.key` is set. Implies `--api-only`. |
| `-q`, `--quiet` | off | Headless mode: no banner and no Rich output, plain log lines on stderr. With `--debug`, also writes the log to a file in `directories.logs`. |

WVD files in the WVDs directory and PRD files in the PRDs directory are auto-loaded. The REST API lives under `http://<host>:<port>/api/`, with Swagger UI at `/api/docs/` and a health check at `/api/health`.

!!! warning "Configure `api_secret` first"
    Unless you pass `--no-key`, `serve.api_secret` must be set in your config. Requests authenticate with the `X-Secret-Key` header. `--no-key` disables authentication entirely. Only use it on a trusted, private network.

    ```yaml title="unshackle.yaml"
    serve:
      api_secret: "your-api-secret"
      users:
        your-secret-key:
          devices: ["device_name"]           # Widevine devices
          playready_devices: ["device_name"] # PlayReady devices
          username: user
    ```

```shell title="serve examples"
unshackle serve
unshackle serve -h 0.0.0.0 -p 8080
unshackle serve --api-only
unshackle serve --remote-only
unshackle serve --caddy
```

---

## `util`

Various helper media utilities. When you give a command a directory, it processes every `.mkv`/`.mp4` inside it in natural (S01E01 before S01E10) order.

```
unshackle util COMMAND [ARGS]...
```

### `util refresh-services`

```
unshackle util refresh-services
```

Force a refresh (git pull / hard reset) of all service repos configured under `directories.services`. This updates the clones on disk. A server that is already running reloads the changed services through `POST /api/maintenance/refresh-services` or `serve.services_refresh_interval` instead.

### `util crop PATH ASPECT`

Losslessly crop H.264/H.265 video at the bitstream level. `ASPECT` is a `W:H` target such as `2.39:1`.

| Option | Default | Description |
|---|---|---|
| `--letter` / `--pillar` | `--letter` | Crop top/bottom (`--letter`) or the sides (`--pillar`). |
| `-o`, `--offset` | `0` | Fine-tune the computed crop area if not perfectly centred. |
| `-p`, `--preview` | off | Preview the crop in MPV (or FFplay) instead of writing a file. |

### `util range PATH`

Losslessly set the video range flag to full or limited at the bitstream level.

| Option | Default | Description |
|---|---|---|
| `--full` / `--limited` | - | Full (0-255) or limited (16-235) range. |
| `-p`, `--preview` | off | Preview instead of writing a file. |

### `util test PATH`

Decode an entire video with FFmpeg and report any corruptions or errors. By default it does a test of every track. It cannot do a test of subtitles.

| Option | Default | Description |
|---|---|---|
| `-m`, `--map` | `0` | Do a test of specific tracks with FFmpeg's `-map`, for example `0:v:0` or `0:a`. |

```shell title="util examples"
unshackle util refresh-services
unshackle util crop video.mkv 2.39:1
unshackle util crop ./season/ 16:9 --pillar -o 10
unshackle util range video.mkv --full
unshackle util test video.mkv -m 0:v:0
```

---

## See also

- [Installation](../getting-started/installation.md): install unshackle and its dependencies.
- [Quick Start](../getting-started/quickstart.md): your first download.
- [Configuration file](../getting-started/configuration-file.md): set defaults for any `dl` flag and configure vaults, proxies, and directories.
