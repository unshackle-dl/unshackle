from __future__ import annotations

import mimetypes
import os
import re
from pathlib import Path
from urllib.parse import urlparse
from zlib import crc32

from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_LICENCE_ONLY
from unshackle.core.session import AnySession
from unshackle.core.utils import run_proxy

SUFFIX_MIME = {
    ".ttf": "application/x-truetype-font",
    ".otf": "application/vnd.ms-opentype",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}
SIGNATURE_MIME = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"OTTO", "application/vnd.ms-opentype"),
    (b"\x00\x01\x00\x00", "application/x-truetype-font"),
)


def mime_from_bytes(data: bytes) -> str | None:
    """The image or font MIME type that the first bytes of a file show, or None."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return next((mime for signature, mime in SIGNATURE_MIME if data.startswith(signature)), None)


def file_mime(path: Path) -> str | None:
    with path.open("rb") as f:
        return mime_from_bytes(f.read(12))


def suffix_mime(name: Path) -> str | None:
    return SUFFIX_MIME.get(name.suffix.lower()) or mimetypes.guess_type(name)[0]


class Attachment:
    def __init__(
        self,
        path: Path | str | None = None,
        url: str | None = None,
        name: str | None = None,
        mime_type: str | None = None,
        description: str | None = None,
        session: AnySession | None = None,
    ) -> None:
        """
        Make a new Attachment.

        If providing a path, the file must already exist.
        If providing a URL, download() fetches the file during the download phase.
        You must give either path or url.

        If name is not provided it will use the file name (without extension).
        If mime_type is not provided, it comes from the file signature, else from the suffix.

        Args:
            path: Path to an existing file.
            url: URL to download the attachment from.
            name: Name of the attachment.
            mime_type: MIME type of the attachment.
            description: Description of the attachment.
            session: Optional requests HTTP session to download the file with.
        """
        if path is None and url is None:
            raise ValueError("Either path or url must be provided.")

        self.url = url
        self.session = session
        self.file_name: str | None = None

        if url:
            if not isinstance(url, str):
                raise ValueError("The attachment URL must be a string.")

            parsed_url = urlparse(url)
            file_name = os.path.basename(parsed_url.path) or "attachment"

            if name:
                safe_name = re.sub(r'[<>:"/\\|?*]', "", name).replace(" ", "_")
                file_name = f"{safe_name}{os.path.splitext(file_name)[1]}"

            self.file_name = file_name

        if path is not None and not isinstance(path, (str, Path)):
            raise ValueError(f"Invalid attachment path type: expected str or Path, got {type(path).__name__}.")

        if path is not None:
            path = Path(path)
            if not path.exists():
                raise ValueError("The attachment file does not exist.")

        if path is not None:
            name = (name or path.stem).strip()
        else:
            name = (name or Path(file_name).stem).strip()
        mime_type = (mime_type or "").strip() or None
        description = (description or "").strip() or None

        if not mime_type and path is not None:
            mime_type = file_mime(path)
        if not mime_type:
            mime_type = suffix_mime(path or Path(file_name))
            if not mime_type:
                raise ValueError("The attachment mime-type could not be automatically detected.")

        self.path = path
        self.name = name
        self.mime_type = mime_type
        self.description = description

    def download(
        self,
        session: AnySession | None = None,
        *,
        no_proxy_download: bool = False,
        proxy_download: str | None = None,
    ) -> None:
        """Download a URL-backed attachment to the temp directory with the same retries as a track.

        A type equal to the suffix type can be a guess, also one a remote server sent, so the file signature replaces it.
        """
        if self.path is not None or not self.url or DOWNLOAD_LICENCE_ONLY.is_set():
            return

        from unshackle.core.downloaders.requests import requests
        from unshackle.core.tracks.track import direct_session

        session = session or self.session or run_proxy.fallback_session()
        if no_proxy_download:
            if any(session.proxies.values()):
                session = direct_session(session)
        elif proxy_download:
            session = direct_session(session, proxy_download)

        download_path = (
            config.directories.temp / f"{crc32(self.url.encode('utf8')):08x}_{self.file_name or 'attachment'}"
        )
        try:
            # one worker keeps the one sequential download that download() made
            name = download_path.name.replace("{", "{{").replace("}", "}}")
            for _ in requests(self.url, download_path.parent, name, session=session, max_workers=1):
                pass
        except Exception as e:
            e.add_note(f"attachment {self.name}")
            raise
        if download_path.exists():
            self.path = download_path
            if self.mime_type == suffix_mime(download_path):
                self.mime_type = file_mime(download_path) or self.mime_type

    def __repr__(self) -> str:
        return "{name}({items})".format(
            name=self.__class__.__name__, items=", ".join([f"{k}={repr(v)}" for k, v in self.__dict__.items()])
        )

    def __str__(self) -> str:
        return " | ".join(filter(None, ["ATT", self.name, self.mime_type, self.description]))

    def to_dict(self) -> dict[str, str | None]:
        """The attachment in the export form; see ``wire.attachment_to_dict``."""
        from unshackle.core.wire import attachment_to_dict

        return attachment_to_dict(self)

    @property
    def id(self) -> str:
        """Compute an ID from the attachment data."""
        if self.path and self.path.exists():
            checksum = crc32(self.path.read_bytes())
        elif self.url:
            checksum = crc32(self.url.encode("utf8"))
        else:
            checksum = crc32(self.name.encode("utf8"))
        return hex(checksum)

    def delete(self) -> None:
        """Delete the file only if it is in the temp directory. Files in other locations belong to the user."""
        if self.path and self.path.is_relative_to(config.directories.temp):
            self.path.unlink(missing_ok=True)
        self.path = None

    @classmethod
    def from_url(
        cls,
        url: str,
        name: str | None = None,
        mime_type: str | None = None,
        description: str | None = None,
        session: AnySession | None = None,
    ) -> Attachment:
        """
        Make an attachment from a URL.

        Args:
            url: URL to download the attachment from.
            name: Name of the attachment.
            mime_type: MIME type of the attachment.
            description: Description of the attachment.
            session: Optional requests HTTP session to download the file with.

        Returns:
            Attachment: A new attachment instance.
        """
        return cls(url=url, name=name, mime_type=mime_type, description=description, session=session)


__all__ = ("Attachment",)
