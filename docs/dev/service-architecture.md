# Service Architecture

This page is the conceptual map of the internal object model that a **service author**
works against. It ties together the moving parts: the `Service` base class, the
`Title` hierarchy a service returns, the `Track` model those titles carry, the
manifest parsers that make tracks, the DRM hooks that license and decrypt them,
and the request and HTTP session objects wired up for you at construction time.

!!! info "Who this page is for"
    This is a **developer reference**. If you only want to *download* titles, you never
    touch these classes directly. See [Downloading](../guide/downloading.md) and the
    [CLI reference](../guide/cli-reference.md) instead. If you write or read a
    service plugin, this page explains what each object is and how the pieces connect.
    For a guided, step-by-step walkthrough, see [Creating a Service](creating-a-service.md).
    For exact signatures, see the auto-generated [Service API](../reference/api/service.md),
    [Titles API](../reference/api/titles.md), and [Tracks API](../reference/api/tracks.md).

## The shape of a download

A service is a translator between one streaming platform and unshackle's generic
pipeline. It never downloads or decrypts anything itself. It only answers questions.
The `dl` command drives the whole flow and only ever calls three required methods on
your service, in order:

```text
Service.get_titles        →  which movies / episodes / songs exist
      │
Service.get_tracks        →  fetch a manifest for one title ...
      │
manifest.to_tracks        →  ... parsed into Video / Audio / Subtitle tracks
      │
Track.download            →  DRM license (service license hooks → CDM), then
      │                      fetch + merge + decrypt segments (boltcutter or the decrypt tool)
      │
Tracks.mux                →  mkvmerge → tagged .mkv (movie / episode)
      │                      a Song skips the muxer and keeps its own container
```

1. **`get_titles()`** returns a `Titles` collection: the movies, episodes, or songs
   the platform exposes for the requested ID.
2. **`get_tracks(title)`** returns a `Tracks` object for a single chosen title. In
   practice this means fetching a manifest and handing it to a parser, which builds
   the `Video`/`Audio`/`Subtitle` objects.
3. **`get_chapters(title)`** returns any chapter markers.

The core does everything after that (track selection, licensing, decryption,
repacking, subtitle conversion, and muxing) with the objects your service
returned. Your job is to give accurate `Title` and `Track` objects. The framework
does the rest.

## The `Service` base class

Every service subclasses `unshackle.core.service.Service`, an abstract base class.
Two kinds of members matter: **class variables** that give the details of the service, and
**methods** that the pipeline calls.

### Class variables

Declared at the top of your service class, class variables such as `ALIASES`, `GEOFENCE` and
`NO_SUBTITLES` describe the service to the framework. The attributes table of
[`Service`][unshackle.core.service.Service] in the Service API gives each one, with its type and purpose.

### Required methods

These are abstract. A service will not load unless it defines all three:

- `get_titles() -> Titles_T`: find the title collection for the requested ID.
- `get_tracks(title) -> Tracks`: assemble the track set for one title.
- `get_chapters(title) -> Chapters`: return chapter markers (may be empty).

### Optional methods and hooks

- **`authenticate(cookies=None, credential=None)`**: the base implementation loads a
  `CookieJar` into `self.session.cookies` and stores `self.credential`. Override it to
  do a real login handshake.
- **`search()`**: raises `NotImplementedError` by default. Write it so that the
  `search` command can operate. unshackle calls `authenticate()` first, unless the
  service sets `ANONYMOUS_SEARCH`.
- **`get_titles()`** for `dl --list-titles`: unshackle calls `authenticate()` first, unless
  the service sets `ANONYMOUS_LIST_TITLES`.
- **Licence callbacks**: see [DRM hooks](#drm-hooks) below.
- **`request_input(prompt, qr=None, rows=None, title="")`**: prompts the user. It goes through the
  remote session input bridge, the REST download job relay, or the rich console. `rows`, a mapping
  of label to value, shows as a panel above the prompt on a terminal, and as text lines at the
  start of the prompt everywhere else.
- **`wait_for_approval(message, check, timeout, interval=3.0, qr=None, title="Device Pairing")`**: shows a message, then
  calls `check` until it returns a value. Use it for a login that the user approves on
  another device, such as a pair code. A remote session shows the message as a log
  line, and a REST download job shows it as the job's `notice`. A mapping of label to value as
  `message` shows as a panel for the time of the wait on a terminal, and as text lines
  everywhere else. Both methods take `qr`, the
  text of a QR code to scan, and the terminal or UI that shows the user the message draws it.
  When the login API gives only a PNG, `read_qr_image(data)` in `unshackle.core.console`
  gives the text.
- **Event callbacks**: `on_segment_downloaded`, `on_track_downloaded`,
  `on_track_decrypted`, `on_track_repacked`, `on_track_multiplex` let a service react to
  pipeline events.

### What `__init__` wires up for you

You rarely override `__init__`. The base constructor takes the Click context and sets
up the objects your methods rely on, such as `self.session`, `self.cache` and `self.track_request`.
The attributes table of [`Service`][unshackle.core.service.Service] lists each one.
[Request and HTTP session objects](#request-and-http-session-objects) explains the main ones.

The constructor also resolves proxies: it reads `--proxy`, which `dl` and `search` have already
resolved through the per-service `proxy_map`. Without an explicit proxy, it does a live IP check
and, when it detects a geoblock, fetches a proxy to the first `GEOFENCE` region that `GEOBLOCK`
allows, as the attributes of [`Service`][unshackle.core.service.Service] give. When no such region
is left, the run stops with a "not available in your region" error; pass `--proxy` yourself.
A proxy whose exit is in a `GEOBLOCK` region stops the run the same way. A proxy whose exit is
outside `GEOFENCE` logs a warning and the run continues.
See [Proxies and VPN](../guide/proxies-and-vpn.md).

!!! note "`TrackRequest`"
    `self.track_request` is a [`TrackRequest`][unshackle.core.service.TrackRequest] built from the
    CLI. Use it in `get_tracks` to decide which variants to fetch. A service that fetches
    the HYBRID variants itself must also fetch HDR10P when `generate_dv` is set and
    the title has no DV track, because unshackle prefers an HEVC HDR10+ base.
    `get_tracks_for_variants` does this for you.

## Titles and the `Title` hierarchy

`get_titles()` returns a **title collection**, one of the `Titles_T` types. Each
collection holds one or more `Title` objects (`Title_T`). There are three parallel
families, one per media kind:

| Media kind | Item (`Title_T`) | Collection (`Titles_T`) |
|---|---|---|
| Movies | `Movie` | `Movies` |
| TV | `Episode` | `Series` |
| Music | `Song` | `Album`, and `Music` (the base collection) |

All items subclass `Title`, which carries the shared identity: a **unique `id`**, the
originating `service` class, an optional original `language`, arbitrary `data`, and a
freshly-constructed `self.tracks = Tracks()` that `get_tracks` will fill. Collections
use sorted lists, so titles stay in a stable order.

!!! warning "The unique ID is validated"
    `Title.__init__` rejects a falsy `id_`, and rejects any ID shorter than 4 characters
    (`"The unique ID is not large enough, clash likely."`). Pick a stable, sufficiently
    unique identifier from the platform.

### Constructors at a glance

Each subclass adds its own required fields on top of `id_` and `service`:

=== "Movie"

    ```python
    Movie(id_, service, name, year=None, language=None, data=None, description=None)
    ```

    You must give `name`. `year` is optional, but it must be a positive integer if you
    give it.

=== "Episode"

    ```python
    Episode(id_, service, title, season, number,
            name=None, year=None, language=None, data=None,
            description=None, air_date=None)
    ```

    `title` is the **show** name. You must give `season` and `number`, and `0` is a
    valid value. unshackle converts an `air_date` to a `date` so the `{date}` naming
    token stays clean, and it discards a placeholder episode `name` like `"Episode 4"`
    automatically.

=== "Song"

    ```python
    Song(id_, service, name, artist, album, track, disc=1, year=None,
         language=None, data=None, ...)
    ```

    You must give `name`, `artist`, `album`, and `track`, and unshackle validates them. `disc` defaults to
    1, and `year` is optional. A single therefore needs no `disc`, and an undated release
    needs no `year`.

    A `Song` also takes optional metadata keywords that the tagger and the naming templates
    read: `album_artist`, `release_type`, `total_tracks`, `total_discs`, `genre`,
    `explicit`, `isrc`, `upc`, `copyright`, `label`, `lyrics`, `synced_lyrics`,
    `lyrics_suffix`, and `artwork_url`. Read the class for the current list. Give `lyrics` as
    plain text: the tagger embeds it as is. With `synced_lyrics` (timed LRC, SRT or TTML) and
    `lyrics_suffix` (`".lrc"`, `".srt"`, `".ttml"`), unshackle also saves the timed lyrics beside the
    final audio file under that suffix. A `Song` refuses any other suffix. To make LRC or SRT
    text from millisecond times, use `lrc_stamp`, `cues_to_lrc`, `lrc_to_cues` and `cues_to_srt` from `unshackle.core.music`.
    You can set these fields in `get_tracks()` too, and a remote client gets them back.

    For a playlist whose songs keep the tags of their own album, give `position` (a positive integer,
    from 1) to every song. The track list, the download order and `-w` then use that number. The
    tags, the file name and the folder keep `track`, `disc` and `album`. Set it in `get_titles()`,
    because a remote client does not read it again after the listing. Such a song also needs an `id` that
    stays the same in each listing: `position` does not identify it.

    `Album` and `Music` take the facts of the collection itself: `kind`, `title`, `artist`, `year`,
    `total_tracks`, `total_discs`, `artwork_url`, `total_duration`, `owner` and `description`. A
    remote client gets all of them. When every song has the same `album` and `album_artist`, the listing
    takes a `title`, `artist` or `year` that you do not give, and the release date, quality, genre and
    label, from the first song. The listing of any other collection, such as a playlist of single songs,
    has no line for them. `build_music_from_songs` uses the same test before it takes the title, artist, year, artwork or
    totals from the songs.

    The tagger also falls back to `Song.data` for fields the constructor did not get, such
    as the composer or a full release date. It reads the top level of that dict and a
    nested `metadata` sub-dict, with the nested keys winning, so either shape works. The keys
    that a remote client gets back are `MUSIC_DATA_KEYS` in `unshackle/core/titles/music.py`,
    for example `artists` (a list) and `replaygain_track_gain`.

    From `get_tracks()`, a music service gives **one `Audio` track for each codec and
    bitrate it offers for a `Song`**. The framework then selects one with its usual audio
    options, `-a`/`--acodec` and `--abitrate`, and its usual audio sorting. A movie or an
    episode uses the same options. `-q`/`--quality` sets the video height only and does not
    apply to music. The audio sort ranks a hi-res FLAC above a CD FLAC by `bitrate`. Set
    `bit_depth` and `sample_rate` (Hz) on each `Audio` track, and `--list` shows them for a
    `Song` as "24-bit / 96 kHz", so do not write that text into `name`. The same two keys in
    `Song.data` give the Hi-Res badge in the release listing.

    When the first song's `Song.data` has no bit depth or sample rate, or a lower one, `dl`
    copies them from the best selected lossless track (FLAC, ALAC or PCM) of the first song.
    If that changes the Quality row, `dl` shows the release header again. A lossy track
    changes nothing.

    A `Song` is an ordinary `Title` on the one generic download path. unshackle has no
    music-specific service API and no separate path for music.

    Core picks the container of a `Song` from the codec in the downloaded file, so a music
    service does not rename the track path. Read
    [Music output files](../guide/output-and-naming.md#music-output-files).

    The **MUSIC_EXAMPLE** reference service, at `unshackle/services/MUSIC_EXAMPLE/`, shows
    the full music surface.

### Title remapping

After the service fetches the titles (and after any cache), the framework applies
`remap_titles(titles, title_map)` with the per-service `title_map` config. This does an
**exact-string** rename (it compares `Episode`s on their show `title`, and `Movie`s and
`Song`s on their `name`), so you can change a platform's odd naming to what your
library expects. `get_titles_cached()` also cache-wraps the titles, and it is region-
and account-aware. See the [TitleCacher](#request-and-http-session-objects) notes.

The ordering here is deliberate on both sides. The framework applies `title_map` **after**
the title cache so that editing the map takes effect immediately, without forcing a cache
reset, and **before** metadata enrichment (`--enrich`) so that an explicit enrich override
still wins over a mapped name.

## Tracks and the `Track` model

A `Tracks` object is the container `get_tracks` returns. It has typed buckets
(`videos`, `audio`, `subtitles`, `chapters`, and `attachments`) plus a `manifest_url`.
Iterating a `Tracks` yields **only** video, audio, and subtitle tracks (not chapters or
attachments), and the canonical display/mux order is Video → Audio → Subtitle → Chapter
→ Attachment.

!!! warning "Track IDs must be deterministic"
    `Tracks.add` refuses duplicate IDs. Track IDs are CRC32-derived from the track's
    identity (URL, codec, language, bitrate) and **must be stable across requests**, never
    random. The manifest parsers already do this correctly. If you assemble tracks by hand,
    keep IDs deterministic or `add` will raise.

### The base `Track`

`Track` is the base for `Video`, `Audio`, and `Subtitle`. (`Chapter`, `Chapters`, and
`Attachment` are standalone classes, **not** `Track` subclasses.) Every track records its
delivery method in `Track.Descriptor`, which tells unshackle how to download it:

| Descriptor | Delivery |
|---|---|
| `URL` | A single direct URL. |
| `HLS` | HTTP Live Streaming. |
| `DASH` | Dynamic Adaptive Streaming over HTTP. |
| `ISM` | Smooth Streaming. |

The main attributes include `url` (a string or list of strings), `language` (a
`langcodes.Language`), `drm` (an optional iterable of DRM objects), `needs_repack`, and
descriptor-specific state stashed in `track.data["hls"]` / `track.data["dash"]`. If you
do not give a `name`, unshackle derives a human-readable name from the language.

When each URL of a `URL` track costs a request, give the track an empty `url` and set
`track.resolve_url` to a callable that returns the URL. unshackle calls it only for a
track that it downloads. Over `--remote`, the client asks the server for the URL of
each track it downloads, and the server calls the callable then. A track whose callable
fails gets no URL, and its download fails.

When the service has the media playlist of an HLS track as text and no playlist URL, set
`track.data["hls"]["playlist_text"]` to the text, and set `url` to a URL that its segment URIs
resolve against. unshackle downloads from the text and does not fetch a playlist. A `from_file`
playlist works the same way. Over `--remote` and in an export, the text goes with the track,
but a `file:` URL does not. The client accepts the text only as a media playlist whose segment
URIs are absolute `http` or `https` URLs, and drops the track otherwise.

### `Video`

`Video` adds `codec`, `range`, `bitrate`, `width`, `height`, `fps`, `scan_type`, and
closed-caption descriptors. The relevant enums:

- **`Video.Codec`**: `AVC` (H.264), `HEVC` (H.265), `VVC` (H.266), `VC1`, `VP8`, `VP9`, `AV1`, `LCEVC`.
- **`Video.Range`**: `SDR`, `HLG`, `HDR10`, `HDR10P` (HDR10+), `VIVID` (HDR Vivid), `DV` (Dolby
  Vision), and `HYBRID`. `HYBRID` is special: it tells the pipeline to select both an HDR10(+) or PQ HDR Vivid base and
  a DV track and merge the DV RPU onto the base track with `dovi_tool` (see
  [Dolby Vision hybrid](#dolby-vision-and-hybrid)).

!!! note "Bitrate units"
    Both `Video` and `Audio` store `bitrate` in **bits per second** (rounded up). The
    string form displays kb/s, and `--vbitrate` and `--abitrate` compare in kb/s.

When the file of a track also holds a track of another kind, set `track.data["own_stream_only"] = True`
on the track. The mux then takes from that file only the track of the same kind: the video of a video
track, or the audio of an audio track. Use it for a video file with in-band audio that the
service also gives as audio tracks, or for an audio version that comes as a whole video file.
The value also goes to a `--remote` client. A track without it muxes everything in its file.

When an audio track is a different mix of the film (a family-friendly mix, a commentary, an
isolated score), set `track.data["audio_variant"] = True` on it and give each mix its own `name`.
For each language (and each codec when `-a` names more than one), selection keeps the best
unmarked track and also the best marked track of each name, after the `-a`, `--channels`,
`--abitrate` and language filters. Marked tracks without a name count as one mix. The main
track comes first and keeps the default flag; a marked track gets it only when its language has
no unmarked track. The value also goes to a `--remote` client. Without the mark, selection
keeps one track per language.

### `Audio`

`Audio` adds `bitrate`, `channels`, `joc` (Joint Object Coding, the Atmos indicator),
`descriptive`, `bit_depth` and `sample_rate` (Hz). DASH sets `sample_rate` from
`audioSamplingRate`, ISM from `SamplingRate`, and HLS sets both from the `BIT-DEPTH` and
`SAMPLE-RATE` attributes when the playlist has them. A service sets `bit_depth` itself. `Audio.Codec` covers `AAC`, `AC3` (`DD`), `EC3` (`DD+`), `AC4`,
`OPUS`, `OGG` (Vorbis), `DTS`, `DTSX`, `DTSHD`, `MPEGH`, `AV3A` (Audio Vivid), `ALAC`, `FLAC`, `MP3`, and `PCM`. The `atmos` property is `True` when
`joc` is set (or when `extra` flags it).

### `Subtitle`

`Subtitle` adds three mutually-constrained flags: `cc` (closed captions), `sdh`
(subtitles for the deaf and hard-of-hearing), and `forced`. A track cannot be both `cc`
and `sdh`, and `forced` cannot combine with either. `Subtitle.Codec` includes `SubRip`
(SRT), `WebVTT` (VTT), `SubStationAlpha`/`SubStationAlphav4` (SSA/ASS),
`TimedTextMarkupLang` (TTML), `SAMI`, `SCC`, and the box-encapsulated DASH formats `fTTML`
(STPP) and `fVTT` (WVTT). Subtitles receive post-download normalisation
(segment merging, WebVTT sanitisation, format conversion, and optional SDH stripping),
all documented for users in [Subtitles](../guide/subtitles.md).

### Chapters and attachments

- **`Chapter(timestamp, name=None)`**: a single marker. The timestamp accepts
  `HH:MM:SS[.mmm]`, integer milliseconds, or float seconds.
- **`Chapters`**: a sorted collection that auto-inserts a `00:00:00.000` chapter and
  reads/writes OGM Simple format.
- **`Attachment`**: a font or image attached to the mux (for example, fonts an ASS subtitle
  references), built from a local `path` or a `url`. A `url` attachment downloads through
  the same downloader as a track, with the same retries. If it still fails, `dl` stops the
  run with a one-line error.

### Selection, sorting, and muxing

`Tracks` is also the selection engine the `dl` command uses. It offers
`sort_videos` / `sort_audio` / `sort_subtitles` (P2P-standard ordering), predicate-based
`select_*` filters, `by_resolutions`, and `by_language`. When downloads finish, the same
object multiplexes everything: **`Tracks.mux(title, ...)`** builds and runs an
`mkvmerge` command, applying language, default-track, forced, and hearing-impaired flags,
attaching chapters and fonts, and writing a `.muxed.mkv` (or `.mka` / `.mks` for
audio- or subtitle-only sets). As a service author you never call `mux` yourself. You
only return correct tracks.

## Manifest parsers

Most services do not assemble tracks by hand. They give a manifest to one of three parsers
in `unshackle.core.manifests`. Each parser has the same three-part contract:

| Format | Class | Notes |
|---|---|---|
| MPEG-DASH (`.mpd`) | `DASH` | Parses `<MPD>`; enumerates tracks from the first content period. |
| HLS (`.m3u8`) | `HLS` | Requires a **variant (master) playlist**, not a media playlist. |
| Smooth Streaming (`.ism`) | `ISM` | Synthesizes init segments from `CodecPrivateData`. |

### The parser contract

1. **Construct**: `DASH.from_url(url, session=...)` or `DASH.from_text(text, url)`
   (and likewise for `HLS` / `ISM`). Always pass a `url`, even to `from_text`,
   because the parser needs it to make relative segment paths absolute.
2. **`to_tracks(...)`**: parses the manifest into a `Tracks` container of `Video`,
   `Audio`, and `Subtitle` objects, each carrying descriptor-specific state.
3. **`download_track(...)`**: a staticmethod the core calls to fetch, decrypt, and merge
   segments. You do not call it. You only return the tracks it will operate on.

A typical `get_tracks` therefore looks like fetching the manifest text with
`self.session` and returning `DASH.from_text(mpd, url).to_tracks(language=title.language)`.

!!! tip "Pass the original language"
    DASH and HLS `to_tracks` raise `ValueError` if they cannot derive a track's language
    and you gave no valid fallback. Always pass the title's original recorded
    language. For HLS, `to_tracks` uses this fallback directly for the primary track,
    because HLS variants carry no language.

DASH and HLS `to_tracks` skip a Representation or variant whose codec unshackle does not
know, and log one warning with its codec string. They raise `ValueError` only when they skip at
least one and no track is left.

An HLS master can list one video playlist once for each audio group. `to_tracks` makes one track from
each playlist URI, from the `EXT-X-STREAM-INF` line with the lowest `BANDWIDTH`. So
`track.data["hls"]["playlist"]` and its `stream_info.audio` and `media` name only the audio group of that
line, and the track bitrate includes the smallest audio.

An HLS master can list one rendition in several audio groups. `to_tracks` makes one track from it, and
`track.data["hls"]["media"]` holds the entry of the group with the lowest variant `BANDWIDTH`. If you
read a bitrate from its `group_id`, the value can be lower than the real one, because the master does
not say for which group the file was encoded.

### Segment-filtering hooks

- **HLS**: set `track.OnSegmentFilter(segment)` to drop unwanted segments (ads/bumpers).
  An `EXT-X-KEY` applies to each later segment until the next `EXT-X-KEY` with the same
  `KEYFORMAT`, or with another `METHOD`, also when the filter or `--sample` drops the segment
  that carries it. `METHOD=NONE` ends every `EXT-X-KEY`. unshackle ignores an `EXT-X-KEY` that
  applies to dropped segments only: no licence, no request and no new decryption. It also
  ignores the `EXT-X-DISCONTINUITY` of a dropped segment. A dropped ad break thus does not
  disturb decryption when the playlist repeats the `EXT-X-KEY` of the title after the break.
  Without the repeat, the segments after the break take the `EXT-X-KEY` of the ads, and
  `METHOD=NONE` there makes them clear.
- **DASH**: pass a `period_filter` callable to `to_tracks` to drop whole periods.
  unshackle automatically drops the caching-breadth periods that some services send, and the non-`content` segment types.

### Format gotchas worth knowing

- **DASH** enumerates tracks from only the *first* content period, but downloads segments
  from *all* content periods matching the representation. The parser reads `SegmentTemplate`,
  `SegmentList`, and `SegmentBase` addressing, and `$Number%0Nd$` padding.
  When a period's fragment timeline starts again near 0, as in a stitched ad stream that
  packages each part of the title on its own, the merge moves that period to follow the
  periods it keeps before it. A timeline that continues is not changed, so the gaps of filtered ad
  periods stay in it. Audio that runs past a period join is cut where the next period
  starts. Plain WebVTT periods and HLS subtitles across `EXT-X-DISCONTINUITY` blocks
  get the same treatment: fVTT through its tfdt, and WebVTT through its cue times, which move to
  the block's playlist start when that puts more cues inside the block.
  A whole WebVTT file that the periods share downloads once. When the download drops a period
  that lists the file, unshackle keeps only the cues of each kept period and moves them to
  the start of that period in the output. The file start of a period is its
  `presentationTimeOffset`, else its start in the manifest.
- **HLS** can change its init segment (`EXT-X-MAP`) with no `EXT-X-DISCONTINUITY`. When the new
  init segment needs a header of its own, unshackle merges the segments after the change as a
  separate block and joins the blocks with FFmpeg. A different sample description, timescale,
  track ID or `trex` defaults needs a header of its own, and so does a change between a clear and an
  encrypted init segment. The same init segment at another URL stays in the block, and so does one
  that differs only in its encryption boxes. A subtitle block that starts at such a change keeps its
  cue times. The FFmpeg join keeps the codec configuration of the first block only. When H.265
  blocks have other parameter sets, unshackle first remuxes each block with its parameter sets in
  band. Such a track that the Dolby Vision fixup or a hybrid takes as a raw H.265 stream first loses the
  parameter sets of its `hvcC` box, so the raw file keeps every frame of an open GOP. A
  video whose blocks share one init segment and one `EXT-X-KEY` needs no FFmpeg join when
  [`merge_segments`](../reference/configuration/download.md#merge_segments) merges it during the download. A
  video join keeps the Dolby Vision configuration box (`dvcC` or `dvvC`) of the first block. A
  join without re-encoding cannot repair an audio block with another codec configuration,
  so unshackle logs a warning for that track. When a block does not start at time 0, unshackle
  gives FFmpeg the length of each block from its fragment headers, so the blocks keep the timeline of the
  track with no gap between them. For MPEG-TS blocks, unshackle reads the start and the end of the
  video and the audio of each block with FFprobe. The audio starts before the video at a cut, so
  without that length each join adds about 0.07 s to both. A gap stays only where the video or the audio of a block
  is shorter than the other. Without FFprobe, unshackle joins the blocks as FFmpeg places them.
  FFmpeg exits 0 when it stops at a block and leaves out the rest, so unshackle also reads its error output. A
  block after the first that FFmpeg cannot open stops the track with `DOWNLOAD_ERROR`, and so does any failure of
  a join with the parameter sets in band. When FFmpeg stops inside a damaged block, unshackle joins the blocks as a
  binary copy and logs a warning. H.264 blocks with other parameter sets stop the track there, because a binary copy
  decodes them with the parameter sets of the first. Damage that FFmpeg reads past gives no warning.
- **Data that is not MP4** in the merged segments of a DASH, HLS or ISM track with an fMP4 init segment stops the
  track with `DOWNLOAD_ERROR`, for example an HTML error page with status 200. unshackle reads the top-level box
  headers of the merged file: before the decrypt for CENC, after it for AES-128 and for a DRM plugin with its own
  cipher. Zero bytes at the end of the file and a last `mdat` box that the server cut off give no error. Zero
  padding between two segments stops the track. Text subtitles get no check,
  and neither does a DASH or ISM track that a DRM plugin decrypts as one whole file with its own cipher.
- **DASH segments that are byte ranges of one file** can download as one file. The track stops with
  `DOWNLOAD_ERROR` when a `SegmentList` file has no byte of the last segment, or when a `SegmentBase` file is shorter
  than the size that the server gave with the init segment.
- **DASH** periods can each have their own content key. unshackle groups the adjacent periods
  that have the same init encryption and DRM into one key span. Before the first media segment,
  it licenses the KID of each key span once. After the download, it decrypts each key span with
  its own init segment and content keys, and joins the key spans in one file. A track with one
  key span takes the usual path. When an init segment names the all-zero KID, the ContentProtection of its own
  period gives the KID: the `default_KID`, else the PSSH. When the PSSH names several KIDs, the KID is the one KID
  that the pssh boxes of the init segment name. A period with no ContentProtection keeps the KIDs of the period
  before it. A period that unshackle cannot license, or that names no one KID for the all-zero KID, stops the
  download before the first media segment, with a message that names the period.
- **HLS** reads the media playlist at download time: the text that the FairPlay check of the selection fetched, when it
  is at most 60 seconds old and has the same URL and HTTP session, else a new fetch. It recovers `SUPPLEMENTAL-CODECS`
  from raw text (python-m3u8 drops it) to detect Dolby Vision composite streams, and uses
  the media-sequence-number IV for AES-128 keys that have no explicit IV. For an AES-128 track whose segments decrypt
  during the download, it fetches each content key before the first media segment, through the HTTP session of the
  track. The first content key goes alone, and the others go up to 8 at a time.
- **Segments** of each format: unshackle inflates a segment body that is one whole gzip member
  before the merge, up to a size limit. A CDN can send such a body with no `Content-Encoding`
  header. Any other body stays as it is, such as AES-128 ciphertext that starts with the gzip magic.
- **ISM** has no list of segments and no init segments: the parser synthesises segment URLs
  from the `<c>` fragment timeline, and rebuilds a `moov`/`ftyp` init box from `CodecPrivateData`
  (supported for AVC, HEVC, DV-over-HEVC, AAC, EC-3, and TTML). A track id covers the manifest
  URL, so a title you build from one ISM manifest per codec or range keeps every variant:
  `Tracks.add` does not read the tracks of the second manifest as duplicates of the first.

## DRM hooks

If a track carries DRM, the framework licenses and decrypts it, but it needs your
service to talk to the platform's licence server. unshackle recognises six DRM classes:

| DRM class | System | Licence flow |
|---|---|---|
| `Widevine` | Widevine | CDM challenge → licence server → content keys (`.wvd` device) |
| `PlayReady` | PlayReady | CDM challenge (WRM header) → licence server → content keys (`.prd` device) |
| `ClearKeyCENC` | W3C `org.w3.clearkey` or W3C common PSSH over CENC | JSON KID request → JWK set; no CDM |
| `ClearKey` | HLS AES-128 | content key fetched directly from a URI; no CDM, no challenge |
| `SampleAES` | HLS SAMPLE-AES on MPEG-TS or packed audio | a `ClearKey` whose content key comes from the URI of the tag, or from a DRM plugin; unshackle builds it from the key tag |
| `CustomDRM` | a system that a DRM plugin adds | `CustomDRM("<plugin id>", kids=..., data=...)`. For a plugin that holds its key, put the key in `data`. For a plugin that licenses locally, put only the data the plugin reads: unshackle licenses it at the licence step. For an HLS key tag that a plugin licenses, unshackle builds the `CustomDRM` itself (see [An EXT-X-KEY tag that a DRM plugin licenses](#an-ext-x-key-tag-that-a-drm-plugin-licenses)). For a plugin with a whole-file AES-CTR cipher, put the IV and the data the plugin reads: unshackle licenses it through `get_<plugin id>_license` at the licence step and decrypts it as a `ClearKeyCTR`. Any other plugin decrypts. Its README names the `data` it reads |
| `ClearKeyCTR` | AES-128-CTR over a whole file | the service gives the IV and licenses the content key at the licence step; no CDM, no licence server |

!!! warning "`ClearKey` vs `ClearKeyCENC`"
    Despite the shared prefix these are entirely different systems. `ClearKey` is HLS
    AES-128, decrypted in-process. `ClearKeyCENC` is the W3C EME JWK flow over MPEG-CENC,
    decrypted with the [`decryption`](../reference/configuration/drm.md#decryption) tool like Widevine.

### The service-side hooks

The framework supplies the CDM and the decryption backend. Your service gives the network
calls that must carry the CDM's challenge. Override the licence callbacks that your platform
needs: `get_widevine_service_certificate`, `get_widevine_license`, `get_playready_license` and
`get_clearkey_license`. Each one gets `challenge`, `title` and `track` as keyword arguments, and
returns the licence as the server gives it, without decoding it. The base `get_playready_license` calls
`get_widevine_license`, and the base `get_clearkey_license` returns `None`, so that the framework
POSTs the challenge to the manifest `Laurl`. The [Service API](../reference/api/service.md) gives the
signature and the return type of each callback.

A licence callback can also declare optional keyword arguments. `get_widevine_license` can ask for
`pssh` and `session_id`. `get_playready_license` can ask for `pssh_b64` and `session_id`.
`session_id` is the open CDM session. A callback gets only the arguments that its signature declares.
When a `--remote` client licenses with its own CDM, the callback on the server gets `pssh` or
`pssh_b64` for the header that the client licenses, but no `session_id`.

During a licence call for a track whose content key changes part-way, `track.drm` holds only the DRM
objects of the content key that the challenge is for, on a local run and on the server.

A callback that gets the content keys itself writes them on the DRM object of the system that the challenge is for,
and returns `b""`. A track can carry the DRM objects of two systems, so select the object by its type:

```python
drm = next(drm for drm in track.drm if isinstance(drm, Widevine))
drm.content_keys[kid] = key_hex  # kid is a UUID
return b""
```

unshackle then uses the written content keys on a local run, with a server CDM, and with the CDM of a `--remote`
client.

You do not open CDM sessions or operate the decryption backend yourself. The `Widevine`/`PlayReady`
classes drive the CDM handshake and call the decryption backend. Your callback is only the
"send this challenge, give me back the licence" step.

### An EXT-X-KEY tag that a DRM plugin licenses

A DRM plugin can name the `KEYFORMAT` values of the HLS `EXT-X-KEY` tags that it licenses. For a track with
such a tag, the service sets no DRM on the track. When unshackle downloads an fMP4 track, it builds a
`CustomDRM` of the plugin for each pair of key tag and init segment key ID, with the URI of the tag in
`data["uri"]`. It licenses that DRM after the run cache and the key vaults, as it licenses a Widevine or
PlayReady tag. The init segment (`EXT-X-MAP`) must name a real key ID in its `tenc` box, or the track stops with
one line. When the `tenc` key ID is all zeros and the playlist has exactly one key tag of the plugin, the `pssh`
boxes of the init segment name the key ID, as for [the FairPlay bridge](#the-fairplay-bridge-hook).
A `SAMPLE-AES` tag of an MPEG-TS or packed-audio track has no init segment: its `CustomDRM` gets a stand-in key ID
made from the URI of the tag, skips the key vaults and the run cache, and core decrypts the segments with the
content key. An export holds the content key under `x-unshackle` `stand_in_keys`, with the IV of its licence and
the key URI, and an import gives it to the track with a key tag of that URI.

When the playlist has two or more key tags of the plugin, an init segment with a placeholder key ID, such as all
zeros, gives each tag its own stand-in key ID. The merge then decrypts each span with the content key of its
tag, and two tags never share one key ID. A clear init segment takes no stand-in key ID. An init segment whose
`pssh` boxes name the key ID of an init segment under another tag of the plugin stops the track.

unshackle uses such a tag only when it can use no AES-128, Widevine or PlayReady tag of the same segments, or
when `track.drm_preference` names the plugin id. A preference that names a plugin also turns off the
[FairPlay bridge](#the-fairplay-bridge-hook) for that track. Over `--remote`, the server follows the same preference:
it licenses the tag of the plugin also when the master playlist gives the track a Widevine or PlayReady DRM.

A plugin can name the DRM type that such a track shows, for example `FairPlay`, in the content-key tree, the logs and
the REST track list, also over a label that a peer sends. That name changes no licence and no decryption. Before the
licence step, the REST track list shows the DRM of the manifest for the track, or none.

A plugin that licenses through the service sends its challenge to the service callback
`get_<plugin id>_license`. The callback gets `challenge`, `title` and `track` as keyword arguments and
returns the licence. A callback that declares `uri` in its signature also gets the URI of the `EXT-X-KEY` tag
that the DRM licenses. The README of the plugin names the form of the licence:

```python
def get_example_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes:
    r = self.session.post(self.config["endpoints"]["licence"], data=challenge)
    r.raise_for_status()
    return r.content
```

Such a plugin can also get a certificate from the service. The optional callback
`get_<plugin id>_service_certificate` gets `title` and `track` as keyword arguments and returns the
certificate as DER bytes or as base64 text. Without the callback, or when it returns `None`, the plugin uses its
own default. The plugin asks for it only during its licence, so a key from a key vault or the run cache sends no
request. The README of the plugin names the certificate that it needs:

```python
def get_example_service_certificate(self, *, title: Title_T, track: AnyTrack) -> bytes:
    r = self.session.get(self.config["endpoints"]["certificate"])
    r.raise_for_status()
    return r.content
```

Without the callback, `dl` leaves out of the selection each track that only such a tag licenses. It logs one
line for each title, for example
`Left out 1 FairPlay-only track: EXAMPLE has no FairPlay bridge hook or get_example_license`. The callback runs
only on the machine that runs the service. Over `--remote`, the server runs it in a server-CDM remote session and
sends the content keys to the client, so the client needs no plugin. When the service on the server has no
callback, the client leaves these tracks out. For a `SAMPLE-AES` tag of an MPEG-TS or packed-audio track, the server also
sends the IV that the licence gave (`data["iv"]` of the `CustomDRM`), and the client decrypts the segments with the
content key and that IV. `unshackle import` uses
the content keys of the export. A track that has no content key in the export, the run cache or the key vaults
stops with `Cannot license the <label> DRM of track <id> over --remote or an import`.

#### Native FairPlay in the EXAMPLE service

The EXAMPLE service shows native FairPlay through the private `fairplay` DRM plugin. FairPlay is opt-in:

- The service declares `PLUGIN_DRMS = ("fairplay",)`. The `dl --fairplay` flag of the plugin sets
  `self.plugin_drm` to `"fairplay"` before `__init__` runs, and `dl` loads no Widevine or PlayReady device at the
  start. With it, `get_tracks()` requests the HLS FairPlay asset. Without it, the service requests the DASH asset
  for Widevine or PlayReady. The service has no option of its own for FairPlay.
- A service whose every encrypted track carries the DRM of one plugin sets `SOLE_DRM` to the plugin id in place of
  `PLUGIN_DRMS`. Each run of it then licenses as with the flag of that plugin, so the user gives no flag.
- `get_tracks()` puts the certificate URL and the licence URL of the asset in `track.extra`, and sets
  `track.drm_preference = "fairplay"` on the FairPlay tracks.
- `get_fairplay_service_certificate` and `get_fairplay_license` read these URLs from `track.extra`.

The plugin is optional. Without it, `dl` leaves out each FairPlay-only track with one line.

### The FairPlay bridge hook

A FairPlay-only HLS track has two paths. In the first, a DRM plugin that licenses its EXT-X-KEY tag makes the
FairPlay challenge, and the licence callback of the service sends it (see
[An EXT-X-KEY tag that a DRM plugin licenses](#an-ext-x-key-tag-that-a-drm-plugin-licenses)). The bridge is the
second path: for a FairPlay-only HLS track, unshackle can
send a PlayReady or Widevine challenge for the KIDs of the init segments to the licence server of the
platform. This works only when that server issues the same content key to PlayReady or Widevine. The
bridge runs only for a service that defines `get_fairplay_bridge_license`. The base class does not
define it.

Use native FairPlay when the licence server of the platform accepts an SPC. Use the bridge only when that server
issues the content key of the FairPlay track to PlayReady or Widevine.

```python
def get_fairplay_bridge_license(
    self, *, challenge: bytes, title: Title_T, track: AnyTrack, drm_system: str
) -> bytes | str:
    """The licence server of this platform issues the content keys of its FairPlay-only tracks to PlayReady."""
    licence = self.get_playready_license if drm_system == "playready" else self.get_widevine_license
    return licence(challenge=challenge, title=title, track=track)
```

- `drm_system` is `"playready"` or `"widevine"`. The hook must accept it.
- The hook can also declare the optional arguments of the licence callback of that system (see
  [The service-side hooks](#the-service-side-hooks)). It gets only the arguments that it declares.
- The key IDs are on the DRM object of the track (`track.drm[0].kids`) when the hook runs. A service that
  needs its own request shape builds the request in the hook.
- The hook gets only the challenges of FairPlay-only tracks. The challenge of every other track goes to
  `get_playready_license` or `get_widevine_license`.

The DRM system of the challenge is the `drm_preference` of the track, else the system of the configured
CDM. For a licence server that issues the content key to one system only, set `drm_preference` on the
FairPlay-only tracks in `get_tracks()`:

```python
for track in tracks.videos + tracks.audio:
    if not track.drm:
        track.drm_preference = "playready"
```

The init segment (`EXT-X-MAP`) of the track must name a real key ID in its `tenc` box. When the `tenc`
key ID is all zeros and the playlist has one key URI, the `pssh` boxes of the init segment can name it.
unshackle never reads a key ID from the `skd://` URI.

Without the hook, `dl` leaves each FairPlay-only track out of the selection and takes the next best
track that licenses. It logs one line for each title:
`Left out 2 FairPlay-only tracks: EXAMPLE has no FairPlay bridge hook`. With the hook, `dl` still leaves
out FairPlay-only DASH tracks, because the bridge works for HLS only.

A licence server that does not issue the content key refuses the challenge, and can flag the device. Test
the route with a licence-only run (`--cdm-only --skip-dl`) before a service relies on it.

### A playlist whose key tag unshackle cannot license

A service that must choose the DRM system itself, or one that knows the key ID, puts the DRM object
on the track and needs no [FairPlay bridge hook](#the-fairplay-bridge-hook):

1. Read the key ID from the init segment of the encrypted segments. `HLS.get_track_kid_from_init` returns it
   for the track, a reader of init segments (`HLS.init_reader(playlist, session)`) and that init segment.
2. Put a DRM object that names the key ID on the track: `drm_stub` from `unshackle.core.drm.cenc`
   with `"playready"` or `"widevine"` and a list of key ID hex strings. When only one of the two systems issues the
   content key, also set `track.drm_preference` to it.
3. Let your licence callback send the challenge to the server that issues that key.

`drm_stub` builds the header from the key ID alone, so this works with a licence server that goes
by the key ID, not with one that checks a header a packager signed. When every `EXT-X-KEY` of the
playlist names a key system that unshackle cannot license, unshackle ignores those tags and licenses
and decrypts the track with its DRM object, for one content key per track. Any other track that has
only such tags stops with `None of the key systems are supported` before it downloads a segment.

### How unshackle chooses a CDM and finds keys

The CDM choice comes from config: the `cdm` map resolves a service tag (and optionally the
track quality or DRM type) to a device name, which `load_cdm` instantiates as a local
`.wvd`/`.prd` or a remote CDM. Before ever requesting a licence, the framework tries an
in-process cache of content keys and the configured **key vaults**. The CDM makes a challenge only
for an unresolved KID, and the framework writes newly licensed keys back to
every vault. This is why the same content key is rarely re-licensed twice. Users configure
all of this in [DRM and CDM](../guide/drm-and-cdm.md) and
[Key vaults](../guide/vaults.md). The [DRM API reference](../reference/api/drm.md) gives
the API surface.

### Dolby Vision and hybrid

Two DV mechanisms sit on top of the track model. **DV fixup** re-exposes DV signalling on
HLS and DASH streams that carry a valid DV RPU but advertise plain HEVC, with DV only in the
supplemental codecs (`dv_compatible_bitstream`). `--list` shows such a track as `HDR10+DV` or `HDR10P+DV`.
A service sets `hdr10_base` on a DV track that has an HDR10 base layer (DV profile 8.1), and `--list` shows it as `DV+HDR10`.
The HLS and DASH parsers set `stereo` on a stereoscopic 3D (MV-HEVC) track: an HLS `REQ-VIDEO-LAYOUT` that names `CH-STEREO`, or a DV profile 20 codec. `--list` shows it as `3D`.
**Hybrid** processing (`Video.Range.HYBRID`) selects an HDR10(+) or PQ HDR Vivid base and a DV donor,
extracts the RPU with `dovi_tool`, and injects it onto the base layer, to make a single
track that carries both the base metadata and the DV RPU. Both are automatic once the
pipeline selects the right tracks. A service only needs to give accurate ranges.

unshackle puts the RPU straight into the samples of a base that is a fragmented MP4, and that file
keeps the timestamps of the base. For any other base, FFmpeg writes a raw H.265 file, and
`dovi_tool` injects the RPU into it.

For a track with an HDR10 or HDR10+ base, unshackle adds a Dolby Vision configuration box (`dvvC`,
profile 8.1) to an init segment that has no such box before it writes the track file. The box takes
its level from the picture size and the frame rate. The longer init segment moves the media, so
unshackle first reads the head of the first segment, with one request for each init segment, to see
that the sample offsets start at the `moof` box. Before the mux, unshackle looks for an RPU in the
first frame of the file. When the file has the box and the RPU, mkvmerge takes the MP4 as it is, with its
timestamps. When the box is there and the RPU is not, unshackle changes the box to a `free` box, so
the box never names Dolby Vision for a file without it.

In each other case, the fixup replaces the track file with a raw HEVC file, from which mkvmerge
finds the RPU. This is so for a file with no RPU in its first frame, for an init segment with more
than one sample entry (for example one for a clear lead), and for these tracks when the server
sends no box:

- A track with another base, such as HLG, or with no frame rate in its manifest
- A DASH track that downloads in one pass, because that file keeps the bytes of the server
- A track whose sample offsets start at the start of the file (a base data offset in the `tfhd` box)
- A track whose first `moof` box unshackle cannot read, such as one with HLS AES-128 encryption

A raw HEVC file has no duration and FFmpeg cannot seek in it. When a hybrid base also gets the
fixup, the pipeline keeps the container file of that track until its hybrid step is complete, and
the hybrid step reads the container file.

## Request and HTTP session objects

Everything a service does over the network flows through objects the base constructor
prepared, all derived from the Click context (`ctx`) that `dl` passes in.

- **`self.config`**: a plain dict. unshackle loads the service's own `config.yaml`, then merges
  the user's `services.<TAG>` block from `unshackle.yaml` over it. Nested keys merge one by one,
  the user's value wins, and a list in the user's block replaces the whole list. Use it for
  per-service settings like base URLs, an API key, or a `title_map`. See
  [Services & authentication](../reference/configuration/services.md) for the override keys.
- **`self.session`**: a `requests.Session` with `config.headers` applied, a retry policy
  (`total=5`, backoff, retry on 429, 500, 502, 503 and 504), and any resolved proxy already mounted. Pass this
  HTTP session into the manifest parsers and DRM calls so headers, cookies, and proxies flow
  everywhere. To impersonate a browser TLS fingerprint, override `get_session()` to return a
  `WreqSession` from `session()` in `unshackle.core.session`, which the `network` config key configures.
- **`self.side_session(browser, **kwargs)`**: a second `WreqSession` for another client identity,
  with the proxy and the response hooks of `self.session`. It takes no headers or cookies of `self.session`,
  but it sends the `headers` of the config.
- **`self.credential`**: the active `Credential` (`username:password[:extra]`), populated
  by `authenticate`. unshackle uses its `sha1` as the account hash for cache keys. A login
  with cookies only uses a hash of the path of its cookie file.
- **`self.cache`**: a generic `Cacher`: JSON key/value storage under the service's cache
  dir, with CRC32 integrity checks, versioning, and optional expiry (auto-derived from a
  JWT `exp` claim when present). Good for auth tokens and API responses.
- **`self.title_cache`**: a `TitleCacher` that wraps `get_titles` results, keyed by title
  ID, region, and account hash. It serves fresh data within `title_cache_time`, falls back
  to stale data within `title_cache_max_retention` when an API call fails, and `--no-cache`
  bypasses it. A damaged or unwritable cache file gives a one-line warning, and the run
  continues with the titles that it fetches. If you put the cookies of a different account into the same cookie file, use
  `--reset-cache` once.

[Creating a Service](creating-a-service.md#minimal-service-skeleton) gives a complete minimal service.

## Where to go next

- **[Creating a Service](creating-a-service.md)**: a guided walkthrough that builds on this model.
- **[Service API](../reference/api/service.md)**: exact signatures for the `Service` base class.
- **[Titles API](../reference/api/titles.md)** and **[Tracks API](../reference/api/tracks.md)**: the full object reference.
- **[DRM API](../reference/api/drm.md)**: the DRM and CDM classes in detail.
- **[Downloading](../guide/downloading.md)**: how the flags a user passes map onto track selection.
