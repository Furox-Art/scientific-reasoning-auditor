"""Exclusive output creation for CLI reports.

An SRA command never replaces a document that already exists. Exclusive
creation (``O_CREAT | O_EXCL``) rejects a preexisting file, a hard link and a
symlink, including a dangling one, so a report cannot silently destroy an
earlier report, an input or an imported review.
"""
import argparse
from pathlib import Path

_MESSAGE = (
    "Output path already exists and would be overwritten ({path}); SRA never "
    "replaces an existing document. Choose a different --out or remove the file."
)


def reject_existing_outputs(parser: argparse.ArgumentParser, output_paths: list[Path]) -> None:
    """Fail before reads, network requests and writes when an output already exists."""
    for path in output_paths:
        # exists() follows symlinks, so a dangling symlink needs its own check.
        if path.exists() or path.is_symlink():
            parser.error(_MESSAGE.format(path=path))


def write_new(
    parser: argparse.ArgumentParser,
    path: Path,
    content: str,
    *,
    newline: str | None = None,
) -> None:
    """Create ``path`` with ``content`` and refuse to replace an existing document."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline=newline) as stream:
            stream.write(content)
    except FileExistsError:
        parser.error(_MESSAGE.format(path=path))
    except OSError as exc:
        parser.error(f"Could not create output {path}: {exc}")
