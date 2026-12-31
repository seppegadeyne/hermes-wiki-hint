"""Bounded read of a vault file: other people or sync tools may write there."""

import os
import stat


def read_regular(path, limit):
    """The bytes of a regular file (a symlink to one is fine). OSError for a FIFO, device, socket or directory,
    and for a file over ``limit`` bytes; never blocks on the open."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise OSError(f"over {limit} bytes: {path}")
    return data


def read_text(path, limit, encoding="utf-8"):
    """Same, decoded like open(errors="replace") in text mode (universal newlines)."""
    text = read_regular(path, limit).decode(encoding, "replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")
