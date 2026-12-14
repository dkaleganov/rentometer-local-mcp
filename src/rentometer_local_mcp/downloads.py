"""Saving a report PDF, when the owner has armed it.

The one file this server writes for a user. It exists only when the owner set
a folder at launch; without that the tool that calls it is not registered.

What a caller can influence: nothing about where the file goes. The folder
comes from the launch environment and the file name is derived from the
report's search token by a hash, so a caller has no path to supply and none to
traverse. One report has one name, which makes a second save of the same
report a no-op that sends nothing.

What is checked before a byte is published:

* the body is within the size limit, starts with ``%PDF-`` and ends with a PDF
  end-of-file marker;
* the folder is still the real folder that was armed, opened by descriptor
  with no symlink followed, and every later step goes through that descriptor,
  so the folder can't be swapped for another between the check and the write.

How it is published: written to a private staging name in the same folder,
flushed to disk, then hard-linked to its final name. A hard link fails if the
name is taken, so nothing is ever overwritten, and the staging name is removed
whether the link succeeded or not. A reader sees a complete file or none.

The result names the file, never the folder: the folder path belongs to the
owner's machine and has no business in a transcript.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

MAX_PDF_BYTES: Final = 25 * 1024 * 1024
_PDF_HEAD: Final = b"%PDF-"
_PDF_TAIL: Final = b"%%EOF"
_HASH_CONTEXT: Final = b"rentometer-local-mcp report file v1\x00"


#: Whether this platform can save a report the safe way: a staged write and a
#: no-overwrite link, both relative to an open folder. Windows can't.
SUPPORTED: Final = hasattr(os, "link") and all(
    call in os.supports_dir_fd for call in (os.open, os.stat, os.unlink, getattr(os, "link", None))
)


class SaveError(Exception):
    """The report could not be saved. The message is fixed text."""


@dataclass(frozen=True)
class Saved:
    file_name: str
    size_bytes: int
    sha256: str
    #: False when the file was already there and nothing was written.
    written: bool


def report_file_name(token: str) -> str:
    """The one file name a report for ``token`` can have."""
    digest = hashlib.sha256(_HASH_CONTEXT + token.encode("utf-8")).hexdigest()[:20]
    return f"rentometer-pro-report-{digest}.pdf"


def _open_folder(folder: Path) -> int:
    """Open the armed folder, refusing it if any part of its path has changed.

    ``folder`` was resolved when the server started. If it, or a folder above
    it, has since been replaced by a link, the resolved path no longer matches
    and nothing is written.
    """
    try:
        if Path(os.path.realpath(folder)) != folder:
            raise OSError("moved")
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise SaveError(
            "The report folder is no longer the real folder that was set at launch."
        ) from None
    return fd


def already_saved(folder: Path, token: str) -> Saved | None:
    """The saved report for ``token``, when a complete one is already there."""
    name = report_file_name(token)
    folder_fd = _open_folder(folder)
    try:
        try:
            info = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError:
            raise SaveError("The report folder can't be read.") from None
        if not stat.S_ISREG(info.st_mode):
            raise SaveError("The report's file name is taken by something that isn't a file.")
        return Saved(file_name=name, size_bytes=info.st_size, sha256="", written=False)
    finally:
        os.close(folder_fd)


def check_pdf(body: bytes) -> None:
    """Refuse a body that is not a whole PDF within the size limit."""
    if len(body) > MAX_PDF_BYTES:
        raise SaveError("The report is larger than the 25 MB limit. Nothing was saved.")
    if not body.startswith(_PDF_HEAD) or _PDF_TAIL not in body[-2048:]:
        raise SaveError("The download was not a complete PDF. Nothing was saved.")


def save_report(folder: Path, token: str, body: bytes) -> Saved:
    """Publish ``body`` as the report for ``token``. Never overwrites."""
    check_pdf(body)
    name = report_file_name(token)
    staging = f".{name}.{os.getpid()}.partial"
    folder_fd = _open_folder(folder)
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staging, dir_fd=folder_fd)
        try:
            fd = os.open(
                staging,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=folder_fd,
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(staging, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
            except FileExistsError:
                existing = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
                return Saved(file_name=name, size_bytes=existing.st_size, sha256="", written=False)
            os.fsync(folder_fd)
        except OSError:
            raise SaveError(
                "The report could not be written to the report folder. The folder must be "
                "writable and on a disk that supports hard links, as local disks do."
            ) from None
        finally:
            with contextlib.suppress(OSError):
                os.unlink(staging, dir_fd=folder_fd)
        return Saved(
            file_name=name,
            size_bytes=len(body),
            sha256=hashlib.sha256(body).hexdigest(),
            written=True,
        )
    finally:
        os.close(folder_fd)
