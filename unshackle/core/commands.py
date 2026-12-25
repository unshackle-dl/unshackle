import logging
from pathlib import Path

import click

from unshackle.core.config import config
from unshackle.core.utilities import import_module_by_path

log = logging.getLogger("commands")

COMMANDS = {
    path.stem: path
    for path in sorted(config.directories.commands.glob("*.py"), key=lambda x: x.stem)
    if path.stem.lower() != "__init__"
}
LOADED: dict[str, click.Command] = {}


def load_command(path: Path) -> click.Command:
    """Load one command module, returning its stem-named command.

    Raises a concise, single-line error naming the command and the real cause so
    a broken command never surfaces as a raw traceback pointing at the loader.
    """
    try:
        module = import_module_by_path(path)
    except (Exception, SystemExit) as e:
        raise RuntimeError(f"{path.stem}: failed to import - {type(e).__name__}: {e} ({path})") from e
    try:
        command = getattr(module, path.stem)
    except AttributeError as e:
        raise RuntimeError(
            f"{path.stem}: no object named '{path.stem}' found in {path} - it must match the filename"
        ) from e
    command = getattr(command, "cli", command)
    if not isinstance(command, click.Command):
        raise RuntimeError(f"{path.stem}: '{path.stem}' is not a click command ({path})")
    return command


def broken_command(error: Exception) -> click.Command:
    """A stand-in for a command that failed to load: the group help lists it with the error, and a call raises it."""

    def fail() -> None:
        log.debug("Failed to load a command", exc_info=error)
        raise click.ClickException(str(error))

    return click.Command(
        None,
        callback=fail,
        help=str(error),
        add_help_option=False,
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    )


class Commands(click.Group):
    """Command group of project commands, which imports a command file on first use."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        """Returns a list of command names from the command filenames."""
        return [stem.replace("_", "-") for stem in COMMANDS]

    def get_command(self, ctx: click.Context, name: str) -> click.Command | None:
        """Load the command code and return the main click command function."""
        stem = name if name in COMMANDS else name.replace("-", "_")
        if stem not in COMMANDS:
            raise click.ClickException(f"Unable to find command by the name '{name}'")
        if stem not in LOADED:
            try:
                LOADED[stem] = load_command(COMMANDS[stem])
            except RuntimeError as e:
                LOADED[stem] = broken_command(e)

        cmd = LOADED[stem]
        cmd.name = name
        return cmd


# Hide direct access to commands from quick import form, they shouldn't be accessed directly
__all__ = ("Commands",)
