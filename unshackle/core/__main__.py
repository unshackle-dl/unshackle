import atexit
import logging
import sys
from datetime import datetime

import click
import urllib3
from rich import traceback
from rich.console import Group
from rich.padding import Padding
from rich.text import Text
from urllib3.exceptions import InsecureRequestWarning

from unshackle.core import __code_hash__, __version__
from unshackle.core.commands import Commands
from unshackle.core.config import config
from unshackle.core.console import ComfyRichHandler, console
from unshackle.core.constants import HTTP_LOGGERS, context_settings
from unshackle.core.update_checker import UpdateChecker
from unshackle.core.utilities import close_debug_logger, init_debug_logger


def print_banner() -> None:
    """Print the ASCII banner with the version line."""
    console.print(
        Padding(
            Group(
                Text(
                    r"▄• ▄▌ ▐ ▄ .▄▄ ·  ▄ .▄ ▄▄▄·  ▄▄· ▄ •▄ ▄▄▌  ▄▄▄ ." + "\n"
                    r"█▪██▌•█▌▐█▐█ ▀. ██▪▐█▐█ ▀█ ▐█ ▌▪█▌▄▌▪██•  ▀▄.▀·" + "\n"
                    r"█▌▐█▌▐█▐▐▌▄▀▀▀█▄██▀▐█▄█▀▀█ ██ ▄▄▐▀▀▄·██▪  ▐▀▀▪▄" + "\n"
                    r"▐█▄█▌██▐█▌▐█▄▪▐███▌▐▀▐█ ▪▐▌▐███▌▐█.█▌▐█▌▐▌▐█▄▄▌" + "\n"
                    r" ▀▀▀ ▀▀ █▪ ▀▀▀▀ ▀▀▀ · ▀  ▀ ·▀▀▀ ·▀  ▀.▀▀▀  ▀▀▀ ",
                    style="ascii.art",
                ),
                f"v [repr.number]{__version__}[/]{f' ({__code_hash__})' if __code_hash__ else ''}"
                f" - © 2025-{datetime.now().year} github.com/unshackle-dl/unshackle",
            ),
            (1, 11, 1, 10),
            expand=True,
        ),
        justify="center",
    )


class Main(Commands):
    """The top-level group. Its help shows the banner, because its callback does not run for --help."""

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        print_banner()
        super().format_help(ctx, formatter)

    def invoke(self, ctx: click.Context) -> object:
        """Run the command. A library that it cannot import gives one line, as a command that fails to load does."""
        try:
            return super().invoke(ctx)
        except ImportError as e:
            logging.getLogger("main").debug("Failed to import a library", exc_info=e)
            command = ctx.invoked_subcommand
            raise click.ClickException(f"{command}: failed to import - {type(e).__name__}: {e}") from e


@click.command(cls=Main, invoke_without_command=True, context_settings=context_settings)
@click.option("-v", "--version", is_flag=True, default=False, help="Print version information.")
@click.option("-d", "--debug", is_flag=True, default=False, help="Enable DEBUG level logs and JSON debug logging.")
def main(version: bool, debug: bool) -> None:
    """unshackle: Modular Movie, TV, and Music Archival Software."""
    debug_logging_enabled = debug or config.debug

    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(message)s",
        handlers=[
            ComfyRichHandler(
                show_time=False,
                show_path=debug,
                console=console,
                rich_tracebacks=True,
                tracebacks_suppress=[click],
                log_renderer=console._log_render,  # noqa
            )
        ],
    )

    if debug_logging_enabled:
        init_debug_logger(enabled=True)

    if debug and not config.debug_requests:
        for noisy in HTTP_LOGGERS:
            logging.getLogger(noisy).setLevel(logging.WARNING)

    urllib3.disable_warnings(InsecureRequestWarning)

    traceback.install(console=console, width=80, suppress=[click])

    if "serve" in sys.argv[1:]:
        serve_args = sys.argv[sys.argv.index("serve") + 1 :]
        if "--quiet" in serve_args or "-q" in serve_args:
            return

    print_banner()

    if version:
        return

    if config.update_checks:
        try:
            latest_version = UpdateChecker.check_for_updates_sync(__version__)
            if latest_version:
                console.print(
                    f"\n[yellow]Update available![/yellow] "
                    f"Current: {__version__} → Latest: [green]{latest_version}[/green]",
                    justify="center",
                )
                console.print(
                    "Visit: https://github.com/unshackle-dl/unshackle/releases/latest\n",
                    justify="center",
                )
        except Exception:
            pass


@atexit.register
def cleanup() -> None:
    """Clean up resources on exit."""
    close_debug_logger()


if __name__ == "__main__":
    main()
