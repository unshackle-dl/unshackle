# Creating a Service

A **service** is a plugin that teaches unshackle how to talk to one streaming
platform: how to log in, how to look up a title, what video/audio/subtitle
tracks exist, and how to license any DRM. The unshackle core does everything
else (track selection, downloading, decryption, muxing, naming).

!!! info "Who this page is for"
    This is a **developer guide**. If you only want to *use* services, see
    [downloading](../guide/downloading.md) and
    [configuration](../reference/configuration/index.md). You do not need anything here to
    operate the CLI. The code of a service is deliberately separate from the
    core, so it can live in its own private repository.

unshackle ships two reference services. **EXAMPLE**, at
`unshackle/services/EXAMPLE/`, is a non-runnable showcase of every framework
feature in a single file. Read it alongside this page. Most snippets below come
from it. **MUSIC_EXAMPLE**, at `unshackle/services/MUSIC_EXAMPLE/`, is the same
kind of showcase for a music service. If your platform has songs, read that one too.

---

## How unshackle finds a service

At startup unshackle scans every path in the `directories.services` config key
(a **list**). Each entry is either a local directory of services or a remote
repo spec (a git URL or `owner/repo` shorthand, which unshackle clones for you).
The default is the bundled `unshackle/services` directory.

Within a services directory, **every subfolder that contains an `__init__.py`
is a service**, and the folder name is the service **tag**:

```text
services/
└── EXAMPLE/
    ├── __init__.py     # required - defines the service class
    └── config.yaml     # optional - per-service configuration
```

Two rules the loader enforces:

1. **The class name must match the folder/tag name exactly.** Folder `EXAMPLE` must
   define `class EXAMPLE`. A mismatch raises a `RuntimeError`.
2. **List order is priority.** The first services path to define a given tag
   wins, and unshackle ignores the later duplicates. Put your own local overrides *last* to
   use them as fallbacks, or *first* to override a repo.

After installation, you call a service as a subcommand of `dl`:

```bash
unshackle dl EXAMPLE 20914
unshackle dl EX 20914          # via an ALIAS
```

!!! tip "Config lives next to the code"
    A service's own settings go in `config.yaml` **inside the service folder**
    (`directories.services/<TAG>/config.yaml`). This is separate from the global
    `unshackle.yaml`. Access it in code as `self.config[...]`. Never hardcode
    URLs, user agents, or certificates. Put them here.

!!! warning "`config.yaml` is shared: keep secrets out of it"
    Treat `config.yaml` as a checked-in file of **defaults**: it belongs in the
    service repo, and everyone who runs the service shares it. Per-user secrets
    (API keys, device identifiers, account tokens) must **not** live here. Those go in the
    user's own `unshackle.yaml` under `services.<TAG>`, which is **merged into
    `self.config` at runtime**. That checked-in-defaults / per-user-overrides
    split is exactly why every URL lives in `config.yaml` with `{}`/`{name}`
    placeholders while the secrets that fill them stay out of it. Both halves
    read back through the same `self.config[...]`.

!!! tip "User choices go under `preferences`"
    Put each choice a user makes (a metadata language, a subtitle format) under
    `preferences` in `config.yaml`, and read it from `self.config["preferences"]`.
    Over `--remote`, the client's own `services.<TAG>.preferences` values reach
    that block on the server with no extra code. See
    [Your preferences](../guide/remote-sessions.md#your-preferences).

!!! warning "Split across files? Use relative imports"
    If your service grows beyond a single `__init__.py`, import your own
    modules **relatively**:

    ```python
    from .helpers import parse_manifest        # correct
    from unshackle.services.TAG.helpers import parse_manifest   # breaks from a repo
    ```

    A service loaded from a remote repo lives outside the `unshackle` package,
    so Python cannot find the absolute `unshackle.services.<TAG>.*` path and the
    import fails with `no known parent package`. Relative imports work both
    locally and from a cloned repo.

---

## The Service base class

Every service subclasses `unshackle.core.service.Service`. The minimum is a
Click `cli` entry point plus three abstract methods.

### Class variables

Class variables at the top of your class configure framework behaviour. The attributes table of
[`Service`][unshackle.core.service.Service] lists each one.
[Service Architecture](service-architecture.md#what-__init__-wires-up-for-you) explains the region check
that `GEOFENCE` and `GEOBLOCK` drive.

```python
class EXAMPLE(Service):
    ALIASES = ("EX", "DOMAIN")
    GEOFENCE = ("US", "GB")
    VAULT_TAG = "DIFFERENT_NAME"


class WORLDWIDE(Service):
    GEOBLOCK = ("GB",)
```

### What `Service.__init__` wires up

When you call `super().__init__(ctx)`, the base class sets up the attributes you
will use throughout the service, such as `self.config`, `self.session`, `self.cache` and
`self.track_request`. The attributes table of [`Service`][unshackle.core.service.Service] lists each one.

`self.track_request` is a [`TrackRequest`][unshackle.core.service.TrackRequest] built from the CLI.
You can read it *and rewrite* it before you fetch tracks. A service that fetches the HYBRID variants itself reads the
[`TrackRequest` note](service-architecture.md#what-__init__-wires-up-for-you) first.

!!! note "Read the request, don't second-guess the user"
    Services may narrow `track_request` for hard technical constraints (e.g.
    *"this service delivers HDR only as HEVC"*), but must **not** filter
    the tracks they return by resolution, bitrate, or language. All selection is
    done by the core after `get_tracks` returns.

!!! tip "Override `get_session()` to defeat TLS-fingerprint bot detection"
    The base `get_session()` returns a plain `requests.Session` (config headers +
    retry adapter) and **deliberately does not** do TLS impersonation. When a
    streaming platform blocks you on TLS fingerprint alone, override it to return
    `session("Chrome131")` (any `wreq.Profile` preset). `WreqSession` is a
    drop-in `requests.Session` replacement (same `.get`/`.post`/cookie-jar
    interface), so nothing else in the service changes. For a websocket,
    `self.session.websocket(url, headers)` opens one with the same preset and
    proxy, and sends only the headers you give. Its `recv()` has no read
    timeout and gives each ping to you, so the thread that reads answers the
    pings with `wreq.Message.from_pong(bytes(message.ping))` and closes the
    socket. If instead you need
    specific SSL *cipher* behaviour, mount
    `unshackle.core.utils.sslciphers.SSLCiphers` onto a plain `requests.Session`.

!!! tip "Send your own headers with a TLS preset"
    A preset also sends the default headers of its browser or app. To send only the
    headers of the service, pass `browser_headers=False`:

    ```python
    from unshackle.core.session import session

    session("SafariIos26", browser_headers=False)
    ```

    The HTTP session then adds only `Accept-Encoding` and the `headers` of the config.
    For other options, pass an `Emulation` with `headers=False` as `impersonate`.
    `Emulation` also takes a `platform` (`wreq.Platform.Android`), which changes the
    default headers, and `http2=False`, which leaves out the HTTP/2 settings of the
    preset. On HTTP/1.1 each header name goes out in Title-Case (`X-Device-Id`).

!!! note "Check a response with a response hook"
    Response hooks go in `self.session.hooks["response"]`, as with requests. On a
    `WreqSession`, each hook runs once on the response that a request returns, with no
    keyword arguments. wreq follows redirects itself, so a hook sees only the final
    response, and a status that the HTTP session retries reaches no hook. Use a hook to
    check or refuse a response. Do not replace `request()`: `boltcutter` cannot copy
    that HTTP session, and each download of the service fails.

!!! note "Keep requests on the proxy"
    unshackle warns about a request from service code that does not use the proxy of the run.
    Send requests through `self.session`. An HTTP session that goes direct on purpose sets
    `session.proxy_exempt = True`.

!!! tip "Use a second client identity"
    For a service with a second client identity, such as an app that licenses and a website
    that lists the titles, make a second HTTP session with `self.side_session()`:

    ```python
    app = self.side_session("SafariIos26", browser_headers=False)
    ```

    It takes the arguments of `session()` and returns a `WreqSession` with the proxy and the
    response hooks of `self.session`, copied when you call it, so call it after
    `super().__init__()`. Each hook then gets a `WreqResponse` and no keyword arguments. It takes
    no headers or cookies of `self.session`, but it sends the `headers` of the config: set the
    headers of the identity yourself.

---

## The methods you write

unshackle calls the methods in the order shown. Only the three abstract ones are mandatory.

```mermaid
graph LR
    A[cli] --> B[__init__] --> C[authenticate] --> D[get_titles] --> E[get_tracks] --> F[get_chapters]
```

### `cli`: the Click entry point

A static method decorated as a Click command. It defines the CLI arguments and
returns an **instance** of your service. Keep the command `name=` matching the
tag.

!!! note "`name=` is cosmetic: the directory name is what resolves the command"
    unshackle chooses the command from the **folder/class name**, not from the
    `name=` in `@click.command`. A mismatched `name=` still loads and runs. It
    only produces confusing `--help`/usage output that names the wrong command.
    That confusing output is the reason to keep it in sync, not any requirement
    of the command lookup.

```python
@staticmethod
@click.command(name="EXAMPLE", short_help="https://domain.com", help=__doc__)
@click.argument("title", type=str)
@click.option("-m", "--movie", is_flag=True, default=False, help="Treat the title as a movie.")
@click.option("-d", "--device", type=click.Choice(["android_tv", "web", "ios"]), default="android_tv")
@click.pass_context
def cli(ctx: click.Context, **kwargs: Any) -> EXAMPLE:
    return EXAMPLE(ctx, **kwargs)

def __init__(self, ctx: click.Context, title: str, movie: bool = False, device: str = "android_tv"):
    self.title = title
    self.movie = movie
    self.device = device
    super().__init__(ctx)  # wires up config, log, session, caches, track_request...
    self.cdm = ctx.obj.cdm
```

Your docstring becomes the CLI `--help` text (`help=__doc__`), so document the
accepted URL/ID formats and options there.

!!! tip "CDM-aware behaviour"
    The resolved CDM is on `ctx.obj.cdm` (may be `None` for DRM-free runs). Use
    `is_widevine_cdm()` / `is_playready_cdm()` from `unshackle.core.cdm.detect`
    to classify it. These work correctly for local *and* remote CDMs, so never
    hand-roll an `isinstance` check. Services often pick a device profile or
    manifest endpoint based on which DRM the CDM speaks. A service whose DRM
    plugin licenses locally puts only the plugin data on the track: unshackle
    licenses it at the licence step. To pick streams by the device, read the
    device with `ctx.obj.cdm_for("<plugin id>")`.
    `ctx.obj.cdm_for` is `None` where nothing licenses, for example in a search.

    A DRM plugin can give `dl` a flag of its own, such as `dl --<word>`, that asks for its licence path. Name
    the plugin id in `PLUGIN_DRMS`, and read `self.plugin_drm` (the plugin id, or `None`; set before `__init__`
    runs) to pick that path. Do not add a service option for it. With the flag, `ctx.obj.cdm` is the plugin
    device or `None`, never a Widevine or PlayReady device. A run with the flag of a plugin that
    neither `PLUGIN_DRMS` nor `SOLE_DRM` names stops before the service starts.

    A service whose every encrypted track carries the DRM of one plugin has one licence path, so it offers no
    flag. Set `SOLE_DRM = "<plugin id>"`: each run then licenses as with the flag of that plugin, and
    `self.plugin_drm` holds the plugin id. The flag of a plugin that `PLUGIN_DRMS` names takes the place of
    `SOLE_DRM` for that run.
    A service with two client APIs, such as a TV API and a web API, reads the client kinds of the
    `cdm` entry in `self.cdm_clients` (set before `__init__` runs), selects its API, and sets
    `self.cdm_client` to the kind of that API (a value that is not in `cdm_clients` counts as no
    client kind). unshackle then loads the device of that kind, so read
    `ctx.obj.cdm` after you set `cdm_client`. A copy such as `self.cdm` above keeps the first device.

### `authenticate`: optional login

Override to log in with cookies and/or credentials. **Call `super().authenticate()`
first**: the base implementation loads the cookie jar into `self.session.cookies`
and stores `self.credential`. Do all token fetching here. It runs before
`get_titles`.

```python
def authenticate(self, cookies=None, credential=None) -> None:
    super().authenticate(cookies, credential)
    self.session.headers.update({"user-agent": self.config["client"][self.device]["user_agent"]})

    cache = self.cache.get(f"tokens_{self.device}_{self.profile}")
    if cache and cache.data.get("expires_in", 0) > int(datetime.now().timestamp()):
        self.log.info(" + Using cached tokens")
    else:
        token = self.session.post(self.config["endpoints"]["login"], data=body).json()
        cache.set(data=token, expiration=token.get("expires_in"))
    self.token = cache.data["token"]
```

Cookies come from files under `directories.cookies`. Credentials come from the
`credentials` map in `unshackle.yaml`. For interactive prompts (OTP, captcha)
use `self.request_input(prompt)`, never a bare `input()`. Under `serve` mode
there is no local terminal, so a bare `input()` would hang the server waiting on
stdin that never arrives. `request_input` instead relays the prompt to the
client: a remote session gets it through the attached `InputBridge`, and a
REST download job shows it as `input_prompt`. Locally it routes through the
shared Rich console (`prompt_user`) so the prompt renders correctly alongside
progress and log output.

When the user picks from a list, such as a profile, give the list as `rows`, a mapping of
label to value, and a `title`. The terminal that asks the user draws the rows as a panel above
the prompt and removes the panel after the answer. A remote client draws the same panel. A
REST download job, or a client that cannot draw, gets the rows as text lines at the start of the
prompt, so the whole list is in the prompt.

```python
choice = self.request_input(
    "Select profile: ",
    rows={f"{n}.": profile["name"] for n, profile in enumerate(profiles, 1)},
    title="Profile Selection",
)
```

For a login that the user approves on another device (a pair code, a QR code),
use `self.wait_for_approval(message, check, timeout)`, never a hand-written
loop. It shows the message, then calls `check` at each interval until `check`
returns a value. `check` returns `None` while the approval is pending.

```python
token = self.wait_for_approval(
    {"Activation URL": self.config["endpoints"]["pair"], "Pairing Code": code},
    check=lambda: self.poll_pair_token(code),
    timeout=expires_in,
)
```

Give the message as a mapping of label to value, as above. The terminal that shows the wait
draws the rows as a panel with the title `Device Pairing` (change it with `title`), and removes
the panel when the wait ends. A URL value is a link, and other values are bold. Each row is
plain text, so a `[` in a value shows as it is. A remote client draws the same panel. Where no
panel can show, the rows go out as text lines (` + <label> : <value>`): in the log line, and in
the `notice` of a REST download job. A plain string as the message shows as it is, with no panel.

It raises `TimeoutError` after `timeout` seconds. Under `serve` mode it also stops
when the client deletes the remote session, so the loop does not continue on the
server with no client. The message goes out as a log line, so a remote
session shows it. A REST download job shows it in its `notice` field until the wait ends.

For a login that the user scans with a phone, give the text of the QR code as `qr`. Both
`wait_for_approval` and `request_input` take it. The terminal that shows the message draws
the code under it, on the client for a remote session. Give the text that the login API puts in
the code, such as the login URL. Keep the URL or code in the message too: a
terminal that cannot draw the code, or a phone that cannot read it, still shows the text.
`EXAMPLE.scan_login` in `unshackle/services/EXAMPLE/` shows the whole flow.

```python
token = self.wait_for_approval(
    f"Scan the code with the app, or open {login_url}",
    check=lambda: self.poll_login(session_id),
    timeout=expires_in,
    qr=login_url,
)
```

When the login API gives only a PNG of the QR code, read the text from the image with
`read_qr_image` from `unshackle.core.console`, and give that text as `qr`. It reads a clean,
axis-aligned code, dark on a light background, as a login API renders it. Decode a base64 data URI
to bytes first. It does no error correction, so a code with a logo or other mark over it does not
read. It returns `None` for such a code, for an interlaced PNG or another image format, and for a
photo of a code. The terminal then shows only the message.

```python
from unshackle.core.console import read_qr_image

png = self.session.get(login["qr_image_url"]).content
token = self.wait_for_approval(
    f"Scan the code with the app, or open {login_url}",
    check=lambda: self.poll_login(session_id),
    timeout=expires_in,
    qr=read_qr_image(png),
)
```

The wait sees a cancel only between two `check` calls, so `check` must return within a few
seconds. A `check` that reads a socket keeps the socket open across calls and returns `None`
after each short idle wait.

!!! warning "Make each token cache entry unique"
    The cache above uses `tokens_{device}_{profile}` on purpose. A token cache
    must include every dimension that changes the token (device, profile, or
    `credential.sha1`), or two profiles/devices will share one cache entry and
    stomp each other's tokens. This is not obvious from the caching API, which
    happily lets you use a single flat name.

!!! warning "Use the credential carefully"
    Use the `Credential` only inside `authenticate()` to get tokens. Do not
    stash it or the raw cookie jar elsewhere. The base class already caches
    identity for you.

### `get_titles`: required

Return a titles collection for the given ID. The return type depends on the kind of title:

| Return | Contains | Use for |
|---|---|---|
| `Movies` | `Movie` objects | Films |
| `Series` | `Episode` objects | Shows (flatten seasons into episodes) |
| `Album` | `Song` objects | Music |

Every title carries a `language` (its **original recorded language**) and an
arbitrary `data` dict you can use to stash metadata for later methods. You must
return at least one title. If you return none, unshackle treats the ID as invalid.

```python
def get_titles(self) -> Titles_T:
    match = re.match(self.TITLE_RE, self.title)
    if not match:
        raise ValueError("Could not parse a title ID - is the URL/ID correct?")
    metadata = self.session.get(
        self.config["endpoints"]["metadata"].format(title_id=match.group("title_id")),
        params={"token": self.token},
    ).json()
    original_lang = Language.find(metadata["languages"][0])

    return Movies([
        Movie(
            id_=metadata["id"],
            service=self.__class__,
            name=metadata["title"],
            year=metadata.get("releaseYear") or None,
            language=original_lang,   # ORIGINAL audio language, not the -l preference
            data=metadata,            # read later as title.data
        )
    ])
```

!!! warning "Set `ANONYMOUS_LIST_TITLES` only for a title list that needs no account"
    With `ANONYMOUS_LIST_TITLES = True`, `dl --list-titles` and `POST /api/list-titles` call
    `get_titles()` on an HTTP session with no cookies, and `authenticate()` does not run. Set it
    only when the titles do not depend on the account, and when `get_titles()` does its own setup.
    Keep a token that this setup gets under a cache key of its own, apart from the login token.
    The title cache files this list under no account, apart from the list of a run that logs in
    with cookies or a credential. `--list`, a download, `list-tracks` and `dl --remote` still log in.

### Optional availability metadata

A service may set `title.data["availability"]` to a dict with two optional fields:

- `paid`: a boolean describing the catalogue offer, not the account's entitlement.
- `access`: `"granted"`, `"denied"`, or `"unknown"` for the authenticated account.
  Report `"denied"` only when the platform explicitly confirms lack of access.
  Missing or unverified access is not denial.

Only these allowlisted fields reach the REST API as `availability`, including
through remote title reconstruction. The CLI's `--list-titles` does not display
them, and nothing in core reads them to select or authorise downloads.

Common constructor fields:

=== "Movie"

    ```python
    Movie(id_, service, name, year=None, language=None, data=None, description=None)
    ```

=== "Episode"

    ```python
    Episode(id_, service, title, season, number, name=None, year=None,
            language=None, data=None, description=None, air_date=None,
            part=None)
    ```

    Pass `air_date` for daily and sports titles to name by date instead of
    `SxxExx`. Return a `Series([...])` of episodes. Pass `part` only when the
    service splits one episode into several videos, see
    [Split episodes](#split-episodes).

=== "Song"

    ```python
    Song(id_, service, name, artist, album, track, disc=1, year=None,
         language=None, data=None, ...)
    ```

    Return an `Album([...])` of songs. `disc` defaults to 1 and `year` is optional.
    Optional metadata keywords such as `album_artist`, `genre`, `isrc`, `label`,
    `lyrics` and `artwork_url` feed the tagger and the naming templates. Read the
    class for the current list.

    From `get_tracks()`, give one `Audio` track for each codec and bitrate you offer
    for the song. The framework then selects one with its usual audio options.
    A `Song` skips the muxer: the framework reads the codec from the downloaded file
    and gives the file its container, so a service does not rename the track path.
    The **MUSIC_EXAMPLE** service shows the full music surface.

!!! note "The ID must be unique and stable"
    `id_` must be truthy and, if it has a length, at least 4 characters, to
    avoid clashes. Use the service's own stable IDs.

!!! tip "Title caching"
    You can call `self.get_titles_cached()` instead of `get_titles()` from the
    framework path to reuse cached results and gracefully fall back to stale data
    when the API errors. It also applies the per-service `title_map` config.

#### Split episodes {#split-episodes}

Some services split one logical episode into several separately playable videos, for
example a variety show that ships episode 1 as *Episode 1 (Part 1)*, *(Part 2)* and
*(Part 3)*. `Episode.number` stays an `int`. The optional `part` carries the index.

```python
Episode(..., season=1, number=1, part=1, name="The Reckoning")
Episode(..., season=1, number=1, part=2, name="The Reckoning")
```

1. `part` counts from 1, contiguous. unshackle rejects `part=0`, and `-w` can only
   address parts up to 99.
2. Every part of one episode shares the same `season` and `number`.
3. Each part is a separate `Episode` with its own unique `id_`.
4. Unsplit episode: leave `part` unset. Never pass `part=1` for a whole episode.
5. Do not put the part in `name` or `number`. Pass a clean `name` (or `None`) and set
   `part`.
6. `part` is a split *episode*, not a split *season*. A service listing *Season 1 Part 2*
   describes a group of episodes. Keep numbering those in sequence, the way the shipped
   services do.

`part` accepts an `int` or a digit string. A value that is not an integer raises
`TypeError`. A value of `0` or less raises `ValueError`.

!!! warning "The framework never infers a part from the episode name"
    Rule 6 is the reason. Shipped services already use the word "Part" to mean a *season*
    part, so name-sniffing would misread every one of them. The part has to arrive
    structurally, as the `part` argument.

!!! tip "Clean the part out of the name"
    `Episode` discards any `name` that starts with `Episode <number>`, so a raw
    `"Episode 1 (Part 2): The Reckoning"` leaves you with no episode name at all. Remove
    the prefix before you pass it, or pass `None`.

Once `part` is set, the filename gains a part token (`S01E01.Part.2`, see
[Output & naming](../guide/output-and-naming.md#split-episodes)), `-w S01E01.2` selects a
single part while a bare `-w S01E01` selects them all, and the `--list-titles` tree labels
the episode `01.2`. The REST API reports it as an extra `part` field on the serialised
title, described in [Endpoints](rest-api/endpoints.md#post-apilist-titles).

!!! note "Opt-in and additive"
    Leaving `part` unset costs you nothing: filenames, sort order, `-w` matching and the
    API JSON are identical to a plain episode, so a service that does not split episodes
    has nothing to adopt.

### `get_tracks`: required

Given one title, return a `Tracks` object holding `Video`, `Audio`, and
`Subtitle` tracks. In almost all cases you assemble these by parsing a manifest,
not by hand.

The manifest parsers live in `unshackle.core.manifests`:

```python
from unshackle.core.manifests import DASH, HLS, ISM
```

Each exposes `from_url(url, session=...)` (or `from_text(text, url)`) and then
`.to_tracks(language=...)`:

=== "DASH (.mpd)"

    ```python
    def get_tracks(self, title: Title_T) -> Tracks:
        return DASH.from_url(manifest_url, session=self.session) \
                   .to_tracks(language=title.language)
    ```

=== "HLS (.m3u8)"

    ```python
    def get_tracks(self, title: Title_T) -> Tracks:
        return HLS.from_url(manifest_url, session=self.session) \
                  .to_tracks(language=title.language)
    ```

    The URL must be a **variant (master) playlist**, not a media playlist.

=== "ISM (Smooth Streaming)"

    ```python
    def get_tracks(self, title: Title_T) -> Tracks:
        return ISM.from_url(manifest_url, session=self.session) \
                  .to_tracks(language=title.language)
    ```

!!! warning "Always pass `language=`"
    Pass the title's original language to `to_tracks(language=...)`. For DASH and
    HLS this is **required as a fallback**. If `to_tracks` cannot derive a track's
    language and you gave no valid fallback, it raises `ValueError`.
    It is also what lets the parser flag `is_original_lang` on each track (through
    `is_close_match`), which drives `-l best/all` selection and the filename
    language token.

Some services deliver a **separate manifest per codec/range**. The base class
provides `get_tracks_for_variants(title, fetch_fn)` to fan out over every
codec×range in the `TrackRequest`, including `HYBRID` (fetch HDR10, or HDR Vivid when there is no HDR10, + DV and
merge) and `--best-available` skip-on-error handling:

```python
def get_tracks(self, title: Title_T) -> Tracks:
    def fetch_variant(title, codec, range_) -> Tracks:
        vcodec = "H265" if codec == Video.Codec.HEVC else "H264"
        return self.fetch_dash_manifest(title, vcodec=vcodec, range_=range_)
    return self.get_tracks_for_variants(title, fetch_variant)
```

!!! note "What the helper merges"
    The helper adds the video, audio and subtitle tracks of every manifest.
    From a later manifest, it skips a track that has the ID of a held track. It
    also skips a track whose `Tracks.signature` matches a held track, because
    the same track can have a different ID in each manifest. Chapters and
    attachments come from the first manifest only.

    - `signature` holds the attributes that the track list and selection
      read: codec, range, resolution, frame rate, bitrate and name for video;
      language, codec, channels, JOC, Atmos, descriptive, bitrate and name for audio;
      language, codec, flags and name for subtitles.
    - The helper does not remove copies inside one manifest. To remove them,
      call `tracks.dedupe()`. Two tracks that differ only in a value outside
      the signature, such as a dialogue-boost mix, become one track, so remove the
      track you do not want before you call it.
    - The audio that `dl` selects can come from a different manifest than the
      video. Keep licence data on each track (`track.data`), not in one value
      per title that the next fetch overwrites.

After parsing, you may **correct** track metadata the manifest gets wrong:
stamp the real `video.range`, fix odd audio channel layouts, mark descriptive
audio, add hand-built subtitles or an `Attachment` (e.g. cover art). Do *not*
filter for resolution/bitrate. See `fetch_dash_manifest` in the EXAMPLE service
for a thorough demonstration.

!!! note "HDR10+ in tracks labelled HDR10"
    HDR10+ is a **bitstream (SEI)** feature, and many manifests label an HDR10+
    variant as plain HDR10. Before unshackle lists or selects tracks, the
    [`hdr10plus_probe`](../reference/configuration/download.md#hdr10plus_probe)
    reads the first fragment of each HEVC and VVC HDR10 track and changes `video.range` to
    HDR10+ when the fragment carries HDR10+ metadata. Set `video.range` yourself
    only when the probe cannot read the fragment, for example an ISM track whose
    SEI is encrypted, or when the platform gives a reliable signal of its own.
    If the playback API has no HDR10+ value, request HDR10 for an HDR10+ request
    and let the probe relabel the tracks.

!!! warning "`get_tracks` is your only chance to capture license inputs"
    The licence callbacks (`get_widevine_license` and the others) fire **much later**, in
    the download/decrypt step, long after `get_tracks` has returned, and they
    receive **only** `challenge`, `title`, and `track`. Nothing else from the
    manifest response reaches them. So you must stash anything a licence call needs
    (the licence URL, `dt-custom-data`, a session token) **now**, during
    `get_tracks`, onto `self.license_data` or `title.data`. This is a
    lifecycle-timing consequence you cannot infer from the callback signatures.

!!! tip "Give the KID if you cheaply can"
    If you can get a track's Key ID (32-char hex) without downloading the track
    data, set `track.kid`. It speeds up the decryption and key-lookup path. And be
    sure encrypted tracks carry the correct `drm` so the core licenses them.

### `get_chapters`: required

Return a `Chapters` object of 0 or more `Chapter`s. It sorts by timestamp,
numbers the chapters at mux time, and adds a `00:00:00.000` chapter if none
exists. Timestamps take `"HH:MM:SS[.mmm]"`, int milliseconds, or float seconds.

```python
def get_chapters(self, title: Title_T) -> Chapters:
    chapters = [Chapter(name=c.get("name"), timestamp=c["start"]) for c in title.data.get("chapters", [])]
    unique: dict[str, Chapter] = {}
    for chapter in sorted(chapters, key=lambda c: not c.named):
        unique.setdefault(chapter.timestamp, chapter)
    return Chapters(sorted(unique.values(), key=lambda c: c.timestamp))
```

!!! warning "Sort by timestamp before you build the `Chapters`"
    `Chapters.add()` adds its own unnamed `Chapter(0)` once you add a chapter that is
    not at `0`, and a duplicate timestamp raises `ValueError`. Sort first, so yours
    lands before it.

    You never need to add `Chapter(0)`. An API chapter at `0` keeps its name. Drop
    duplicate timestamps and keep the named chapter, as the example does.

!!! note "Close a named range with an unnamed chapter"
    An unnamed `Chapter` ends the range before it: `Chapter(name="Intro")` at the
    start, an unnamed one where the intro ends.

!!! warning "Don't invent chapter names"
    Never write `"Chapter 1"`; leave unnamed chapters unnamed. Users set
    `chapter_fallback_name` in their config (for example, `"Chapter {i:02}"`).

---

## Handling DRM

The core drives licensing. Your job is to answer the licence challenges the CDM
produces. Mark encrypted tracks with the right DRM in `get_tracks` (the manifest
parsers do this automatically for PSSH/`EXT-X-KEY` found in the manifest), then
write the licence callbacks you need. Each receives the challenge plus the
current `title` and `track`. [The service-side hooks](service-architecture.md#the-service-side-hooks)
names each callback, the optional arguments that it can declare, and what it returns:

```python
def get_widevine_license(self, *, challenge: bytes, title, track):
    response = self.session.post(
        self.license_data["url"],
        data=challenge,                       # POST the challenge as-is
        headers={"dt-custom-data": self.license_data["data"]},
    )
    response.raise_for_status()
    try:
        return response.json()["license"]     # some services wrap it in JSON
    except (ValueError, KeyError):
        return response.content               # others return raw bytes
```

!!! warning "Return the licence untouched"
    Do **not** base64-encode or decode the challenge or response. Pass them
    through verbatim. A malformed challenge can get your CDM/device
    flagged, banned, or downgraded.

!!! tip "`ClearKeyCENC` (`org.w3.clearkey`) has three escalating integration levels"
    Pick the lowest level that works for the platform:

    1. **The manifest carries a `<Laurl>`**: write nothing. The framework
       POSTs the challenge to that URL itself.
    2. **Your service needs a custom endpoint or extra headers**: override
       `get_clearkey_license` to do the POST yourself.
    3. **Keys arrive obfuscated or through a bespoke channel**: fetch and unwrap
       the content key in `get_tracks` and pre-populate
       `drm.signatures[kid] = key_hex` on the track's `ClearKeyCENC`. The
       non-obvious payoff: when every KID is already keyed, the framework skips
       the licence round-trip entirely.

Things the service does not do:

- **HLS AES-128 (`ClearKey`)** tracks and **DRM-free** tracks have no licence
  callback. The content key comes from the manifest, and unshackle applies it
  directly.
- **Key vaults** cache `KID:KEY` pairs across runs, so repeat downloads skip the
  licence round-trip entirely.
- **Decryption tooling** (boltcutter, shaka-packager or mp4decrypt) and the choice of local
  vs remote CDM are user configuration, not service concerns.

See the [DRM & CDM reference](../guide/drm-and-cdm.md) for the full picture.

---

## Optional event hooks

Override any of these to react to pipeline stages (all no-ops by default):
`on_segment_downloaded`, `on_track_downloaded`, `on_track_decrypted`,
`on_track_repacked`, `on_track_multiplex`. `on_track_downloaded` runs once per track, after
unshackle decrypted the track and after `on_track_decrypted`. Tracks download on several threads,
so a hook can run for two tracks at the same time. A `--remote` client runs none
of these hooks and no `track.downloader` of the service, so put what the client needs in
`track.data`, or leave it to core. A `track.downloader` of the service takes `**kwargs`, creates `output_dir`,
and reports a file that is already at its save path with no new request. A service that overrides
`on_segment_downloaded` keeps the merge of unshackle with [`merge_segments`](../reference/configuration/download.md#merge_segments), so that each
segment file exists when the hook runs. Also override `search()` to yield
`SearchResult` objects for `unshackle search`.

!!! warning "Set `ANONYMOUS_SEARCH` only for a search that needs no account"
    With `ANONYMOUS_SEARCH = True`, `search()` operates on an HTTP session with no cookies, and
    `authenticate()` does not run. Set it only when the search results do not depend on the
    account, and when `search()` does its own setup. A `search()` that reads a token, a header
    or a region from `authenticate()` fails or gives results for the wrong region.

```python
def search(self) -> Generator[SearchResult, None, None]:
    results = self.session.get(self.config["endpoints"]["search"],
                               params={"q": self.title}).json()
    for r in results["entries"]:
        yield SearchResult(id_=r["id"], title=r["title"],
                           description=r.get("description"), url=r.get("url"))
```

---

## Minimal service skeleton

A complete, minimal single-manifest service. Save as
`services/MYSVC/__init__.py` (class name `MYSVC`), with an optional
`services/MYSVC/config.yaml` beside it.

```python title="services/MYSVC/__init__.py"
from __future__ import annotations

import re
from typing import Any, Optional

import click

from unshackle.core.manifests import DASH
from unshackle.core.service import Service
from unshackle.core.titles import Movie, Movies, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks


class MYSVC(Service):
    """
    MyService - https://myservice.com

    \b
    Usage: unshackle dl MYSVC <title-id-or-url>
    """

    ALIASES = ("MY",)
    GEOFENCE = ("US",)
    TITLE_RE = r"^(?:https?://myservice\.com/watch/)?(?P<id>[\w-]+)"

    @staticmethod
    @click.command(name="MYSVC", short_help="https://myservice.com", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, **kwargs: Any) -> "MYSVC":
        return MYSVC(ctx, **kwargs)

    def __init__(self, ctx: click.Context, title: str):
        self.title = title
        super().__init__(ctx)

    def authenticate(self, cookies=None, credential=None) -> None:
        super().authenticate(cookies, credential)
        # obtain any tokens here, e.g. self.token = ...

    def get_titles(self) -> Titles_T:
        match = re.match(self.TITLE_RE, self.title)
        if not match:
            raise ValueError("Could not parse a title ID.")
        meta = self.session.get(
            self.config["endpoints"]["metadata"].format(id=match.group("id"))
        ).json()
        return Movies([
            Movie(
                id_=meta["id"],
                service=self.__class__,
                name=meta["title"],
                year=meta.get("year") or None,
                language=meta.get("originalLanguage"),
                data=meta,
            )
        ])

    def get_tracks(self, title: Title_T) -> Tracks:
        playback = self.session.get(
            self.config["endpoints"]["playback"].format(id=title.id)
        ).json()
        return DASH.from_url(
            url=playback["manifest_url"], session=self.session
        ).to_tracks(language=title.language)

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()

    def get_widevine_license(self, *, challenge: bytes, title, track):
        res = self.session.post(self.config["endpoints"]["license"], data=challenge)
        res.raise_for_status()
        return res.content
```

```yaml title="services/MYSVC/config.yaml"
endpoints:
  metadata: https://api.myservice.com/v1/metadata/{id}
  playback: https://api.myservice.com/v1/playback/{id}
  license: https://api.myservice.com/v1/license/widevine
```

Try it with:

```bash
unshackle dl MYSVC https://myservice.com/watch/abc123
```

---

## Checklist

- [ ] Folder name, class name, and Click `name=` all match the tag exactly.
- [ ] `cli` is a `@staticmethod` that returns an instance. `__init__` calls `super().__init__(ctx)`.
- [ ] `get_titles`, `get_tracks` and `get_chapters` written. Titles carry the original `language`.
- [ ] Tracks come from a manifest parser with `to_tracks(language=title.language)`. No filtering by quality or language.
- [ ] Encrypted tracks carry their DRM. The licence callbacks you need return responses **unmodified**.
- [ ] URLs, user agents, and certificates live in `config.yaml`, read through `self.config[...]`.
- [ ] Multi-file services import their own modules relatively (`from .helpers import x`), so they work when loaded from a repo.

Read `unshackle/services/EXAMPLE/` end to end. It annotates every feature
touched above in one place. For a music service, read
`unshackle/services/MUSIC_EXAMPLE/` too.
