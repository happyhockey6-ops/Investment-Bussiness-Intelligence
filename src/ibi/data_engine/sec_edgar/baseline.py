"""Verification of previously committed SEC snapshot bytes."""

import os
import stat
from contextlib import ExitStack
from pathlib import Path

from ibi.data_engine.sec_edgar.source_bytes import sha256_hex
from ibi.db.models import SourceDocumentRecord


def verified_bytes(root: Path, doc: SourceDocumentRecord) -> bytes | None:
    """Walk from the configured archive root without following symbolic links."""
    try:
        relative = Path(doc.content_ref).absolute().relative_to(root.absolute())
        if not relative.parts or ".." in relative.parts:
            return None
        directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            fd = os.open(root, directory)
            stack.callback(os.close, fd)
            for part in relative.parts[:-1]:
                fd = os.open(part, directory, dir_fd=fd)
                stack.callback(os.close, fd)
            file_fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(file_fd, "rb") as stream:
                info = os.fstat(file_fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size != doc.content_length:
                    return None
                raw = stream.read(info.st_size + 1)
        if len(raw) == doc.content_length and sha256_hex(raw) == doc.content_sha256:
            return raw
    except InterruptedError:
        raise
    except (OSError, ValueError, TypeError):
        pass
    return None
