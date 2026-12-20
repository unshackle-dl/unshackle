from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

import click
from rich.text import Text

from unshackle.core.api.sanitize import sanitize_log, strip_controls
from unshackle.core.config import config
from unshackle.core.console import console, print_listing
from unshackle.core.constants import context_settings
from unshackle.core.download_archive import ArchiveEntry, DownloadArchive
from unshackle.core.export_name import plural
from unshackle.core.services import Services


def receipt_service(value: str, entries: list[ArchiveEntry]) -> str:
    """The service tag for a SERVICE argument. A tag in the archive wins over an alias of an installed service."""
    tags = {entry.service.casefold() for entry in entries}
    return value if value.casefold() in tags else Services.get_tag(value)


@contextmanager
def file_errors() -> Iterator[None]:
    """Report an archive that stays locked, or that this user cannot read or write, in one line."""
    try:
        yield
    except OSError as e:
        raise click.ClickException(f"Could not use the completion archive ({e})") from e


@click.group(short_help="Manage the completion archive of --skip-existing.", context_settings=context_settings)
def archive() -> None:
    """Manage the completion archive that dl --skip-existing reads."""


@archive.command(name="list")
@click.argument("service", required=False)
def list_(service: str | None) -> None:
    """List the titles in the completion archive, or only those of SERVICE."""
    with file_errors():
        entries = DownloadArchive(config.directories.cache).entries()
    if service:
        service = receipt_service(service, entries)
        entries = [entry for entry in entries if entry.service.casefold() == service.casefold()]
    titles: dict[tuple[str, str], list[ArchiveEntry]] = {}
    for entry in entries:
        titles.setdefault((sanitize_log(entry.service), strip_controls(entry.title_id)), []).append(entry)
    if not titles:
        scope = f" of {sanitize_log(service)}" if service else ""
        print_listing(Text(f"No receipts{scope} in the completion archive", "text2"))
    for (tag, title_id), receipts in titles.items():
        name = next((sanitize_log(entry.name) for entry in receipts if entry.name), "")
        variants = ", ".join(f"{entry.quality}p {entry.range} {entry.codec}" for entry in receipts)
        print_listing(Text.assemble((name, "bold text"), "  " if name else "", (variants, "text2")))
        console.print(Text(f"     {tag} {title_id}\n", "bright_black"), soft_wrap=True)


@archive.command()
@click.argument("service")
@click.argument("title_id")
def remove(service: str, title_id: str) -> None:
    """Remove a title from the completion archive, so that dl --skip-existing downloads it again.

    TITLE_ID is the ID that "archive list" prints after the service tag. Put -- before an ID that starts with "-".
    """
    receipts = DownloadArchive(config.directories.cache)
    with file_errors():
        tag = receipt_service(service, receipts.entries())
        removed = receipts.remove(tag, title_id)
    if not removed:
        raise click.ClickException(f"No receipt of {sanitize_log(title_id)} on {sanitize_log(tag)}")
    logging.getLogger("archive").info(f"Removed {plural(removed, 'receipt')} of {sanitize_log(title_id)}")
