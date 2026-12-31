"""The remote session protocol: the routes, login states, error codes and message shapes of client and server.

``dl --remote`` (:mod:`unshackle.core.remote_service`) and the server (:mod:`unshackle.core.api`) both read this
record. Titles, tracks and DRM keep the form of :mod:`unshackle.core.wire`, and ``dl_params`` that of
:mod:`unshackle.core.dl_options`. Every name and value here is on the wire.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from enum import Enum, StrEnum
from typing import Any, NotRequired, TypedDict, TypeVar

HEALTH_ROUTE = "/api/health"
SERVICES_ROUTE = "/api/services"
NO_HELP = ("help", "0")
"""The query item of a ``SERVICES_ROUTE`` list without the help texts, which a run that shows no help asks for."""
SEARCH_ROUTE = "/api/search"
SESSION_CREATE_ROUTE = "/api/session/create"
SESSION_ROUTE = "/api/session/{session_id}"
TITLES_ROUTE = SESSION_ROUTE + "/titles"
TRACKS_ROUTE = SESSION_ROUTE + "/tracks"
SEGMENTS_ROUTE = SESSION_ROUTE + "/segments"
SEGMENT_FILTER_ROUTE = SESSION_ROUTE + "/segment_filter"
LICENSE_ROUTE = SESSION_ROUTE + "/license"
KEYS_ROUTE = SESSION_ROUTE + "/keys"
BAD_KEY_ROUTE = SESSION_ROUTE + "/keys/bad"
CHANNEL_ROUTE = SESSION_ROUTE + "/channel"

CHANNEL_SESSION_GONE = 4404
"""The close code of a session channel whose remote session the server removed: deleted, expired, evicted or stopped."""


class AuthStatus(StrEnum):
    """Authentication lifecycle states for a remote session, as the ``status`` of a session channel message."""

    AUTHENTICATING = "authenticating"
    AUTHENTICATED = "authenticated"
    FAILED = "failed"


class APIErrorCode(str, Enum):
    """Standard API error codes for programmatic error handling."""

    INVALID_INPUT = "INVALID_INPUT"
    INVALID_SERVICE = "INVALID_SERVICE"
    INVALID_PROXY = "INVALID_PROXY"
    INVALID_PARAMETERS = "INVALID_PARAMETERS"

    AUTH_FAILED = "AUTH_FAILED"
    FORBIDDEN = "FORBIDDEN"
    CLIENT_OUTDATED = "CLIENT_OUTDATED"
    SERVER_CDM_CAPPED = "SERVER_CDM_CAPPED"
    GEOFENCE = "GEOFENCE"

    NOT_FOUND = "NOT_FOUND"
    NO_CONTENT = "NO_CONTENT"
    JOB_NOT_FOUND = "JOB_NOT_FOUND"
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    TRACK_NOT_FOUND = "TRACK_NOT_FOUND"

    CONFLICT = "CONFLICT"

    RATE_LIMITED = "RATE_LIMITED"

    INTERNAL_ERROR = "INTERNAL_ERROR"
    SERVICE_ERROR = "SERVICE_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"
    DRM_ERROR = "DRM_ERROR"
    DOWNLOAD_ERROR = "DOWNLOAD_ERROR"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    SERVER_DRAINING = "SERVER_DRAINING"
    WORKER_ERROR = "WORKER_ERROR"


E = TypeVar("E", bound=BaseException)


def cap_note(cap: int) -> str:
    """The sentence that names a ``server_cdm_max_height`` cap, on the server and on the client."""
    return f"The server CDM licenses up to {cap}p for this API key"


def coded(exc: E, code: APIErrorCode) -> E:
    """``exc`` with the API error code that ``categorize_exception`` reports for it, whatever its message says."""
    exc.error_code = code  # type: ignore[attr-defined]
    return exc


class ClientErrorKind(StrEnum):
    """The error kinds a remote client gives a failure of its own. The server never sends them.

    They share a namespace with :class:`APIErrorCode`, because ``RemoteError.kind`` holds either one.
    """

    CONNECT = "CONNECT"
    TIMEOUT = "TIMEOUT"
    AUTH = "AUTH"
    TUNNEL_CLOSED = "TUNNEL_CLOSED"
    GRANTS_CHANGED = "GRANTS_CHANGED"
    UNKNOWN = "UNKNOWN"


class ClientLogin(TypedDict, total=False):
    """The login material a client sends with a remote session or a search."""

    credentials: dict[str, Any]
    cookies: str
    cache: dict[str, str]
    cache_text: dict[str, str]


class ClientInfo(TypedDict):
    """What a client tells the server about itself, for the server's logs."""

    version: str
    code_hash: str | None
    platform: str
    argv: str


DEVICE_FACT_TYPES = (str, int, float, bool, type(None))


def is_preference(value: Any) -> bool:
    """True for a value that a remote client sends in its ``preferences`` block: a string, a number or a boolean."""
    return isinstance(value, (str, int, bool)) or (isinstance(value, float) and math.isfinite(value))


class ClientPlugin(TypedDict, total=False):
    """A DRM plugin of a remote client: its version, and the facts of the plugin device the client licenses with."""

    version: str
    device: dict[str, Any]


class SessionCreate(ClientLogin, total=False):
    """The body of a remote session creation."""

    service: str
    title_id: str
    session_id: str
    profile: str
    service_params: dict[str, Any]
    season: Any
    episode: Any
    part: Any
    wanted: Any
    proxy: str | None
    no_proxy: bool
    client_region: str
    proxy_region: str
    server_cdm: bool
    cdm_type: str
    cdm_security_level: int
    cdm_system_id: int
    cdm_device_type: str
    service_config: dict[str, Any]
    range_: list[str]
    vcodec: list[str]
    quality: list[int]
    best_available: bool
    generate_dv: bool
    dl_params: dict[str, Any]
    plugins: dict[str, ClientPlugin]
    cdm_clients: list[str]
    client: ClientInfo


class SessionCreated(TypedDict, total=False):
    """The reply to a remote session creation."""

    session_id: str
    service: str
    status: str
    server_account: bool
    server_cdm: bool
    server_cdm_max_height: int | None
    server_vault: bool
    server_device: bool
    server_keyformats: list[str]


class Licensor(StrEnum):
    """Who licenses a remote session."""

    SERVER_CDM = "server_cdm"
    """The server's device licenses live, up to the licence cap."""
    CLIENT_DEVICE = "client_device"
    """The client's own device licenses, and the service sees a stand-in for it."""
    LENT_DEVICE = "lent_device"
    """The client's stand-in lent the server's device to the service, so the keys come only from a vault."""
    NO_DEVICE = "no_device"
    """No server CDM, and no client device that the service can see."""


@dataclass(frozen=True)
class LicensingMode:
    """Who licenses a remote session, its licence cap and its access to the server vault, fixed at session create.

    Only a client-device session, lent or not, can read the server vault. ``served`` names the EXT-X-KEY KEYFORMAT
    values whose tags the server still licenses through the service in a client-device session with the server vault,
    for an API key whose ``server_cdm_drm`` names the DRM plugins of the service. On the wire it is the fields
    ``server_cdm``, ``server_cdm_max_height``, ``server_vault``, ``server_device`` and ``server_keyformats``.
    """

    licensor: Licensor
    max_height: int | None = None
    server_vault: bool = False
    served: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.server_vault and not self.client_device:
            raise ValueError(f"A {self.licensor} session cannot read the server vault")
        if self.served and not (self.licensor is Licensor.CLIENT_DEVICE and self.server_vault):
            raise ValueError(f"A {self.licensor} session without the server vault has no server licence of a key tag")

    @classmethod
    def from_created(cls, reply: SessionCreated) -> LicensingMode:
        """The mode that the reply to a remote session creation gives."""
        vault = bool(reply.get("server_vault"))
        if reply.get("server_device"):
            return cls(Licensor.LENT_DEVICE, reply.get("server_cdm_max_height"), vault)
        if reply.get("server_cdm"):
            return cls(Licensor.SERVER_CDM, reply.get("server_cdm_max_height"))
        served = frozenset(reply.get("server_keyformats") or ()) if vault else frozenset()
        return cls(Licensor.CLIENT_DEVICE, reply.get("server_cdm_max_height"), vault, served)

    def created_fields(self) -> SessionCreated:
        """The licensing fields of the reply to a remote session creation; ``server_keyformats`` only when it serves some."""
        fields = SessionCreated(
            server_cdm=self.server_cdm,
            server_cdm_max_height=self.max_height,
            server_vault=self.server_vault,
            server_device=self.server_device,
        )
        if self.served:
            fields["server_keyformats"] = sorted(self.served)
        return fields

    def lent(self) -> LicensingMode:
        """This client-device mode after the service took the server's device in its place, which licenses nothing live."""
        if self.licensor is not Licensor.CLIENT_DEVICE:
            raise ValueError(f"A {self.licensor} session has no client device to lend the server's device")
        return replace(self, licensor=Licensor.LENT_DEVICE, served=frozenset())

    @property
    def server_cdm(self) -> bool:
        """True when the server's device can license live."""
        return self.licensor is Licensor.SERVER_CDM

    @property
    def server_device(self) -> bool:
        """True when the service runs on the server's lent device."""
        return self.licensor is Licensor.LENT_DEVICE

    @property
    def client_device(self) -> bool:
        """True when the service gets the stand-in for the client's device, lent or not."""
        return self.licensor in (Licensor.CLIENT_DEVICE, Licensor.LENT_DEVICE)

    @property
    def client_identity(self) -> bool:
        """True when the device identity that the service builds is the client's own."""
        return self.licensor is Licensor.CLIENT_DEVICE

    @property
    def vault_only(self) -> bool:
        """True when the server keys come only from a vault, so both DRM systems are candidates."""
        return not self.server_cdm

    @property
    def keys_from_server(self) -> bool:
        """True when dl takes the content keys from the server and not from the challenge relay."""
        return self.licensor in (Licensor.SERVER_CDM, Licensor.LENT_DEVICE)

    @property
    def reads_server_keys(self) -> bool:
        """True when the client asks the server for keys: its CDM licenses, or the API key reads the server vault."""
        return self.server_cdm or self.server_vault

    @property
    def vault_first(self) -> bool:
        """True when the server vault answers before the client's own device licenses."""
        return self.licensor is Licensor.CLIENT_DEVICE and self.server_vault

    @property
    def local_vaults_only(self) -> bool:
        """True for a lent-device session whose API key cannot read the server vault."""
        return self.server_device and not self.server_vault


class TracksRequest(TypedDict):
    title_id: str


class TracksReply(TypedDict, total=False):
    """The remote session fields of a tracks reply, beside the title, tracks and chapters in the form of ``core.wire``.

    ``carried_keyformats`` names the EXT-X-KEY KEYFORMAT values whose tags the server licenses for the remote session.
    ``cdm_client`` is the ``cdm_client`` of the service on the server, sent when it has one.
    """

    session_headers: dict[str, str]
    session_cookies: dict[str, str]
    session_cookie_jar: list[dict[str, Any]]
    server_cdm_type: str
    fairplay_bridge: bool
    carried_keyformats: list[str]
    license_first: bool
    cdm_client: str


class SegmentsRequest(TypedDict):
    track_ids: list[str]


class SegmentFilterRequest(TypedDict):
    track_id: str


class SegmentFilterReply(TypedDict):
    """The segment URIs to skip; None when the track has no segment filter."""

    unwanted: list[str] | None


class LicenseRequest(TypedDict, total=False):
    """A licence relay (``challenge``), a certificate request, or a server CDM key request (``mode`` server_cdm)."""

    track_id: str
    track_ids: list[str]
    challenge: str
    drm_type: str
    mode: str
    pssh: str
    kid: str
    is_certificate: bool


class LicenseReply(TypedDict, total=False):
    """A licence, a certificate, or the content keys of the server CDM.

    ``keys`` maps KID to content key for one ``track_id``, and track id to that map for ``track_ids``. A licence relay
    has it only when the licence callback of the service wrote content keys on the DRM of the track. A capped
    track gets no content keys: ``capped_tracks`` holds its refusal details, ``reason`` and ``max_height``.
    ``file_keys`` maps track id to the content key the server licensed for a track's whole-file cipher.
    ``bridge_kids`` maps the id of a FairPlay-only track that the server licensed through the bridge to the KIDs of
    its init segments. ``drm_type`` names the CDM system that licensed, or for a plugin DRM its DRM type; ``drm_types``
    maps track id to either. ``failed_tracks`` maps the id of a track whose DRM only the server licenses, and which it
    could not license, to the one line that stops the client. ``key_ivs`` maps the id of a track whose ``keys`` hold a
    stand-in KID (of a ``SAMPLE-AES`` EXT-X-KEY tag with no init segment, or of a tag over an init segment with a
    placeholder Key ID) to the IV the licence gave for each such KID, or None.
    """

    license: str | None
    keys: dict[str, Any]
    file_keys: dict[str, str]
    bridge_kids: dict[str, list[str]]
    vault_keys: list[str]
    clear_tracks: list[str]
    drm_type: str
    drm_types: dict[str, str]
    capped_tracks: dict[str, dict[str, Any]]
    failed_tracks: dict[str, str]
    key_ivs: dict[str, dict[str, str | None]]


def is_key_pair(kid: Any, key: Any) -> bool:
    """True when ``kid`` and ``key`` are the hex text of a KID and a content key that is not the null key."""
    return key != "0" * 32 and all(isinstance(t, str) and re.fullmatch("[0-9a-fA-F]{32}", t) for t in (kid, key))


class BadKeyReport(TypedDict):
    kid: str
    key: str


class TrackKeys(TypedDict):
    track_id: str
    keys: dict[str, str]


class PairingPanel(TypedDict):
    """Label and value rows that a client with a terminal draws as a panel under ``title``; the text has them too.

    ``prompt`` is the prompt without the rows, for a client that draws the panel above it.
    """

    title: str
    rows: dict[str, str]
    prompt: NotRequired[str]


class LogRecord(TypedDict):
    """One service log record; ``qr`` is the text of a QR code the client draws below the message."""

    seq: int
    level: str
    message: str
    ts: float
    qr: NotRequired[str]
    panel: NotRequired[PairingPanel]


class TitlesReply(TypedDict):
    """The titles of a remote session, each in the form of ``core.wire``; ``collection`` only for a music collection."""

    session_id: str
    titles: list[dict[str, Any]]
    collection: NotRequired[dict[str, Any]]


class SessionClosed(TypedDict, total=False):
    """The reply to a closed remote session, with the service cache files that changed while it ran."""

    status: str
    cache: dict[str, str]


class ChannelMessage(StrEnum):
    """The ``type`` of a remote session channel message. The server sends each type except ``answer``, which the client sends."""

    PROMPT = "prompt"
    CDM_CALL = "cdm_call"
    LOG = "log"
    STATUS = "status"
    DRAIN = "drain"
    ANSWER = "answer"


class ChannelPrompt(TypedDict):
    """A prompt for the user; the answer names its ``id``. ``qr`` is the text of a QR code to draw with it."""

    type: str
    id: str
    prompt: str
    qr: NotRequired[str]
    panel: NotRequired[PairingPanel]


class ChannelCdmCall(TypedDict):
    """A call the service makes on the client's CDM."""

    type: str
    id: str
    call: dict[str, Any]


class ChannelLog(LogRecord):
    """One service log record."""

    type: str


class ChannelStatus(TypedDict):
    """The login state of the remote session: on attach, and each time it changes."""

    type: str
    status: str
    error: NotRequired[str]


class ChannelDrain(TypedDict):
    """Whether the server restarts after its open sessions finish: on attach, at a drain, and when a drain stops."""

    type: str
    draining: bool


class ChannelAnswer(TypedDict):
    """The client's answer to a prompt or CDM call. A CDM call's answer is the JSON object as a string.

    ``error`` says why the client could not answer a prompt, so the service stops at once.
    """

    type: str
    id: str
    response: str
    error: NotRequired[str]


class SessionInfo(TypedDict, total=False):
    session_id: str
    service: str
    valid: bool
    track_count: int
    title_count: int
