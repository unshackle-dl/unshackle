# Subtitles

Subtitles are first-class tracks in unshackle. When you download a title, unshackle
parses the subtitle tracks from the manifest alongside video and audio. It downloads
them, cleans them up, and optionally converts them to the format you want. It then muxes
them into the final Matroska file, or writes them out as sidecar files next to it. The
sections below cover the supported formats, how unshackle normalises tracks after
download, how to select and filter subtitles, and every subtitle-related configuration
option.

A handful of `dl` flags and a small `subtitle` block in your
[configuration file](../getting-started/configuration-file.md) control most of this. See
[Downloading](downloading.md) for how subtitle flags fit into a full download command.

## Supported formats

unshackle understands the following subtitle codecs. The **Format** column is the value
shown in track listings. The **Extension** column is the file extension used on disk.

| Codec (internal name) | Format | Extension | Notes |
| --- | --- | --- | --- |
| `SubRip` | SRT | `srt` | SubRip, the most widely compatible plain-text format |
| `SubStationAlpha` | SSA | `ssa` | SubStation Alpha (styled) |
| `SubStationAlphav4` | ASS | `ass` | Advanced SubStation Alpha (styled) |
| `TimedTextMarkupLang` | TTML | `ttml` | Timed Text Markup Language (IMSC/DFXP) |
| `WebVTT` | VTT | `vtt` | WebVTT |
| `SAMI` | SMI | `smi` | Synchronized Accessible Media Interchange |
| `MicroDVD` | SUB | `sub` | MicroDVD |
| `MPL2` | MPL2 | `mpl2` | MPL2 |
| `TMP` | TMP | `tmp` | TMP |
| `SCC` | SCC | `scc` | Scenarist Closed Captions (CEA-608), read only |
| `fTTML` | STPP | `stpp` | MPEG-DASH box-encapsulated TTML (IMSC1) |
| `fVTT` | WVTT | `wvtt` | MPEG-DASH box-encapsulated WebVTT |

!!! note "The two boxed formats convert automatically"
    `fTTML` (STPP) and `fVTT` (WVTT) are the fragmented, MP4-box-encapsulated forms that
    DASH and HLS deliver. You never keep these as-is: right after download they are
    unwrapped into their plain counterparts (`fTTML` becomes TTML and `fVTT` becomes
    WebVTT), so you always end up with an editable text subtitle. For a DASH track, the
    unwrap also subtracts the manifest's `presentationTimeOffset` from the cue times, so the
    subtitles stay in sync with the video. For an ISM track whose cues count from the start of
    each fragment, the unwrap moves every cue onto the timeline of the track. Note that this is a
    one-way, source-only relationship: you can convert *from* these boxed formats, but no
    backend can write them as an output target, so they can never be a conversion
    destination.

## What happens to a subtitle after download

A subtitle download does more than save a file. Once the bytes are on disk, unshackle runs
format-appropriate clean-up to make a single, valid file:

- **Encoding**: unshackle forces non-boxed subtitles to UTF-8, and unescapes stray
  `&lrm;` / `&rlm;` bidirectional entities. In an HLS track, it does this for each segment, after
  the decryption.
- **Segment merging**: when a WebVTT or boxed subtitle arrives as many DASH/HLS
  segments, unshackle merges the segments back into one continuous document with
  correct timing. A cue that a segment boundary cuts in two comes out as one cue.
- **WebVTT sanitisation**: merged WebVTT runs through a repair pipeline that clamps
  negative timestamps to `00:00:00.000`, removes stray cue identifiers (like `Q0`, `Q1`)
  that confuse downstream parsers, and merges multi-line cues that a service split into
  separate overlapping cues. By default unshackle keeps the original styling and layout
  (see [`preserve_formatting`](../reference/configuration/download.md#subtitle)).
- **Cue markup normalisation**: unshackle removes the WebVTT-only parts of a cue
  payload, so no player draws them as dialogue. See
  [Cue markup](#cue-markup-and-html-entities).
- **TTML for muxing**: Matroska cannot carry TTML. If you do not request a specific
  output format, unshackle automatically converts any plain TTML track to WebVTT before
  muxing (the closest lossless equivalent). Boxed `fTTML` is likewise unwrapped to TTML
  first.
- **TTML timing**: when unshackle reads a TTML file itself, it reads tick and frame times
  with the `ttp:tickRate`, `ttp:frameRate`, `ttp:frameRateMultiplier` and
  `ttp:subFrameRate` of the document, and adds the `begin` of the `body` and `div` that
  hold a cue. Each cue of a boxed WebVTT sample gets the time of that sample.
- **SCC for muxing**: Matroska cannot carry SCC, and no later step can read it. Before
  muxing, unshackle converts an SCC track straight to the `--sub-format` you request
  when that is SRT, WebVTT or TTML, and to SRT in all other cases (no `--sub-format`,
  `original`, or another format, which unshackle then makes from the SRT). Choose
  `--sub-format vtt` to keep the caption rows: WebVTT keeps a top-of-screen caption at
  the top, SRT does not. unshackle reads only the CC1 channel. An SCC file with no CC1
  captions gives an empty track and a warning.

You normally do not need to think about any of this. It gives a clean file.

## Selecting and filtering subtitles

Subtitle selection happens through `dl` flags. The most important is language selection.
The [language and subtitle flags](cli-reference.md#language-subtitles) give the meaning and
default of each one. `--subs-only`, `--no-subs` and `--skip-subtitle-errors` are with the
[track-type flags](cli-reference.md#track-type-inclusion-exclusion).

### Choosing languages

By default (`--s-lang all`) unshackle keeps every subtitle language the service offers.
To narrow it down, pass a comma-separated list of language tags:

```shell title="English and Spanish subtitles only"
unshackle dl --s-lang en,es EXAMPLE 81234567
```

A tag without a region selects the variant it means, such as `en-US` for `en`, and every
regional form only when the title has no such variant. A tag with a region matches only
that variant:

```shell title="Only Latin-American Spanish, no other Spanish variants"
unshackle dl --s-lang es-419 EXAMPLE 'https://www.example.com/...'
```

If a requested language is missing, unshackle continues with the languages it found and
tells you which ones it dropped. To stop the title instead, use `--require-subs`. See
[exact vs fuzzy matching](downloading.md#exact-vs-fuzzy-matching) for the full rules.

### Requiring languages before downloading

`--require-subs` is a gate rather than a filter. If any language you name is missing, the
title fails, even under `--best-available`. It does not select tracks: `--s-lang` still
decides what to keep. This is useful for batch jobs where you want a title without your
must-have language to fail loudly, and not to silently give a partial result.

```shell title="Fail unless both English and French subs exist, then grab everything"
unshackle dl --require-subs en,fr EXAMPLE B0ABCDEFGH
```

### Forced subtitles

Forced tracks carry only the important on-screen signs and foreign-dialogue lines meant
to display even when you watch in your own language. They are **excluded by
default**. Add `-fs` / `--forced-subs` to include them:

```shell title="Include forced tracks alongside full subtitles"
unshackle dl --s-lang en --forced-subs EXAMPLE 81234567
```

`-fs` keeps forced tracks in every selected language. If you only want forced tracks
in certain languages, use `-fsl` / `--forced-s-lang` instead. It implies `-fs`, so
you do not need both:

```shell title="All full subtitles, but only the English forced track"
unshackle dl --s-lang all --forced-s-lang en EXAMPLE 81234567
```

If you pass both flags, `-fsl` wins and keeps only forced tracks in its languages.
It also understands `orig` (the title's original language) and `all` (every forced
track, same as plain `-fs`).

To download the forced tracks and no other subtitle, use `-fso` / `--forced-subs-only`.
It implies `-fs`, and `--s-lang` and `-fsl` still select the languages:

```shell title="Only the English forced track"
unshackle dl --s-lang en --forced-subs-only EXAMPLE 81234567
```

`-fso` does not drop video or audio. Add `-S` for a subtitle-only download. A title with
no forced track in the selected languages downloads without subtitles, with a warning. With `-S`,
that title has no track left, so unshackle skips it. To fail a title that has no forced track in a
language, add `--require-subs` with that language: under `-fso` it counts only forced tracks.

```shell title="Forced subtitles where an episode has them, no other subtitles"
# a season where only some episodes have a forced track
unshackle dl -fso -sl en -w S01 EXAMPLE 81234567
```

```shell title="Fail each episode that has no English forced track"
unshackle dl -fso -sl en --require-subs en -w S01 EXAMPLE 81234567
```

## Track types: forced, SDH, and CC

Every subtitle track carries flags describing what kind of captions it holds. These
flags drive selection, sort order, output filenames, and the Matroska track flags.

- **Forced**: only signs and foreign dialogue, meant to play when the audio language
  matches. Off by default. Enable it with `--forced-subs`. To choose which type gets the
  default flag in the file, set
  [`muxing.default_subtitle_type`](../reference/configuration/download.md#muxing).
- **SDH** (Subtitles for the Deaf and Hard-of-Hearing, also called HOH): a full
  transcript that includes both dialogue and non-speech sound cues.
- **CC** (Closed Captions): captions originating from an EIA-608/708 broadcast stream,
  often uppercase with `>>>` speaker markers and sound cues.

!!! note "SDH and CC are treated together for sorting and stripping"
    unshackle orders subtitles from fewest to most captions: **Forced → Normal → SDH/CC**.
    For hearing-impaired handling, unshackle groups SDH and CC tracks as the "most
    captions" variant. Both get the Matroska hearing-impaired flag, and a sidecar or
    `--no-mux` file of either has `.sdh` in its name.

    By default this type order is the primary sort, so all forced tracks come first, then
    all normal tracks, then all SDH/CC tracks, each block sorted by language. To keep each
    language next to its own variants instead, set
    [`subtitle.group_by`](../reference/configuration/download.md#subtitle) to `language`. Use
    [`subtitle.type_priority`](../reference/configuration/download.md#subtitle) to change the
    Forced → Normal → SDH/CC order itself.

A single track cannot be both CC and SDH, and a forced track cannot also carry the CC or
SDH flag. unshackle rejects these combinations as invalid.

### Closed captions embedded in video

Some services do not ship subtitles as separate tracks but instead embed EIA-608/708
captions inside the video track. After unshackle downloads and decrypts a video track,
it probes the track for these captions and, when it finds them, extracts them into a SubRip
(`SRT`) subtitle flagged as CC. This runs automatically unless you disabled subtitles
(`--no-subs`) or video (`--no-video` / `--video-only` semantics), and it requires the
CCExtractor tool on your `PATH`.

## Automatic SDH stripping

When a language has an SDH or CC track but **no** plain (non-SDH, non-forced) track, unshackle
can make a clean non-SDH version for you by stripping the hearing-impaired cues:
sound effects, speaker labels, music notes, and similar. This is on by default and
controlled by the [`strip_sdh`](../reference/configuration/download.md#subtitle) config key.

The check uses the same [matching rules](downloading.md#exact-vs-fuzzy-matching) as
`--s-lang`. A plain track covers an SDH track only when it is the same variant: `en` and
`en-US` cover each other, but a plain `en-GB` track does not stop a stripped `en` or `en-US`
copy. When unshackle creates a stripped
copy, it keeps the original SDH or CC track as well, so you end up with both. unshackle strips
the copy after the download, so the muxed track, a sidecar file and a `--no-mux` file all get
the stripped text. A sidecar with `sidecar_format: original` keeps the source text.

To get only plain subtitles, set `strip_sdh: replace`. Then the file has no SDH or CC track:

- When a language has a plain track, unshackle removes the SDH and CC tracks of that language.
- When a language has no plain track, unshackle keeps one SDH or CC track as a plain track. It
  strips the hearing-impaired cues after the download, so the muxed track, a sidecar file and a
  `--no-mux` file all get the stripped text. A sidecar with `sidecar_format: original` is the
  exception: it keeps the source text.
- Forced tracks stay as they are.
- Closed captions that unshackle extracts from the video are left out when the language already
  has a subtitle track that is not forced. Otherwise unshackle adds them as a plain track and
  strips them.

With `true`, closed captions that unshackle extracts from the video also get a stripped copy
when the language has no plain track.
The `--list` output shows the tracks after this step.

When the strip of a track fails, unshackle leaves that track out of the output and logs a warning
with the track ID.

An `--export` file holds each SDH or CC track as the service gives it, and no stripped copy.
`unshackle import` makes the stripped tracks again from its own `strip_sdh` value.

The [`sdh_method`](../reference/configuration/download.md#sdh-engines) config key selects the stripping engine
itself. Every engine removes sound effects, speaker labels and font tags. The engines differ
on lyric lines and on the formats that they read.

Pick `filter-subs` when you want lyrics gone as well. Keep `auto` or install SubtitleEdit when
you want to read along with the songs. For CC tracks, which are often all caps, keep `auto` or
install SubtitleEdit: `filter-subs` reads all-caps text before a colon as a speaker label and
removes it, so `MEET ME AT 10:00` becomes `00`.

Japanese and Chinese SDH tracks mark sound effects and speaker labels with full-width brackets,
such as `（雷鳴）`. No engine reads them, so unshackle removes them first, for each engine, and keeps
the ruby readings of a Japanese track. Read
[Full-width brackets](../reference/configuration/download.md#full-width-brackets).

!!! note "Why `convert_before_strip` exists"
    `subby` and `filter-subs` read only SRT. Under `subby`, and under `auto` without SubtitleEdit,
    unshackle converts a track that is not SRT to SRT and strips it with `subby`. `filter-subs`
    runs only when `subby` fails. This is the reason for
    [`convert_before_strip`](../reference/configuration/download.md#subtitle): both engines
    need the subtitle converted to SRT first, or the hearing-impaired cues stay in the file.

## Converting subtitle formats

By default unshackle keeps each subtitle in its downloaded format (only auto-converting
TTML to WebVTT for muxing, as noted above). To force a specific output format, use
`--sub-format`:

```shell title="Convert every subtitle to SRT"
unshackle dl --s-lang en,es --sub-format srt EXAMPLE 81234567
```

`--sub-format` accepts the common format names and aliases, including `srt`, `vtt`,
`ssa`, `ass`, and `ttml`. Pass `original` to explicitly keep the source format and skip
all conversion:

```shell title="Keep whatever the service delivered"
unshackle dl --sub-format original EXAMPLE 'https://www.example.com/...'
```

Conversion only runs when the source format differs from the target, so
`--sub-format srt` on a track that is already SRT is a no-op. The conversion starts when the last
subtitle of the title has downloaded, while the video and audio still download. A failed conversion
stops the run after the download.

SubtitleEdit 5 converts the subtitles of one format in one process during the download, or when a title
has more than eight of them. In other cases, unshackle starts up to eight SubtitleEdit processes at a
time, or one for each CPU core on a machine with fewer than eight. The other converters take turns.

When unshackle converts SSA/ASS to a format that is not SSA/ASS, it writes the cues in
start-time order. SSA/ASS files often list layered sign events out of time order. The
SSA/ASS source file keeps its order, because the order of events on one layer sets the
order in which they are drawn.

!!! warning "Down-converting styled subtitles is lossy"
    Converting styled SSA/ASS subtitles to SRT throws away positioning, colours, and
    italics. unshackle never does this automatically. It only happens when you
    explicitly ask for it with `--sub-format`. If you want to preserve styling, convert
    to a format that supports it (or keep `original`).

    Note that this automatic protection guards **only the default muxed track**: there
    unshackle skips the conversion and keeps the styled original. It does **not** cover sidecars.
    A `sidecar_format: srt` will still lossily flatten styled subtitles, dropping
    positioning, colours, and styling, and a per-download `--sub-format srt` forces the
    muxed track to convert as well. To keep raw styled sidecars, set
    [`sidecar_format: original`](../reference/configuration/download.md#subtitle).

### How the conversion backend is chosen

Under the hood unshackle picks the highest-fidelity converter that supports the
source→target pair. Which converter runs depends on the formats and on the
[`conversion_method`](../reference/configuration/download.md#conversion-backends) config key.

#### What each backend preserves

The table below comes from round-tripping a subtitle that carries italics, bold,
underline, positioning, and colour through every backend. Each cell shows the
styling that survives. `—` means that the backend cannot convert that pair.

| Conversion | `subtitleedit` | `pysubs2` | `subby` | `pycaption` |
| --- | --- | --- | --- | --- |
| WebVTT → SRT | italic, bold, underline, position | italic, underline | italic, position | *(strips all)* |
| WebVTT → ASS | italic, bold, underline, position | italic, bold, underline | italic, bold, underline, position (1) | — |
| WebVTT → TTML | italic, bold, underline, position | italic, bold, underline | position | *(strips all)* |
| ASS/SSA → SRT | all (+ colour) | italic, underline | — | — |
| ASS/SSA → TTML | position only | italic, bold, underline | — | — |
| ASS/SSA → VTT | position only | italic, underline | — | — |
| TTML → SRT | italic, bold, underline | *(strips all)* | italic, position (2) | *(strips all)* |
| TTML → WebVTT | italic, bold, underline | *(strips all)* | — | italic, bold, underline, position |
| TTML → ASS | italic, bold, underline | *(strips all)* | italic, bold, underline, position (2) | — |

(1) `subby` writes SRT, then `pysubs2` writes ASS. (2) `pycaption` writes WebVTT first.

Reading the table:

- **Keep the original**: leaving `--sub-format` unset (or set to `original`) does not
  round-trip the file, so every style survives. TTML and SCC are the exceptions, as noted
  above. Only convert when your player cannot
  read the source format.
- **`subtitleedit`** (SubtitleEdit / `seconv`): the best choice for anything → SRT. It
  is the only backend that carries colour, and it embeds `{\an8}` tags to preserve
  positioning. When writing TTML or WebVTT from ASS it flattens inline styling to plain
  text and keeps only positioning, so avoid it there. After WebVTT → SSA/ASS, unshackle
  puts every cue on layer 0, so that overlapping cues do not draw over each other.
- **`pysubs2`**: keeps inline italic/underline on every pair, and bold except when
  writing SRT or WebVTT. It never carries positioning or colour. SSA/ASS is its native
  model, which makes it the best pick for SSA↔ASS.
- **`subby`**: reads only WebVTT/SAMI (never ASS), and it is best for → SRT, where
  it uniquely converts WebVTT cue settings into `{\an8}` positioning. Its
  `CommonIssuesFixer` may also drop near-duplicate cues.
- **`pycaption`**: removes all styling from WebVTT and SRT input. From TTML it keeps
  italic, bold, underline and the region position in WebVTT output. It also reads TTML tick and frame
  times and the cues of every `div`, which `pysubs2` does not.

WebVTT and TTML → SSA/ASS go through SRT: `subby` writes the SRT with `{\an8}` on each top
cue, then `pysubs2` writes SSA/ASS from it. TTML → SRT takes the same route and stops at the
SRT. TTML goes to WebVTT with `pycaption` first. `pysubs2` alone moves a WebVTT top cue to the
bottom and drops TTML italics. A WebVTT download writes ruby text as `base(reading)`, as `subby` does.

!!! tip "What `auto` picks"
    `auto` prefers `subtitleedit` first when you install it. Without it, `auto` picks
    the route through SRT for WebVTT or TTML → SSA/ASS and for TTML → SRT, `pycaption` for
    TTML → WebVTT, `subby` for other → SRT and `pysubs2` otherwise. The one exception comes from the table above:
    for ASS/SSA → TTML or WebVTT it picks `pysubs2` even when SubtitleEdit is
    installed, since SubtitleEdit flattens inline styling on those pairs.
    Install [SubtitleEdit / `seconv`](#subtitle-configuration) if you need colour or the
    highest → SRT fidelity.

### Cue markup and HTML entities

Styling is not the only thing a conversion has to handle. WebVTT carries markup that no
other format understands, and a player that does not know a tag draws it as dialogue.
unshackle removes that markup before any backend runs, so the result is the same for
every `conversion_method`:

| WebVTT markup | Result |
| --- | --- |
| `<c.bg_transparent>text</c>` | Tags removed, text kept. A class only selects a CSS `::cue` rule that no player ever receives, so it carries no styling. |
| `<i.loud>`, `<b.x>`, `<u.y>` | Class list removed, the styling tag kept. |
| `<v Bob>`, `<lang ja>`, `<ruby>`, `<rt>` | Tags removed, text kept. |
| `<00:00:02.000>` | Removed. These are karaoke timings that no subtitle player renders. |
| `&amp;`, `&nbsp;`, `&#39;` | Decoded to real characters for SRT, SSA, and ASS output. Kept escaped for WebVTT and TTML, which need them. |

!!! warning "A class list breaks more than you expect"
    FFmpeg reads SubRip markup as a tag only while the tag name stays inside
    `[0-9a-zA-Z_/]`. The dot in `<i.loud>` fails that test, so FFmpeg prints the opening
    tag on screen and then closes an italic run that never opened. The FFmpeg WebVTT
    reader matches `i`, `b`, and `u` exactly, so there the same class silently loses the
    styling. mpv, VLC, Plex, and Jellyfin all use one of those two readers.

!!! note "Config wins over a service's preference"
    A service may set a `preferred_conversion_method` on its own tracks (for example when
    it ships subtitles that a particular backend handles best). An explicit
    `conversion_method` in `unshackle.yaml` always overrides that per-track preference, so
    your config takes precedence. This only matters when a service ships a non-default
    preference. Leave `conversion_method` at `auto` to let the service's hint stand.

## Muxed vs. sidecar output

By default unshackle muxes subtitles **into** the final `.mkv`. You can instead (or
additionally) write them as separate sidecar files next to the video, controlled by the
[`output_mode`](../reference/configuration/download.md#subtitle) config key:

=== "mux (default)"

    ```yaml title="unshackle.yaml"
    subtitle:
      output_mode: mux
    ```

    unshackle embeds the subtitles in the Matroska file. It writes nothing separately.

=== "sidecar"

    ```yaml title="unshackle.yaml"
    subtitle:
      output_mode: sidecar
      sidecar_format: srt
    ```

    unshackle writes the subtitles as standalone files and does **not** mux them into
    the video (when there is a video or audio track to sit beside).

=== "both"

    ```yaml title="unshackle.yaml"
    subtitle:
      output_mode: both
      sidecar_format: srt
    ```

    unshackle muxes the subtitles into the video **and** writes them as sidecar files.

unshackle names sidecar files after the output file, with the language and flags encoded
in the name, so players and media managers can match them automatically:

```text
Show.S01E01.1080p.WEB.en.srt
Show.S01E01.1080p.WEB.en.forced.srt
Show.S01E01.1080p.WEB.en.sdh.srt
```

The pattern is `{base}[.N].{language}[.forced][.sdh].{extension}`. The
[`sidecar_format`](../reference/configuration/download.md#subtitle) config key sets the sidecar file format. Use
a format name like `srt` or `vtt`, or `original` to keep each subtitle in its downloaded
format.

The language is the language subtag alone: `en-US` and `en-GB` both give `en`, and `es-ES`
gives `es`. Jellyfin reads a region tag such as `en-US` as no language. A region or script tag
stays only where it changes the language and Jellyfin reads it: `pt-BR`, `es-419`, `es-MX`, `fr-CA`,
`zh-Hans`, `zh-Hant`, `zh-CN`, `zh-TW` and `zh-HK`. The Matroska language tag of a muxed
track does not change.

When two subtitles get the same name, the second file gets the number 2 before the language,
the third gets 3, and so on. The first subtitle in the track order keeps the plain name:

```text
Show.S01E01.1080p.WEB.en.srt
Show.S01E01.1080p.WEB.2.en.srt
```

When one title gives more than one output file, each file gets its own copy of the sidecar files,
named after it. This also applies when two output files differ only in the audio codec or the
[number](output-and-naming.md) that unshackle adds to the name:

```text
Show.S01E01.WEB.mkv
Show.S01E01.WEB.en.srt
Show.S01E01.WEB.FLAC.mkv
Show.S01E01.WEB.FLAC.en.srt
```

Jellyfin and Kodi compare only the start of the name, so they also list the second sidecar file for
`Show.S01E01.WEB.mkv`. To prevent this, put the audio codec or the quality in the
[output template](output-and-naming.md).

!!! note "Kodi and region tags"
    Kodi splits a sidecar name at each `.`, `-` and space, and reads the language from the
    end. It reads `pt-BR` as Breton, `fr-CA` as Catalan and `zh-TW` as Twi.

## Custom font and style

Services mostly deliver WebVTT, which players draw in their own plain font. To use a font
of your choice, unshackle converts the subtitles to ASS and gives them one style:

```shell title="Convert to ASS in a custom font"
unshackle dl --sub-font "Noto Sans" EXAMPLE 81234567
```

`--sub-font` sets only the font name. The rest of the look comes from
[`subtitle.ass_style`](../reference/configuration/download.md#subtitle), a mapping of style fields. A field takes its
[pysubs2 name](https://pysubs2.readthedocs.io/en/latest/api-reference.html#ssastyle-style-of-subtitles)
(`primarycolor`) or its ASS name (`PrimaryColour`). Give sizes and margins for a 1080-line
picture. unshackle writes a 1080-line canvas in the shape of the video, and the player scales
it to the screen, so the text has the same size on a 720p, 1080p or 2160p video.

```yaml title="unshackle.yaml"
subtitle:
  ass_style:
    fontname: Noto Sans
    fontsize: 72
    primarycolor: "&H00FFFFFF"
    marginv: 60
```

The fields you leave out keep these defaults: `fontname: Arial`, `fontsize: 72`, `bold: true`,
`outline: 3.6`, `shadow: 1.5`, `backcolor: "&HA0000000"`, `marginl: 100`, `marginr: 100` and
`marginv: 60`. Write colours as `&HAABBGGRR` strings in quotes: in YAML, an unquoted `&` starts
an anchor, and an unquoted number is not read as a colour.

- A style makes ASS the output format when you set no `--sub-format`. With `--sub-format ass`
  or `ssa` the style applies too. With another format, unshackle does not use the style.
  A `--sub-font` that you type overrides a `sub_format` from the configuration file, and stops
  the download with an error when you also type another `--sub-format`. A `sub_font` from the
  configuration file is ignored when the format is not ASS.
- The style applies only to subtitles that unshackle converts into ASS. A subtitle that is
  already SSA/ASS keeps its own styles, positions and canvas, and so does its SDH-stripped copy.
- The SDH-stripped copy of a converted track keeps the style.
- unshackle checks the style before it downloads. An unknown field or a value that does not
  fit its field stops the download with an error.
- With `output_mode: sidecar` and a `sidecar_format` other than `ass`, the sidecar files do
  not use the style.
- Closed captions that unshackle extracts from the video stay SRT.

!!! note "Player settings"
    A player draws an ASS subtitle with its own style, so player options for text subtitles,
    such as the mpv options `sub-font` and `sub-font-size`, do not apply. The text size
    follows the height of the video, so on a wide video such as 1920x800 the text is smaller
    than on a 1920x1080 video.

The font must be on your system or in [`directories.fonts`](../reference/configuration/directories.md),
in a folder with the family name, for example `fonts/Noto Sans/NotoSans-Regular.ttf`. unshackle
attaches the font files of that folder that the subtitle uses, as described below.

## Fonts for styled subtitles

Styled SSA/ASS subtitles name their fonts. When unshackle muxes such a subtitle, it attaches
the font files that the subtitle uses to the Matroska output, so that the text shows in the
correct font on playback. Windows, Linux and macOS use the same rules. On Linux and macOS unshackle
finds the installed TTF, OTF, TTC and OTC files, also through linked folders.

- Only the `Dialogue` lines count. A line uses the font of its style, of each `\r` style and
  of each `\fn` font in its override tags. A style that no line uses brings no font.
- A family name, such as `Arial`, attaches the faces that the lines ask for: Regular, Bold,
  Italic or Bold Italic. A `\b` or `\i` tag in a line adds both values for the fonts of that
  line. When the family has no file for a face that a line asks for, unshackle attaches each
  face of the family, and the subtitle renderer makes the missing face from one of them.
- A full name or a PostScript name, such as `Arial Bold` or `Arial-BoldMT`, attaches the file
  of that face only.
- unshackle attaches each file once, for all subtitle tracks of a title. A collection (TTC or
  OTC) can hold several families, and unshackle attaches the file once for all of them.
- A font in a folder of `directories.fonts` comes first. A full name such as
  `Noto Sans Bold` also finds the folder `Noto Sans`. When a name inside the font files of the
  folder matches, unshackle attaches only the faces that the lines ask for. Otherwise it
  attaches each font file of the folder.

### Missing fonts

When a font is not installed, unshackle attaches only a metric-compatible substitute: a font
with the same character widths, which fontconfig puts in place of the missing font, so the
subtitle renderer on Linux uses it. The substitutes are Liberation Sans or Arimo for Arial,
Liberation Serif or Tinos for Times New Roman, Liberation Mono or Cousine for Courier New,
Gelasio for Georgia, Carlito for Calibri and Caladea for Cambria. The case of the font name does
not matter. The log names each substitute once.

Some Arabic, Chinese, Vietnamese, Thai and Korean subtitles ask for a script font that few systems
have: `Adobe Arabic`, `Arial Unicode MS`, `Noto Sans Thai` or `Noto Sans KR`. When one of these
fonts is missing, unshackle makes small copies of the installed fonts that have the characters of
the subtitle, such as Noto Sans Arabic, Noto Sans CJK, Segoe UI or Microsoft YaHei. Each copy holds
only the characters that the subtitle uses and has the name that the subtitle asks for, because
the subtitle renderer ignores a font with another name. unshackle writes the copies to the
`directories.temp` folder, attaches them and deletes them after the mux. The installed fonts do
not change. The log names the source fonts in one line. libass, the subtitle renderer of mpv, VLC and FFmpeg,
shows the text with these copies.

A copy takes the place of the real font on playback, also on a system that has the real font. If
you have the real font, put it in a folder of `directories.fonts` with the family name, for example
`fonts/Adobe Arabic/AdobeArabic-Regular.otf`. unshackle then attaches that font and makes no copy.
When no installed font has some of the characters, unshackle logs a warning with the number of
characters and shows the install advice.

For each other missing font, unshackle logs a warning and attaches nothing. On playback, a system
without the font shows the text in a fallback font. Where `apt` is on the `PATH`,
unshackle shows the `apt install` command for the packages that give the missing fonts. On
other systems it logs one line with the missing fonts that a free package gives.

!!! tip "Install the missing fonts"
    - Debian or Ubuntu: `sudo apt install ttf-mscorefonts-installer` installs Arial, Times New
      Roman, Courier New, Georgia, Trebuchet MS, Verdana and the other core fonts.
    - Debian or Ubuntu: `sudo apt install fonts-noto-core fonts-noto-cjk` installs the free fonts
      that unshackle copies for Arabic, Thai, Chinese and Korean subtitles.
    - WSL: Windows has the fonts in `C:\Windows\Fonts`. Link that folder into your font folder:
      `ln -s /mnt/c/Windows/Fonts ~/.local/share/fonts/windows`.

## Subtitle configuration

You can set defaults for all of the behaviour above in the `subtitle` block of your
[configuration file](../getting-started/configuration-file.md):

```yaml title="unshackle.yaml"
subtitle:
  strip_sdh: true
  preserve_formatting: true
  conversion_method: auto
  sdh_method: auto
  convert_before_strip: true
  output_mode: mux
  sidecar_format: srt
```

The [`subtitle` reference](../reference/configuration/download.md#subtitle) lists every config key of the block, with its type, default and values.

### Which settings to change

The defaults give a clean, player-safe file, so most people change nothing. Start here
only when you want something the defaults do not do:

| If you want | Set |
| --- | --- |
| Every original style kept, with no re-encode at all | `--sub-format original`, and `sidecar_format: original` for sidecars |
| The highest conversion fidelity, including colour | Install SubtitleEdit. `conversion_method` stays `auto` |
| Music and lyric lines stripped along with the sound effects | `sdh_method: filter-subs` |
| Lyric lines kept | `sdh_method: auto` (the default), or install SubtitleEdit |
| No stripped copies made at all | `strip_sdh: false` |
| Only plain subtitles, with no SDH or CC track in the file | `strip_sdh: replace` |
| One copy of each subtitle when the service sends the same one in several codecs | `dedupe_codecs: [VTT, STPP, WVTT]` |
| One backend for every conversion, whatever you install | `conversion_method: <backend>` |

Two keys read as if they control markup, and do not:

- **`preserve_formatting`** decides whether unshackle re-encodes a WebVTT file after
  the repair pipeline. Left `true`, the cue text passes through as written. Set to
  `false`, unshackle re-encodes the file through pycaption, which merges identical cues
  and drops empty ones but also flattens styling. Neither setting leaves WebVTT-only
  markup in the file: [cue markup normalisation](#cue-markup-and-html-entities) runs
  either way.
- **`convert_before_strip`** applies to SDH stripping, not to your output format. It
  converts the working copy to SRT so `subby` and `filter-subs` can read it. Turning it
  off leaves the SDH cues in anything that is not already SRT. A track with
  [full-width brackets](../reference/configuration/download.md#full-width-brackets) is
  converted all the same.

!!! tip "SubtitleEdit is optional but recommended"
    Several high-fidelity paths (the best-quality conversions and the SubtitleEdit SDH
    stripper) only activate when you install the SubtitleEdit CLI and put it on your `PATH`.
    See [Installation](../getting-started/installation.md) for how to add it. Without it,
    unshackle falls back to its built-in Python backends.

---

## Developer reference

!!! note "Audience"
    This section is for people extending unshackle or writing services. Everyday users
    can stop here.

The subtitle model lives in `unshackle.core.tracks.Subtitle`. A few internals worth
knowing when working with subtitle tracks in code:

- **Flags and validation**: `Subtitle(codec=..., cc=..., sdh=..., forced=...)`. A track
  cannot be both `cc` and `sdh`, and you cannot combine `forced` with either. Both raise
  `ValueError` at construction.
- **`convert(codec, *, forced=False)`**: converts the downloaded file in place through
  the backend chain in `subtitle_convert.run_conversion`. `forced=True` (what
  `--sub-format` sets) is the only way to permit lossy styled down-converts such as
  ASS→SRT. Raises `NotImplementedError` if no backend supports the pair and
  `RuntimeError` if all attempts fail. `dl` converts the tracks of a title on several
  threads, so the `OnConverted` callback of one track can run at the same time as that of
  another.
- **`strip_hearing_impaired()`**: removes SDH cues using the engine selected by
  `config.subtitle["sdh_method"]`.
- **`parse(data, codec)`**: the central parser, returning a `pycaption.CaptionSet`. It
  handles the boxed DASH formats, SAMI, and the WebVTT repair helpers.
- **`used_fonts(text)`**: returns a dict that maps each `(name, bold, italic)` face that the
  `Dialogue` lines of an ASS/SSA subtitle can ask for to the characters of the lines that use
  it. `dl` attaches the font files of these faces at mux time.

The conversion backends (`SubtitleEditBackend`, `SubbyBackend`, `Pysubs2Backend`,
`PycaptionBackend`) each have a small protocol (`is_available()`, `can_convert()`,
`rank()`, `convert()`), and unshackle tries them in rank order, lowest rank first. See
[the Tracks API reference](../reference/api/tracks.md) for the full model.
