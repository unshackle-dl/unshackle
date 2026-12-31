# DRM & CDM Setup

A Digital Rights Management (DRM) system protects most commercial streaming titles.
To download a title and play it back, unshackle needs to get the **content keys**
for the encrypted tracks and then decrypt them. This page explains the DRM systems
unshackle supports, how to install a device so it can talk to a licence server, the
difference between local and remote CDMs, and how to choose a decryption backend.

!!! info "Who this page is for"
    This is a practical configuration guide for end users of the unshackle CLI.
    A few sections have a **Developer** mark. They give internal behaviour that is
    useful when you write a service, but you do not need them to download a protected
    title.

## Key concepts

Before configuring anything, it helps to know the vocabulary. unshackle draws a firm
line between two things:

- A **CDM** (Content Decryption Module) is the trusted "black box" that turns a
  *licence challenge* into *content keys*. A **device** backs it: a file that carries
  the cryptographic identity of a real client, such as a phone or a browser.
- A **DRM system** is the wrapper around a CDM that parses the protection metadata,
  drives the challenge → licence → keys handshake, and finally invokes an external
  tool to physically decrypt the downloaded file.

A handful of other terms show up throughout:

| Term | Meaning |
|------|---------|
| **PSSH** | Protection System Specific Header. The per-system init data extracted from the file's init segment or the manifest. |
| **KID** | Key ID: a 16-byte UUID identifying *which* key a track needs. |
| **CEK** | Content Encryption Key: the AES content key, mapped from its KID. |
| **Challenge** | The request the CDM produces, sent to the service's licence server. |
| **Licence** | The server's response, which the CDM parses to recover the content keys. |

For a Widevine or PlayReady title, the flow is: unshackle reads the PSSH and KIDs
from the track, asks the CDM for a licence challenge, sends that challenge to the
service's licence server, hands the response back to the CDM to extract the keys, and
then decrypts the file with those keys.

## Supported DRM systems

unshackle has five DRM systems built in. Only the first two need a device file and a
licence-server handshake. The rest are special cases. A DRM plugin adds another system (see
[DRM plugins](#drm-plugins)).

| System | Device file | Licence flow | Decryption |
|--------|-------------|--------------|------------|
| **Widevine** (Google) | `.wvd` | CDM challenge → licence server → CDM parses → keys | boltcutter / shaka-packager / mp4decrypt |
| **PlayReady** (Microsoft) | `.prd` | CDM challenge (WRM header) → licence server → CDM parses → keys | boltcutter / shaka-packager / mp4decrypt |
| **ClearKey (CENC)**, W3C EME `org.w3.clearkey` or the W3C common PSSH | none | JSON `{"kids":[...],"type":"temporary"}` → licence server returns a JWK Set. No CDM. | boltcutter / shaka-packager / mp4decrypt |
| **ClearKey (HLS)**, AES-128 `EXT-X-KEY` | none | Key fetched directly from a URI or `data:` URL. No CDM, no challenge. | in-process AES-CBC |
| **SAMPLE-AES (HLS)**, `EXT-X-KEY` with `METHOD=SAMPLE-AES` and no `KEYFORMAT` or `identity` | none | Key fetched directly from the URI, as for AES-128. No CDM, no challenge. | in-process AES-CBC |
| **ClearKey (CTR)**, AES-128-CTR | none | The service gives the per-track key and IV. No CDM, no licence server. | in-process AES-CTR over the whole file |

!!! warning "Three different ClearKeys"
    "ClearKey (HLS)", "ClearKey (CENC)" and "ClearKey (CTR)" are entirely different systems that
    happen to share a name. The HLS variant is the AES-128 content key that an `EXT-X-KEY`
    tag references, and unshackle decrypts it in-process. The CENC variant is the W3C
    EME `org.w3.clearkey` scheme. It delivers keys as a JWK Set, and shaka-packager or
    mp4decrypt decrypts it like Widevine. The CTR variant is one AES-CTR stream over a
    whole file, with the content key and the IV that the service gives. None of them involves a device file.

### Widevine vs PlayReady

These are the two "real" DRMs, and in unshackle they behave almost identically: the
same PSSH/KID handling, the same decryption backends, and the same key-caching flow.
The differences that matter to you are:

- **Device file**: Widevine uses a `.wvd`. PlayReady uses a `.prd`.
- **Availability**: some services offer only one system, some offer both. When a
  manifest carries both, unshackle picks the appropriate CDM for each track (see
  [Widevine and PlayReady on the same title](#widevine-and-playready-on-the-same-title)).

To download a Widevine-protected title you need a `.wvd` device. For PlayReady you
need a `.prd` device. You can hold both, and unshackle automatically selects the
appropriate one for each track.

!!! note "Tracks with only FairPlay protection"
    A FairPlay-only track has two paths. A [DRM plugin](#drm-plugins) can make the FairPlay challenge for the
    EXT-X-KEY tags of an HLS track, and the service sends it to the licence server. Without such a plugin, for a
    FairPlay-only track unshackle can send a PlayReady or Widevine challenge for the KIDs of the init
    segments to the licence server of the platform, which works only when that server issues the same
    content key to PlayReady or Widevine.
    Only a service that defines this route does it. For another service, unshackle leaves the FairPlay-only
    tracks out of the selection and takes the next best track that licenses, with one line:
    `Left out 1 FairPlay-only track: EXAMPLE has no FairPlay bridge hook`. When only FairPlay-only tracks
    match your quality or range options, unshackle skips the title, unless you use `--best-available`.
    `--list` still shows every track.

    The route works for HLS only, so a service that defines it still loses its FairPlay-only DASH tracks:
    `Left out 1 FairPlay-only track: DASH has no FairPlay bridge`.
    An encrypted DASH track with no DRM system that unshackle can license stops with
    `None of the key systems are supported`, and unshackle keeps no output file.
    A licence without the content key of a key ID, or with a content key that does not decrypt the
    track, stops the download of that track with an error, and unshackle keeps no output file.

    When each `EXT-X-KEY` of an fMP4 playlist is sample encryption
    for a DRM system that unshackle cannot license, such as FairPlay, unshackle reads the key ID from
    the init segment and asks for the licence with your PlayReady or Widevine device. unshackle reads one
    key ID from each init segment. So it licenses a playlist that changes its content key correctly only
    when each content key has its own init segment with a real key ID, after an `EXT-X-DISCONTINUITY`. This works
    only when the licence server of the platform also issues that content key for that DRM system. MPEG-TS has no init segment, so this route cannot license an MPEG-TS playlist.
    Each key ID must name one content key: a playlist that encrypts two blocks with two content keys under
    one key ID gives wrong frames. A clear part under `METHOD=NONE` must have its own init segment, or the
    track stops with an error.

!!! info "Obtaining device files"
    A `.wvd` or `.prd` encodes the private keys of a real client device. unshackle
    does **not** ship with one and cannot make the underlying secret material for
    you. You must supply your own. The `wvd` and `prd` commands below manage and
    provision device files once you have the raw cryptographic material.

## Providing a device with the `wvd` and `prd` commands

Device files live in two directories: `.wvd` files in `directories.wvds` and `.prd` files
in `directories.prds`. Their defaults are in the
[Directories reference](../reference/configuration/directories.md). To move them, set
them under `directories` in your `unshackle.yaml`:

```yaml title="unshackle.yaml"
directories:
  wvds: ~/unshackle-data/WVDs
  prds: ~/unshackle-data/PRDs
```

### Widevine devices: the `wvd` command

The `wvd` command group manages `.wvd` files.

=== "Add an existing device"

    ```console
    $ unshackle wvd add ./nexus_6p.wvd
    ```

    unshackle validates the file and moves it into the WVDs directory. You can add
    several at once by passing multiple paths.

=== "Inspect a device"

    ```console
    $ unshackle wvd parse nexus_6p
    ```

    Prints the System ID, Security Level, Type, Flags, and whether a Private Key,
    Client ID, and VMP are present. unshackle finds a bare name (no extension) inside
    the WVDs directory. It uses a path with an extension as-is.

=== "Create from raw material"

    ```console
    $ unshackle wvd new "Nexus 6P" ./private_key.pem ./client_id.bin ./vmp.bin -t ANDROID -l 3
    ```

    Builds a `.wvd` from a PEM private key, a Client ID blob, and an optional
    FileHashes (VMP) blob. `-t/--type` is the device type (default `Android`) and
    `-l/--level` is the security level 1 to 3 (default `1`). The VMP argument is
    optional.

=== "Delete / dump"

    ```console
    $ unshackle wvd delete nexus_6p
    $ unshackle wvd dump nexus_6p ./out
    ```

    `delete` removes a device (with a confirmation prompt). `dump` extracts a
    device's contents (metadata, private key, Client ID, VMP) into a folder.
    `dump` does not write into a device folder that is not empty.

!!! warning "v1 WVD files must be migrated"
    If loading a device fails with a message about a "v1 WVD file", it was made with
    an older format. Migrate it with pywidevine before use:

    ```console
    $ pywidevine migrate --help
    ```

### PlayReady devices: the `prd` command

The `prd` command group creates and maintains `.prd` files.

=== "Create a new device"

    ```console
    $ unshackle prd new ./zgpriv.dat ./bgroupcert.dat
    ```

    Provision a new device from a group key and group certificate. You can instead
    point at a single folder that contains `zgpriv.dat` and `bgroupcert.dat`:

    ```console
    $ unshackle prd new ./device_folder/
    ```

    unshackle makes a fresh leaf certificate. The device goes into the folder that
    you give, or into the PRDs directory when you give two files, or to `-o/--output`. Use `-e/--encryption_key` and `-s/--signing_key`
    to supply your own ECC keys instead of generating them.

=== "Reprovision"

    ```console
    $ unshackle prd reprovision ./data/PRDs/mydevice.prd
    ```

    Regenerates the leaf certificate and encryption/signing keys of an existing
    device in place. The device must be able to reprovision (a group key must be
    present, that is, a version 3 or higher device).

=== "Test against Microsoft's demo server"

    ```console
    $ unshackle prd test ./data/PRDs/mydevice.prd -sl 2000 -c aesctr
    ```

    Runs a full challenge/licence/keys cycle against Microsoft's public PlayReady
    test server and prints the returned keys, confirming the device works.
    `-sl/--security-level` accepts `150`, `2000`, or `3000` (default `2000`).
    `-c/--ckt` accepts `aesctr` or `aescbc`.

=== "Export / inspect"

    ```console
    $ unshackle prd export ./data/PRDs/mydevice.prd -o ./out
    $ unshackle prd inspect -d ./data/PRDs/mydevice.prd
    ```

    `export` writes the group key and group certificate of a device into a folder.
    `inspect` shows each certificate in the chain of a device (`-d`) or of a chain
    file (`-c`).

## Selecting which device to use: the `cdm` config

A device on disk is not enough. You must tell unshackle which device to use
for which service. That is the job of the `cdm` section, which maps a service tag to
a device name (the file's name without extension). A `default` entry acts as the
fallback:

```yaml title="unshackle.yaml"
cdm:
  default: nexus_6p_26830_l3
  EXAMPLE1: chromecdm_l3
  EXAMPLE2: sm_g935f_l1
```

Lookups are case-insensitive.

!!! tip "The device name is the file name"
    A device named `chromecdm_l3` in the config resolves to a remote CDM of that `name` in
    `remote_cdm` (see [Remote CDMs](#remote-cdms) below), else to a device file such as
    `chromecdm_l3.wvd` in the device directories. The
    [`cdm` reference](../reference/configuration/drm.md#cdm) gives the lookup order.

### Advanced selection: by quality, DRM, profile, or client kind

Instead of a plain name, a `cdm` entry can be a nested mapping, letting unshackle pick
a different device based on the track quality, the DRM system, the active service
profile, or the client kind that the service reports.

=== "By quality"

    unshackle compares each config key against the video height. You can use exact
    heights or comparisons (`>=1080`, `>720`, `<=576`, `<480`). The most specific one
    wins. On a server, a remote session uses the tallest height in the client's `-q`.

    ```yaml
    cdm:
      SOMESERVICE:
        ">=1080": sm_g935f_l1
        default: chromecdm_l3
    ```

=== "By DRM system"

    Keys `widevine` and `playready` select a device per system. unshackle applies
    these automatically, using the `widevine` device for Widevine tracks and the
    `playready` device for PlayReady tracks.

    ```yaml
    cdm:
      SOMESERVICE:
        widevine: sm_g935f_l1
        playready: mydevice_sl3
    ```

=== "By profile"

    unshackle compares each config key against the active profile, with a `default`
    fallback.

    ```yaml
    cdm:
      SOMESERVICE:
        premium: sm_g935f_l1
        default: chromecdm_l3
    ```

=== "By client kind"

    A service that can use two APIs reports the one it uses in its `cdm_client` attribute, for
    example `tv` or `web`. unshackle compares each config key against that kind, after the
    profile and before `default`. You do not set it: the service does. The service sees the
    client kinds of the entry in `cdm_clients`, here `tv` and `web`.

    ```yaml
    cdm:
      SOMESERVICE:
        tv: sm_g935f_l1
        web: chromecdm_l3
        default: chromecdm_l3
    ```

## Local vs remote CDMs

A CDM can operate in two places:

- A **local CDM** loads a `.wvd` or `.prd` device from your machine and performs the
  challenge/licence/keys handshake locally. This is what the `cdm` mapping above
  resolves to by default.
- A **remote CDM** delegates the CDM operations to an HTTP API. Your device (and its
  secrets) live on the remote CDM host. unshackle sends it PSSH/challenge data and
  receives keys back. This is useful for sharing a high-security-level device, using
  a hosted content key service, or keeping device secrets off your download machine.

The device name in your `cdm` mapping resolves to a remote CDM whenever it matches the
`name` of an entry in the `remote_cdm` list. Otherwise it falls back to a local
`.prd`/`.wvd` file of that name, then to a device file of a [plugin](#drm-plugins).

## Remote CDMs

You declare remote CDMs as a list under `remote_cdm`. Each entry has a `name` (which
you then reference from the `cdm` mapping) and a shape that depends on its `type`.
There are four kinds.

### Widevine remote CDM (pywidevine serve)

With no `type` field and a non-PlayReady device type, unshackle treats the entry as a
standard pywidevine "serve" endpoint:

```yaml title="unshackle.yaml"
remote_cdm:
  - name: my_wv_remote
    device_type: ANDROID
    system_id: 26830
    security_level: 3
    host: https://cdm.example.com
    secret: your-api-secret
    device_name: sm_g935f_l1

cdm:
  default: my_wv_remote
```

The [`remote_cdm` reference](../reference/configuration/drm.md#remote_cdm) gives the default
of each field and the two spellings of each field name.

### PlayReady remote CDM

If the device type is `PLAYREADY`, unshackle routes the entry to the pyplayready
remote CDM:

```yaml title="unshackle.yaml"
remote_cdm:
  - name: my_pr_remote
    device_type: PLAYREADY
    security_level: 3000
    host: https://cdm.example.com
    secret: your-api-secret
    device_name: mydevice_sl3
```

!!! warning "The `host` must end in `/playready`"
    For a PlayReady remote CDM the `host` URL has to include the trailing
    `/playready` path segment (e.g. `https://cdm.example.com/playready`). pyplayready's
    `RemoteCdm` treats `host` as a base and appends its own endpoint paths on top of it,
    so a host without the suffix points the requests at the wrong location. The symptom
    is `404` responses from the server rather than an obvious configuration error.

A pywidevine or pyplayready serve API can operate behind a reverse proxy or a CDN. Refer to
[Serve APIs behind a proxy](../reference/configuration/drm.md#remote_cdm).

### Decrypt Labs (hosted KeyXtractor API)

Set `type: decrypt_labs` to use Decrypt Labs' hosted KeyXtractor service, which
includes an intelligent key-caching layer:

```yaml title="unshackle.yaml"
remote_cdm:
  - name: decryptlabs
    type: decrypt_labs
    device_name: L1        # ChromeCDM, L1, L2, L3 (Widevine) or SL2, SL3 (PlayReady)
    # host: https://keyxtractor.decryptlabs.com   # optional, this is the default
    # secret: ...          # optional if decrypt_labs_api_key is set globally

decrypt_labs_api_key: your-decrypt-labs-key
```

unshackle sends the API key as the `decrypt-labs-api-key` header. If you do not write
`secret` on the entry, unshackle falls back to the global `decrypt_labs_api_key` value.
If neither is present it raises an error. The
[`decrypt_labs` fields](../reference/configuration/drm.md#remote-cdm-decrypt-labs) give the host,
system ID and security level that unshackle uses when you leave them out.

### Custom API (`custom_api`)

For an arbitrary CDM HTTP API, `type: custom_api` provides a fully configurable client
that adapts to almost any request/response shape through YAML alone. A minimal example:

```yaml title="unshackle.yaml"
remote_cdm:
  - name: my_custom
    type: custom_api
    device:
      name: ChromeCDM
      type: CHROME          # CHROME, ANDROID, or PLAYREADY
      system_id: 26830
      security_level: 3
    auth:
      type: bearer          # header, bearer, or basic
      key: your-token
    endpoints:
      get_request:
        path: /get-challenge
        method: POST
      decrypt_response:
        path: /get-keys
        method: POST
    timeout: 30
```

The `custom_api` type supports much more: request/response field remapping,
transforms (base64/hex/JSON encoding, `kid:key` parsing), conditional parameters,
and success/error detection. Its full schema is for developers
who integrate a bespoke CDM API. See the developer note below.

!!! note "Developer: full `custom_api` schema"
    A `custom_api` entry accepts these sub-objects:

    - `device` (`name`, `type`, `system_id`, `security_level`)
    - `auth` (`type` of `header`/`bearer`/`basic` with the matching credential fields,
      plus `custom_headers`)
    - `endpoints` (`get_request` and `decrypt_response`, each `{path, method, timeout}`)
    - per-endpoint `request_mapping` (`param_names`, `static_params`,
      `conditional_params`, `transforms`, `nested_params`, `exclude_params`) and
      `response_mapping` (`fields`, `transforms`, `response_types`,
      `success_conditions`, `error_fields`, `key_fields`)
    - `legacy` and `timeout`

    unshackle infers PlayReady mode when `device.type == PLAYREADY` or the device name
    is `SL2`/`SL3`.

## Decryption backends

Once unshackle knows the content keys, one of three tools decrypts the
encrypted file (for Widevine, PlayReady, and ClearKey-CENC):

- **boltcutter** is the default. unshackle installs it as its downloader.
- **shaka-packager** decrypts a track that boltcutter refuses, and each WebM track.
- **mp4decrypt** is part of the Bento4 tools.

shaka-packager and mp4decrypt must be discoverable in unshackle's bundled `binaries/` directory, the
`binaries` folder of your user data directory, or on your `PATH`. If the selected tool's binary is missing at decrypt time, unshackle raises an
"executable not found but is required" error. See [dependencies](../getting-started/installation.md) for
installation.

You choose the backend with the `decryption` config key. It can be a single value applied
globally, or a per-service mapping:

=== "Global default"

    ```yaml title="unshackle.yaml"
    decryption: boltcutter
    ```

=== "Per service"

    ```yaml title="unshackle.yaml"
    decryption:
      default: boltcutter
      SOMESERVICE: mp4decrypt
    ```

!!! info "How the value is interpreted"
    The default is `boltcutter`. `mp4decrypt` selects mp4decrypt, and **anything else**
    (including `shaka`) selects shaka-packager. The
    [`decryption` reference](../reference/configuration/drm.md#decryption) gives how unshackle
    reads the value, and the tracks that use another tool than this setting says.

The three backends give equivalent output for a standard CENC title. boltcutter is the
fastest: it decrypts on all CPU cores and changes no byte offset of the file. When it
cannot decrypt a track with certainty, it refuses the track and leaves the encrypted file as it was,
and unshackle decrypts that track with shaka-packager (or mp4decrypt) instead.

!!! note "ClearKey (HLS) needs no external tool"
    unshackle decrypts an HLS AES-128 ClearKey title in-process with AES-CBC. With `boltcutter`,
    boltcutter can decrypt the segments during the download instead: see
    [`decrypt_segments`](../reference/configuration/drm.md#decrypt_segments). You do not need to
    configure anything.

## ClearKey

### ClearKey over HLS (AES-128)

When an HLS playlist references a content key with an `EXT-X-KEY` tag, unshackle
fetches the content key directly (from the given URI or an inline `data:` URL) and
decrypts each segment in-process with AES-CBC. There is no device, no CDM, and no
licence challenge, so you do not set anything up. unshackle decrypts such tracks
automatically during download. Segments before the first `EXT-X-KEY` tag are clear, and unshackle
keeps them as they are.

The `EXT-X-KEY` URI must return a content key of exactly 16 bytes, or the download stops with an error.
If a decrypted segment has no valid PKCS7 padding, unshackle keeps the output and
logs one warning for the track, because the content key is possibly wrong.

### SAMPLE-AES over HLS

An `EXT-X-KEY` tag with `METHOD=SAMPLE-AES` and no `KEYFORMAT` (or `KEYFORMAT="identity"`) gives the
content key at its URI, as AES-128 does. unshackle uses such a tag on MPEG-TS segments and on packed audio
(ADTS, AC-3 or E-AC-3 audio with an ID3 tag). On fMP4 segments, the tag is not usable.

- **MPEG-TS:** unshackle decrypts the H.264 video, AAC, AC-3 and E-AC-3 audio of each segment in-process. It
  needs no tool. The decrypted segment keeps its packets, and its PMT names the clear `stream_type` values. HEVC
  in MPEG-TS is not supported: a segment with no SAMPLE-AES `stream_type` stops the track with
  `<segment>: The MPEG-TS segment holds no SAMPLE-AES stream (stream types: <types>)`.
- **Packed audio:** unshackle decrypts the ADTS, AC-3 and E-AC-3 frames in-process. It needs no tool. Another
  frame stops the track with `<segment>: No ADTS, AC-3 or E-AC-3 frame at byte <offset> of the audio`.

The IV is the `IV` of the tag, else the media sequence number of the segment.

unshackle decrypts the segments of a track in parallel, on worker processes: one for each CPU core, at most 16, and
at most the [`--workers`](cli-reference.md) of the track. With
[`decrypt_segments`](../reference/configuration/drm.md#decrypt_segments) on (the default), each segment decrypts
as it arrives. Otherwise, the segments of each content key decrypt when the download ends. A track whose `EXT-X-KEY` changes, or
that has an `EXT-X-DISCONTINUITY`, always decrypts when the download ends.

A wrong content key decrypts to noise without an error, so unshackle checks the output. The output must keep at
least half the size of the segment, and FFmpeg must decode the first segment that each content key decrypts. A failed check
stops the track with `The SAMPLE-AES key does not decrypt <segment>`, and unshackle keeps no output file.

A SAMPLE-AES tag with a `KEYFORMAT` that a DRM plugin claims works on MPEG-TS and packed audio too
(see [DRM plugins](#drm-plugins)).

### ClearKey over CENC (W3C EME `org.w3.clearkey`)

The CENC ClearKey scheme is a proper licence flow, but the "licence server"
returns the keys as a JWK Set and not a DRM-wrapped blob. unshackle builds a W3C
EME request of the form:

```json
{"kids": ["<base64url-kid>", ...], "type": "temporary"}
```

It sends this to the manifest's licence URL (or to whatever a service's ClearKey
licence hook returns) and reads the JSON Web Key set back. You do not need a device
file. The decrypted file still goes through boltcutter, shaka-packager or mp4decrypt like any
other CENC track, so the `decryption` setting applies.

A DASH manifest can also give the KID of a ClearKey track with only the W3C common PSSH
(`urn:uuid:1077efec-c0b2-4d02-ace3-3c1e52e2fb4b`). The common PSSH can name KIDs for any DRM
system, so unshackle reads it as ClearKey (CENC) only when the manifest and the init segment
give no other DRM system. This scheme has no licence URL in the manifest, so the content key
must come from the service's ClearKey licence hook or from a key vault.

### ClearKey over a whole file (AES-CTR)

Some services encrypt one whole audio file with AES-128-CTR and give the content key and
the IV with the track. unshackle decrypts the file in-process after the download. There is
no device, no CDM and no licence challenge. The licence step of a download or of a `--skip-dl` run licenses
the content key, so `--list` asks for none. The IV, the length of the header in front of the media and the
signature the file must start with travel with the track list.

Over `--remote` the track list carries no content key. After the track selection the client asks the server
for the content key of each chosen track, and then it decrypts the file itself. The server licenses only for an
API key with the `server_cdm` grant for the service. Without it, or in a remote session on the server's device, the
track stops with one error before its download. A decrypted file with another
signature raises an error and stays encrypted. A decrypted file in a paged AAC container (`SpAC`) becomes an
`.m4a` file that declares HE-AACv2 and whose edit list removes the coder delay, so the file has the length of the
track. This needs [MP4Box](../getting-started/installation.md#recommended-and-optional-tools) on the machine that
decrypts, the client over `--remote`. Without it the file becomes one ADTS stream, which the mux step packs into
an `.m4a` file that keeps the coder delay.

The client must know this cipher as well as the server: a client without it drops the DRM entry without a
log and saves the encrypted file.

An export holds the content key of the cipher on the entry of its track, with the IV, the signature and the
length of the header, because the cipher has no key ID for the shared `keys` pool. An import decrypts the file
with that content key and sends no challenge. An export from an older unshackle holds no such entry.

## Widevine and PlayReady on the same title

A single manifest can advertise both Widevine and PlayReady. unshackle picks the CDM
per track: if a track needs a system that your loaded CDM cannot supply, it
transparently switches to the appropriate device for that track using your `cdm`
mapping. If it cannot find a matching device, it fails with a clear message such as:

```
Title needs a Widevine CDM but SOMESERVICE is configured with PlayReady.
```

Use the `cdm` mapping's [DRM-based selection](#advanced-selection-by-quality-drm-profile-or-client-kind)
to configure a device for each system. unshackle selects the right one per track
automatically.

### License both systems with `--all-drm`

By default a track licenses with one DRM system. `--all-drm` gets the content keys for
Widevine and for PlayReady on each track that offers both. Use it with `--skip-dl` and
`--export` to keep the content keys and the DRM init data of both systems. The two
systems can list different sets of KIDs, and unshackle keeps the content keys of both.

```shell
unshackle dl --skip-dl --all-drm --export EXAMPLE 81234567
```

- The `cdm` mapping must name a device for each system. A single device name, or `--cdm`,
  stops the run with an error that names the missing system.
- The order of the `widevine` and `playready` config keys in the `cdm` entry sets the order
  of the two systems, as in a run without the flag. Each track licenses first with the
  system of the first config key.
- A Key Vault is read first, as in a run without the flag. A DRM system sends a challenge
  only for a KID that no Key Vault and no earlier track of the run gave a content key
  for. When the first system returns all the KIDs of the second, the second sends no
  challenge.
- With `--cdm-only`, unshackle does not read the Key Vaults, and each DRM system sends one
  challenge for a set of KIDs in a run.
- A service with a Widevine licence function only gets the PlayReady challenge through that
  function. If its licence server refuses the challenge, that DRM system does not license.
- If one DRM system does not license, the title fails. With `--best-available` unshackle
  shows a warning and continues, if the other system gave the content key of the track.
  unshackle does not send the challenge again for the same KIDs in that run.
- A track gets its DRM systems from the manifest. For a DASH track or a direct URL,
  unshackle also reads the init segment for a system that the manifest does not carry.
- With `--cdm-only`, the service gets a challenge from each DRM system for each set of
  KIDs. A licence server that limits the request rate can answer `429`, and unshackle then
  tries again.

!!! note "Where `--all-drm` licenses one system only"
    - A service that gets a different manifest for each DRM system. unshackle shows a
      warning one time when a track offers one system only.
    - A service that fetched its playback for one DRM system and refuses the other. That
      system does not license, so the title fails unless you use `--best-available`.
    - An HLS playlist with only FairPlay key tags, for a service that defines the FairPlay
      route: the DRM system of the track's `drm_preference`, else of the configured CDM, licenses it.
    - A remote session that the server CDM licenses, and `unshackle import`. unshackle
      shows a warning and ignores the flag.
    - A service that licenses every encrypted track with one DRM plugin, when you give no
      plugin flag. unshackle shows a warning and ignores the flag.
    - A remote CDM that stores content keys can answer without a challenge to the service.

## DRM plugins

A DRM system that is not built in comes from a plugin. A plugin is a zip file or a folder that holds
one Python package. Put it in [`directories.plugins`](../reference/configuration/directories.md).
unshackle loads the plugins once per process, when `dl` reads its options or at the first DRM lookup, and never
from a peer or a URL.
Restart `unshackle serve` after you add or replace a plugin.

A plugin that does not load gives one warning that names its file and the full error. A track that needs that plugin
stops with `DRM plugin '<id>' failed to load: <reason>`, where `<id>` is the name of the folder or zip file.
The reason holds no path, because a remote client can read it. A track that needs a plugin that is not in the
folder stops with `No DRM plugin '<id>' is installed`. [`unshackle env check`](cli-reference.md#env-check) and the
[health of the server dashboard](../dev/rest-api/dashboard.md#health) show the version of each loaded plugin and the
reason of each plugin that did not load.

A plugin sets the facts of its system: its id, its label, how it gets the content key, and how it
decrypts. The service gives the content key of a plugin that holds its key. A plugin device licenses
a plugin that licenses locally, at the licence step of a download, after the vault lookup, as for a CDM
track: `--list` sends no licence, and `--vaults-only` and `--cdm-only` apply. A plugin decrypts each segment and then the merged file, or the
merged file once. The README of each plugin gives its device files, its tools and its limits.

- **The `dl` flag:** a plugin can give `dl` a flag of its own, `--<word>`, that makes the run license with the
  plugin. Put the flag before the service tag: `unshackle dl --<word> EXAMPLE <title>`. `dl --help` shows the flag
  only while unshackle loads the plugin. Without it, a local run stops with the flag as an unknown option. Over
  `--remote`, the run takes the flag when the server loads the plugin and the service on the server declares a
  licence path for it: the client then needs no plugin. `dl --help` does not show such a flag. A server that
  is not reachable leaves the flag an unknown option. A refused API key or an unknown server name stops the run
  with its own line. With the flag, `dl` loads the
  plugin device (the device that the `cdm` mapping names for the plugin, else the default device of the plugin)
  and no Widevine or PlayReady device. The load log names that device, or says
  `Licensing with the <label> DRM plugin` for a plugin with no device. A Widevine or PlayReady track of
  the run loads its device at its licence step. `--cdm <name>` still names a device of its own DRM system: a
  Widevine device licenses only the Widevine tracks of the run.

  The service must declare a licence path for the plugin. Without one, the run stops before the service starts with
  `<service> cannot license with the <label> DRM plugin`. Without the flag, a run behaves as before. To make the
  plugin the default of one service on the command line, set its word to `true` in
  [`services.<TAG>.dl`](../reference/configuration/services.md); `--no-<word>` turns that default off for one run.
  The global `dl` block does not take the word. A plugin whose word or `no-<word>` is already a `dl` option does not
  load.
  Over `--remote`, the client sends the request to the server, which refuses it with
  `No loaded DRM plugin with a dl flag has the id '<id>'` when it does not load that plugin. A REST download
  job takes the plugin id as `plugin_drm`, from its request body only: the job ignores a `plugin_drm` in `serve`
  or in `services.<TAG>.dl`. A REST request with `remote` can also name a plugin that the remote server lists for
  the service in `plugin_flags`, as `--remote` does, with no plugin on the server that relays the request.

  A service that licenses every encrypted track with one plugin needs no flag: each run of it licenses with that
  plugin and loads no Widevine or PlayReady device. When unshackle does not load that plugin, no device loads and
  no load line shows. Then a track of a local run stops with `No DRM plugin '<id>' is installed`, and a
  `--remote` run and an import get their content keys as before.

  With `--cdm-only` over `--remote`, a run of the flag, or of such a service, needs no device on this machine when
  its plugin licenses through the service: the server CDM licenses the plugin and sends the content keys. The
  client reads no key vault, but the key vault of the server can answer first. A content key from it that does not
  decode goes back to the server, which flags it and licenses again. When the server does not give
  the remote session its CDM, or the plugin needs a device and this machine has none, the run stops with
  `--cdm-only over --remote needs a local CDM for <TAG>`. A run with a plugin device licenses with that device.
- **Devices:** a plugin device file is `<name><suffix>`, with the suffix that the plugin sets. A plugin
  can carry its own device files and name a default device. unshackle looks for a device in
  `directories.wvds`, then in `directories.prds`, then in the device files of the plugin, so your own
  file comes first. A service that needs a plugin device gets the default device of the plugin when
  its [`cdm`](#selecting-which-device-to-use-the-cdm-config) entry names no device of that system.
  To use another device, name it under the plugin id in the `cdm` mapping, as you name a device
  under `widevine`.
- **Device file formats:** a plugin can add only a device file format for Widevine or PlayReady. It adds no DRM
  system, so no track, export or client names it. Its device is a Widevine or PlayReady device: name it in the
  `cdm` mapping as you name a `.wvd` or `.prd` device. The plugin id as a config key of an entry means
  `widevine` or `playready`. Over `--remote`, only the machine that uses the device needs the plugin.
- **Binaries:** a plugin can carry a binary for each OS and CPU, as `bin/<platform>/<name>`, with the
  SHA-256 of each binary in its `binaries.json`. The plugin gets it from
  `unshackle.core.plugins.bundled_tool(__name__, "<name>")`, which gives None when there is no binary
  for this machine. A plugin folder runs the binary in place. A zip cannot run a member, so unshackle
  extracts it once to `<directories.cache>/<plugin id>/<first 16 characters of the SHA-256>/`.
  A binary that does not match its SHA-256 does not run: unshackle logs one warning.
- **`--remote`:** the server and each client must load the same plugin, except a plugin that licenses through
  the service (see **Service licence**). When a client opens a
  remote session, it sends the id and the version of each plugin it loads. For a plugin device, it also sends
  the values of the device attributes that the plugin names (for example the security level), never a
  path or a device file. The server sends the plugin id, the KIDs, the label and the data that the
  plugin lets a peer carry; never a content key or a path. The server refuses a title with a track of
  a plugin that the client did not send with `This title needs the DRM plugin '<id>', which your
  unshackle did not load`, before it sends the track list. A client that sends no plugin list (an
  older unshackle) gets `This title needs the DRM plugin '<id>', and your unshackle sends no plugin
  list`.

  In a remote session that the client's device licenses, the service on the server reads the
  values that the client sent, so it picks the data that the client's device can license.
  In a remote session that uses the server CDM, the server licenses a plugin DRM that licenses locally
  with its own plugin device, under the licence cap of the API key, and stores the content key in its
  [key vaults](vaults.md). With `--cdm-only`, in a remote session
  that the client licenses, and for a track above the cap, the client licenses with its own plugin
  device. The plugin data can be bound to the device that the service on the server read, so a
  different client device can fail to read it.

  An API key with [`server_cdm_drm`](../reference/configuration/services.md) for a service gets a
  remote session that the client's device licenses, and the server licenses only the key tags of the
  named plugins that license through the service. Without that grant, a client leaves a track that only
  such a plugin licenses out of the selection with
  `Left out 1 FairPlay-only track: the server does not license this DRM for EXAMPLE in this remote session`.
  With `--cdm-only`, the client asks the server for no content key, so it leaves these tracks out too.
- **Key tags:** a plugin can license the HLS `EXT-X-KEY` tags whose `KEYFORMAT` it names, in fMP4 tracks,
  and `SAMPLE-AES` tags in MPEG-TS and packed-audio tracks. An MPEG-TS or packed-audio track has no init
  segment, so its content key has no key ID: unshackle never puts it in a key vault or the run cache, and
  decrypts the segments itself as for [SAMPLE-AES over HLS](#sample-aes-over-hls). An export holds it (see Export).
  Over `--remote`, the server licenses a `SAMPLE-AES` tag of such a track and sends the content key and the IV of
  its licence, so a client with no plugin decrypts it. The IV of the tag goes before the IV of the licence. Another
  method leaves the selection with one line. An import decrypts such a track with the content key and the IV
  in its export. An import whose export does not hold them stops with
  `Cannot license the <label> DRM of track <id> over --remote or an import`.

  unshackle uses such a tag when it can use no AES-128, Widevine or PlayReady tag of the track, or when
  the service sets the plugin id as the `drm_preference` of the track. A plugin can also name its DRM type, for
  example `FairPlay`. The content-key tree, the logs and, after the licence step, the REST track list then show
  that DRM type for the track.
- **Service licence:** a plugin that licenses key tags can license through the service: the service callback
  `get_<plugin id>_license` sends the challenge to the licence server, and the optional callback
  `get_<plugin id>_service_certificate` gives the plugin the certificate of the platform. A track that needs that
  callback leaves the selection when the service does not have it. Only the machine that runs the service
  licenses such a track.

  On the machine that runs the service, unshackle licenses each key tag before the
  download. The licence of a key tag gives one content key, so a later init segment under the same key tag with
  another key ID stops the track before the first segment with `No content key for KID <kid> of track <id>`.
  Two key tags that give one key ID two content keys also stop it before the first segment. A `METHOD=NONE`
  segment under the init segment of an encrypted segment stops the track with one line, as for the bridge.
- **Service licence over `--remote`:** the server licenses such a track in a server-CDM remote session, after
  its vaults and under the licence cap, with one licence for each pair of key tag and init segment key ID, and
  sends only the KIDs and the content keys. The server stores each content key in its [key vaults](vaults.md),
  so the next remote session gets it from there with no licence. A content key with a stand-in KID goes to no
  vault. The key ID of a pair is that of the `tenc` box of the init segment.
  When the `tenc` key ID is all zeros and the playlist has exactly one key tag of the plugin, the `pssh` boxes
  of the init segment name it. An init segment that names no key ID stops the track with
  `The init segment of track <id> names no Key ID for its <label> key tag`, as on the machine that runs the
  service, and two key tags that give one key ID two content keys stop it with one line.

  The client decrypts such a track whole, so an fMP4 track with a `METHOD=NONE` segment under an encrypted init segment also leaves
  the selection. The client decrypts with boltcutter, mp4decrypt or shaka-packager and needs no plugin. A track above the
  licence cap stops with one line, because the client cannot license it. In a remote session that the client's
  device licenses, the client leaves such a track out, unless the API key has `server_cdm_drm` for the plugin. An import uses the content keys of its export.
- **Export:** an export writes a plugin DRM under the plugin id, with the same fields as `--remote`.
  An import without the plugin stops with `Unknown DRM system '<id>' in the export`. For a plugin DRM that
  licenses through the service, the export writes its KIDs only, under its DRM type (for example `FairPlay`), or
  else under `cenckeys`. An import reads it without the plugin.
  A content key whose key ID is a stand-in, made from the URI of its key tag, goes under `x-unshackle`
  `stand_in_keys` with the IV of its licence, the key URI and the DRM type. It does not go in the shared
  `keys` pool, because other tools match that pool by the key ID of the media. An import reads the media
  playlist again and gives the content key and the IV to each track with a key tag of that URI. It then decrypts
  with no licence and no plugin. A stand-in content key that no key tag names is not used.
- **Whole-file cipher:** a plugin whose cipher is AES-128-CTR over the whole file of a track can declare
  that unshackle decrypts it as a [whole-file cipher](#clearkey-over-a-whole-file-aes-ctr). The service licenses
  it once, at the licence step. The track has no key ID, so no vault and no run cache gets its content key.
  Over `--remote` the track list carries the cipher with no content key, the server licenses it through the
  service under the licence cap, and a client with no plugin decrypts the file. An export holds the cipher with
  its content key, so an import needs no plugin either.
- **Decode check:** FFmpeg checks the content key of a plugin DRM that a plugin device or the service
  licenses after the merge, as for a vault key. A content key that does not decode stops the track (see
  [Vaults](vaults.md#wrong-keys-from-a-poisoned-vault)).

## Keys, vaults, and caching

Fetching a licence is comparatively slow and, for some services, rate-limited.
unshackle therefore resolves each key ID in this order before ever contacting a
licence server:

1. The content keys that a remote server gives over `--remote`, or that an export holds
   for `unshackle import`.
2. The content keys that the run already holds: from the service, or from an earlier track.
3. Your configured [key vaults](vaults.md).
4. Only if still missing, a licence from the CDM.

After a successful licence, unshackle writes the recovered keys back to all
configured vaults, so future downloads can skip the licence server.
[`--vaults-only`, `--cdm-only` and `--cdm`](cli-reference.md#drm-keys-decryption) change
this for one `dl` run.

An HLS playlist can change its `EXT-X-KEY` part-way. unshackle gets the content key of each Widevine or
PlayReady `EXT-X-KEY` tag of the wanted segments before it requests the first media segment. So a licence that
fails stops the track before the download starts. An `EXT-X-KEY` tag that comes back after another tag gets no
second licence.

The content-key tree under each DRM line shows where each content key came from:

| Line ends with | The content key came from |
|---|---|
| `from <vault>` | the local vault with that name, for example `from local SQLite`; over `--remote` it also wins when the server sent the same key |
| `from cache` | an earlier track of this run |
| `from CDM` | a licence from this machine's CDM |
| `from licence server` | a ClearKey licence |
| `from <DRM> plugin` | a licence from a [DRM plugin](#drm-plugins) |
| `from server CDM` | a licence from the server's CDM over `--remote` (`from server <DRM> plugin` for a plugin DRM) |
| `from server vault` | one of the server's vaults over `--remote`; the server does not tell which one |
| `from import` | the export file of `unshackle import` |

See [key vaults](vaults.md) for how to configure vault backends.

## Debugging DRM issues

A few configuration toggles help when a title will not decrypt: `debug`, `debug_keys` (logs
the content keys) and `debug_requests` (logs each HTTP request, see
[Debugging HTTP traffic](troubleshooting.md#debug-requests)). Their defaults and effects are in
the [logging and debug reference](../reference/configuration/misc.md#logging-privacy-debug).

```yaml title="unshackle.yaml"
debug_keys: true
debug_requests: true
```

!!! warning "Keys and paths in logs"
    When you enable key logging, unshackle writes content keys (`KID:KEY`) to the logs.
    Treat those logs as sensitive. The unrelated `redact_paths` option (default
    `true`) masks local directory paths in log output.

## See also

- [CLI reference](cli-reference.md#drm-keys-decryption): the DRM-related flags of the `dl` command.
- [Key vaults](vaults.md): caching content keys across downloads.
- [Configuration](../reference/configuration/index.md): the full `unshackle.yaml` reference.
- [Dependencies](../getting-started/installation.md): installing shaka-packager and mp4decrypt.
