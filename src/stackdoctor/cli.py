"""Command-line interface for StackDoctor."""

from typing import Annotated

import typer

from stackdoctor import __version__

app = typer.Typer(
    name="stackdoctor",
    help=(
        "StackDoctor: integration validation and root cause analysis for "
        "containerized applications.\n\n"
        "Early development: no diagnostic commands are implemented yet."
    ),
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"stackdoctor {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the StackDoctor version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """StackDoctor command-line interface."""
