# DRM & CDM { #drm-cdm }

These are the config keys. For concepts, device provisioning, and the `wvd`/`prd` commands see
the [DRM & CDM guide](../../guide/drm-and-cdm.md). Device files themselves live in
[`directories.wvds`](directories.md) (`.wvd`) and `directories.prds` (`.prd`).

## `cdm`

- **Type:** `dict` &nbsp;·&nbsp; **Default:** `{}`

Maps a service tag to the CDM (Widevine/PlayReady device) to use, with a `default` fallback.
Resolution is case-insensitive: an override (`dl --cdm <name>`, or the `cdm` field of an API
job) wins, then the per-service entry, then `default`. An override pins one device for the whole
run and skips any quality or Widevine/PlayReady sub-entries.

Over `--remote`, an override also makes your device license the remote session, not the server
CDM. A per-service entry does the same when it names a device without a quality: a device name,
a `widevine` or `playready` sub-entry, or a profile or `default` sub-entry. A per-service entry
that selects only by quality, or only for a different profile, loads no device when the run
starts. When `server_cdm` is unset, unshackle then shows a warning, and the server decides who
licenses the remote session.
On a server, an API key can replace the entry for a service with its own (see
[`serve`](services.md#serve)).
With only the top-level `default` entry, the server CDM licenses when the API key has it. Set
`server_cdm: true` on the server entry to keep a per-service entry for local runs only. Its device
then licenses only a track that the server refuses or fails to license. See
[`remote_services`](services.md#remote_services).

```yaml
cdm:
  default: chromecdm_l3
  EXAMPLE2: android_l1
```

A value may also be a **nested dict** for advanced selection by quality, DRM system, or
profile:

```yaml
cdm:
  EXAMPLE1:
    ">=1080": android_l1        # by track height
    "<1080": chromecdm_l3
    widevine: android_l1        # by DRM system
    playready: sl3000
    default: chromecdm_l3
```

Quality keys can hold `1080`, `>=1080`, `>720`, `<=576`, `<480` style comparisons. A number key
is a quality key with or without quotes: `1080:` and `"1080":` are the same key, and a number key is
never a client kind. DRM keys are `widevine` / `playready`. unshackle matches the quality keys first, but only when a video
height is known. If the value is still a dict after that, unshackle uses
`widevine`/`playready` when present, or else the credential profile name, then the client kind of
the service, then `default`.

A service that can use two APIs, such as a TV API with a device login and a web API with cookies,
can report the API it uses in its `cdm_client` attribute. That client kind then selects a config key
of the entry with no `--profile`:

```yaml
cdm:
  EXAMPLE1:
    tv: android_l1
    web: chromecdm_l3
    default: chromecdm_l3
```

When `dl` loads the device, a `--profile` that the entry has comes before the client kind, and
`--cdm` comes before both. A client kind matches a config key without regard to case. A client kind
that is not in `cdm_clients` (below), such as a profile name or a quality key, counts as no client
kind. When the service reports a quality key, or a client kind that the entry does not list, unshackle
logs one warning for each run, or for each remote session on a server. A client kind that the entry does not have gets `default`. With no `default` and no top-level `default`, the
licence stops with an error that names the service and the client kind.

An entry with `widevine` or `playready` keys ignores the client kind. `dl` reads the client kind before and after
`authenticate()` and after each `get_tracks()`, and logs the device that it loads for it. A
service that reads `ctx.obj.cdm` sets the client kind before it reads the device.

Before the service starts, unshackle gives it the client kinds of the entry in `cdm_clients`, in
lower case. These are the config keys that are not `widevine`, `playready`, a plugin id, a
quality key or `default`, and that name a device. unshackle leaves out a key that is a profile name of
the `credentials` entry of the service, and a client kind under a quality key. With `--cdm`, the list
is empty. A service can read the list to select its API, and then set the
client kind of that API. For the entry above, `cdm_clients` is `("tv", "web")`.

Over `--remote`, the service runs on the server, and the entry that licenses gives the client kinds:

- In a remote session that the server CDM licenses, the service gets the client kinds of the server
  entry for the service. An API key with its own [`cdm`](services.md#serve) entry for the service
  gets the client kinds of that entry. The licence reads the client kind of the service when it
  licenses, and it ignores the profile. A client kind that the entry does not have gets the `default`
  of the entry, else the top-level `default` of the server.
- In a remote session that your own device licenses, `dl` sends the client kinds of your own entry
  when it opens the remote session, and the service on the server gets them. The server sends the
  client kind of the service with the tracks of each title, and `dl` loads the device of your entry
  for it before it licenses that title. The remote session starts on the `default` of your entry, so
  your entry needs a `default`.

In a remote session that the server CDM licenses, the server reads the client kind of the service at
the same points as `dl`, and the service reads the device of that kind in `ctx.obj.cdm`. In a
remote session that your own device licenses, `ctx.obj.cdm` on the server stays the device that the
remote session started with.

When an entry holds `widevine` and `playready`, their order sets which device unshackle loads
first. A track that offers the two DRM systems licenses with that system. A track that offers
only the other system uses the other device. A `widevine` / `playready` dict in a quality key
does not set the order.

On a server, an entry that holds `widevine` and `playready` gives a remote session the server CDM
of the DRM system of the client's local CDM. The service then makes its manifest for that system,
so the client's vault keys and its own device apply to the tracks. A client with no local CDM gets
the device that the entry lists first. A service option that runs the remote session on the server's
device, such as a server-identity flag, gets the device that the entry lists first, whatever the
client's local CDM.

On a server, the tallest height in the client's `-q` selects one quality key of the service's entry when
a remote session starts. The value of that quality key takes the place of the whole entry until the
remote session ends: the service uses its device, and that device licenses every track. The server then
does not use the `widevine` and `playready` keys beside it. To have a device of each DRM system at that
height, give the quality key a dict of the two. Only a service that asks for a device of another DRM
system itself, as for a DRM plugin, gets it from the rest of the entry.

With no `-q`, or with no quality key for the height, a remote session reads the entry as if it had no
quality keys. When the height in a quality key is not a whole number, the server logs a warning at
startup or reload, and remote sessions ignore the quality keys of that entry.

A quality key can also hold a dict of `widevine` / `playready` devices, and so can the
top-level `default` entry:

```yaml
cdm:
  default:
    widevine: chromecdm_l3
    playready: sl2000
  EXAMPLE1:
    ">=1080": { widevine: android_l1, playready: sl3000 }
    "<1080": { widevine: chromecdm_l3, playready: sl2000 }
```

A quality key that holds one device name applies to both DRM systems. When a track needs the
other system, unshackle uses the `widevine` / `playready` config key of the entry. `dl --all-drm`
needs a device for each system from one of these shapes.

unshackle finds the resolved name in [`remote_cdm`](#remote_cdm) by `name` first. If no entry
matches, unshackle loads it as a local device file, in this order: `<name>.prd` in
`directories.prds`, `<name>.prd` in `directories.wvds`, then `<name>.wvd` in
`directories.wvds`, then a device file of a DRM plugin, `<name><suffix>` in `directories.wvds` or
`directories.prds`, then in the device files of the plugin. A service that needs a plugin device gets
the default device of the plugin when its entry names no device of that system. A plugin can also add
only a device file format for Widevine or PlayReady. unshackle finds such a device in the same order, and it counts as
a Widevine or PlayReady device.

## `remote_cdm`

- **Type:** `list[dict]` &nbsp;·&nbsp; **Default:** `[]`

A list of remote CDM definitions. unshackle matches each entry by its `name` (referenced from
[`cdm`](#cdm)), and its `type` selects the backend:

| `type` | Backend | Key fields |
|--------|---------|-----------|
| `decrypt_labs` | Decrypt Labs KeyXtractor | `host`, `device_name`, `secret` ([fields](#remote-cdm-decrypt-labs)) |
| `custom_api` | Fully YAML-configurable remote API | `host` (required), `device`, `auth`, `endpoints`, `request_mapping`, `response_mapping`, `timeout` ([fields](#remote-cdm-custom-api)) |
| *(none)*, `Device Type: PLAYREADY` | pyplayready `RemoteCdm` | `host`, `secret`, `device_name`, `security_level` (default 3000) |
| *(none)*, otherwise | pywidevine `RemoteCdm` | `host`, `secret`, `device_name`, `device_type`, `system_id`, `security_level` (default 3000) |

```yaml
remote_cdm:
  - name: keyxtractor
    type: decrypt_labs
    device_name: L1
  - name: my_wv_server
    host: https://cdm.example.com
    secret: s3cr3t
    device_name: android_l1
    device_type: ANDROID
    system_id: 26830
    security_level: 1
```

For the two pywidevine/pyplayready backends, field names are read case-insensitively in both
styles: `Device Type`/`device_type`, `System ID`/`system_id`, `Security Level`/`security_level`,
`Host`/`host`, `Secret`/`secret`, `Device Name`/`device_name`.

!!! note "Serve APIs behind a proxy"
    unshackle does not send upstream's `HEAD` request or examine the `Server` response
    header, so the server can operate behind a reverse proxy or a CDN that removes or
    changes that header. Thus a `host` that is not a serve API fails at the first licence
    request, not when unshackle loads the CDM.

!!! note "Redirects to another host"
    For each remote CDM type, unshackle sends no API key or `secret` on a redirect to a
    different host, port or scheme, except from `http` to `https` on the default ports. It refuses
    an HTTP 307 or 308 to such a host when the request has a body, as a challenge does.
    Set `host` to the final address.

!!! warning "PlayReady `host` needs a `/playready` suffix"
    pyplayready's `RemoteCdm` treats `host` as a base URL and appends its own endpoint paths,
    so a PlayReady entry's `host` must include the trailing `/playready` segment (for example
    `https://cdm.example.com/playready`). Without it the server returns `404` rather than a
    configuration error.

### `decrypt_labs` fields { #remote-cdm-decrypt-labs }

| Field | Default | Notes |
|-------|---------|-------|
| `host` | `https://keyxtractor.decryptlabs.com` | |
| `device_name` | `ChromeCDM` | `ChromeCDM`, `L1`, `L2`, `L3` (Widevine) or `SL2`, `SL3` (PlayReady). The host decides which of these names it serves. |
| `secret` | from [`decrypt_labs_api_key`](misc.md#external-api-keys) | Sent as the `decrypt-labs-api-key` header. An error is raised if neither is set. |
| `system_id` | `26830` (Widevine), `0` (PlayReady) | |
| `security_level` | Widevine `3`; PlayReady `2000` for `SL2`, else `3000` | |

unshackle uses PlayReady mode when `device_type` is `PLAYREADY` or `device_name` starts with `SL`.

### `custom_api` fields { #remote-cdm-custom-api }

| Field | Type | Notes |
|-------|------|-------|
| `host` | str | Required. Base URL of the API. |
| `device` | dict | `name`, `type` (`CHROME`, `ANDROID`, `PLAYREADY`), `system_id`, `security_level` |
| `auth` | dict | `type` (default `header`): `header` uses `header_name` (default `Authorization`) and `key`; `bearer` uses `bearer_token` or `key`; `basic` uses `username` and `password`. `custom_headers` is merged in for any type. |
| `endpoints` | dict | `get_request` and `decrypt_response`, each `{path, method, timeout}` |
| `request_mapping` | dict | Per endpoint: `param_names`, `static_params`, `conditional_params`, `transforms`, `nested_params`, `exclude_params` |
| `response_mapping` | dict | Per endpoint: `fields`, `transforms`, `response_types`, `success_conditions`, `error_fields`, `key_fields` |
| `legacy` | dict | Legacy mode options. |
| `timeout` | int | Default `30`. Request timeout in seconds. |

Transforms cover base64/hex/JSON encoding and `kid:key` parsing. unshackle uses PlayReady mode
when `device.type` is `PLAYREADY` or the device name is `SL2`/`SL3`.

```yaml
remote_cdm:
  - name: my_custom
    type: custom_api
    host: https://cdm.example.com
    device:
      name: ChromeCDM
      type: CHROME
      system_id: 26830
      security_level: 3
    auth:
      type: bearer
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

## `decryption`

- **Type:** `str` or `dict` &nbsp;·&nbsp; **Default:** `"boltcutter"`

Selects the tool that physically decrypts CENC-encrypted tracks. unshackle compares the value
case-insensitively. `"boltcutter"` selects boltcutter, the downloader that unshackle installs,
which decrypts the fragments of a track on all CPU cores. `"mp4decrypt"` selects Bento4's
mp4decrypt, and **anything else** (including `"shaka"`) selects shaka-packager. When the value is
a dict, unshackle compares the service tag case-insensitively and uses the `default` entry as the
fallback.

unshackle decrypts HLS AES-128 ClearKey in-process and ignores this setting. The exception is
an HLS AES-128 track with [`merge_segments`](download.md#merge_segments) and
[`decrypt_segments`](#decrypt_segments) on: with `boltcutter`, boltcutter decrypts its
segments during the download.

boltcutter decrypts a fragmented MP4 (DASH, HLS fMP4 and ISM) with the `cenc`, `cens`, `cbc1`
or `cbcs` scheme. It refuses a track that it cannot decrypt with certainty: an MP4 with no
fragments, WebM, another scheme, a KID with no content key, or boxes that do not add up. A refusal
leaves the encrypted file as it was, with no partial output. unshackle then decrypts that track with
the tool that `shaka` selects, and writes the reason to the debug log.

With `shaka`, unshackle decrypts a stereoscopic 3D (MV-HEVC) track with mp4decrypt.
shaka-packager refuses its Dolby Vision configuration (version 3), and before v3.5.0 it also drops
the boxes of the second view.

A fragment of a DASH, HLS or ISM track can name a KID of its own, in a `seig` sample group (as content
key rotation does) or in its PIFF sample encryption box. boltcutter decrypts such a fragment, whatever
`decryption` says, because mp4decrypt and shaka-packager use the content key of the track for it and
report no error. The track stops with an error that names the KID when boltcutter cannot decrypt the
fragment, or when no content key for that KID is available.

With `shaka`, unshackle also uses mp4decrypt for a fragmented track whose first `moof` gives a
base data offset in its `tfhd` or has a `trun` with no data offset, as `MP4Box -frag` writes.
shaka-packager reads every sample offset from the start of the `moof`, so it writes noise for
such a track.

mp4decrypt finds a content key by the KID in the first `sinf` box of the track. When that box
has no CENC `tenc` (for example, a PIFF `sinf` before the CENC one), unshackle also gives
mp4decrypt the content key of that KID by track ID. When mp4decrypt copies a track through
still encrypted, unshackle decrypts it again with shaka-packager and logs a warning. This
retry needs shaka-packager installed.

mp4decrypt reads only MP4. With `mp4decrypt`, unshackle decrypts a WebM track with shaka-packager, which must
be installed, and shows one line for the track.

=== "Global"

    ```yaml
    decryption: boltcutter
    ```

=== "Per-service"

    ```yaml
    decryption:
      default: boltcutter
      EXAMPLE1: mp4decrypt
    ```

## `decrypt_segments`

- **Type:** `bool` &nbsp;·&nbsp; **Default:** `true`

Decrypts each fragmented MP4 segment as it arrives, instead of decrypting the whole track
after the download ends. The decryption runs during the download, so the wait after the last
segment goes away. The video and audio data is the same either way. Set it to `false` to decrypt the
whole track after the download.

With `mp4decrypt`, each segment starts one process. A 4K track with large segments gets faster, but a
track with many small segments can get slower. On Windows, 901 segments of 64 KB took 2 s longer.

This works with `mp4decrypt` and `boltcutter`. Set [`decryption`](#decryption) to one of them
for the service (or as the default); with `shaka` the option has no effect on a CENC track, because
shaka-packager cannot decrypt a segment without its init segment. `boltcutter` decrypts the
segments only when [`merge_segments`](download.md#merge_segments) is on too: the segments then
go into the output decrypted, with no segment file and no "Decrypting" step. A segment that it
refuses sends the whole track back to the download and the whole-file decryption. It applies to DASH tracks and to HLS
tracks that use one init segment, one `EXT-X-KEY` and no `EXT-X-DISCONTINUITY`. With `boltcutter`, it also
applies to an HLS video with `EXT-X-DISCONTINUITY` that [`merge_segments`](download.md#merge_segments) merges
during the download.
A multi-period DASH track whose content key changes at a period keeps the whole-file decryption for each
run of periods with one content key.
A DASH track that is one MP4 file with a `SegmentBase@indexRange` also decrypts during the download with
`boltcutter`. unshackle reads the `sidx` box and requests the file in ranges of about 16 MiB. Each range is a
segment file on disk until boltcutter decrypts it into the output, so the disk writes the track twice, as with the
whole-file decryption. The connections of the track follow [`adaptive_workers`](download.md#dl) and never go below
`workers`. When a range fails on the network after its retries, or boltcutter refuses to decrypt it, the track
downloads again in one pass. These tracks download in one pass and keep the whole-file decryption:

- a file smaller than 64 MiB, or with fewer ranges than workers
- a file whose `sidx` box does not cover it to its end, points at more `sidx` boxes, or has a subsegment of
  more than 64 MiB
- a file whose first fragment gives a base data offset in its `tfhd` or has a `trun` with no data offset
- each track of a run with `--workers 1` or a [speed limit](download.md#dl)

The option applies to ISM tracks with `boltcutter` only. An ISM track keeps the whole-file decryption
when its first fragment gives a base data offset in its `tfhd` or has a `trun` with no data
offset, because boltcutter cannot place such samples in one segment. Every other
track keeps the whole-file decryption, and so does a track whose init segment mp4decrypt
cannot key by KID when no content key has that KID. With `mp4decrypt`, a
WebM track also keeps the whole-file decryption.

HLS AES-128 also decrypts each segment as it arrives. When boltcutter does not decrypt the track (for example, because
it has an `EXT-X-DISCONTINUITY`), unshackle decrypts the segments in-process, on up to 16 threads, whatever
`decryption` says. That applies to video, and to audio with an init segment, when each `EXT-X-KEY` in use is AES-128
or `NONE`. Every other AES-128 track decrypts after the download, one segment at a time.

SAMPLE-AES over HLS ([MPEG-TS and packed audio](../../guide/drm-and-cdm.md#sample-aes-over-hls)) also decrypts
each segment as it arrives, with no tool and whatever `decryption` says, on a track with one `EXT-X-KEY` and no
`EXT-X-DISCONTINUITY`.

A DRM plugin that decrypts each segment does so as the segments arrive, whatever this option
and `decryption` say, on an HLS track with no `EXT-X-DISCONTINUITY`. The plugin then runs its
fix on the merged file once.

With [`continue_downloads`](download.md#continue_downloads) on, a failed track keeps its
decrypted segments, and the next download reuses them when it has the same content key.

When the check after the download finds that a content key from a key vault is wrong, unshackle flags the
KID:KEY as bad, gets another content key, and downloads the track again in the same run. Whole-file
decryption keeps the ciphertext, so it needs no second download. With a DRM plugin that decrypts each
segment, a wrong content key stops the track, and the next run skips the flagged pair. See
[Key vaults](../../guide/vaults.md#wrong-keys-from-a-poisoned-vault).

```yaml title="Decrypt after the download"
decrypt_segments: false
```
