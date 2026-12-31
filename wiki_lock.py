"""Lease lock for one wiki vault, so two unattended writers never run at the same time.

The holder is usually a scheduled agent run that outlives the CLI call that takes the lock, so the
lock is a lease file with an expiry, not a held flock.

    python3 wiki_lock.py acquire --vault DIR --holder ID --ttl S [--wait S]
    python3 wiki_lock.py release --vault DIR --holder ID
    python3 wiki_lock.py status  --vault DIR

One JSON object on stdout. Exit 0 = acquired / released / status printed, 1 = not acquired / not
released, 2 = usage, invalid value or file error ({"error": ...}). acquire prints {"acquired",
"holder", "expires_at"} (when refused: those of the current owner), release prints {"released"},
status prints {"lease": <lease object or null>}.

File protocol (enough to implement it without importing this module):

* ``<vault>/.wiki-lock`` is the lease, mode 0600, one JSON object:
  {"holder": str, "pid": int, "acquired_at": float, "expires_at": float}. Times are Unix epoch
  seconds. holder matches ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$. pid is informational only (the
  process that wrote the lease may be gone); never use it to decide whether the lease is live.
* The lease is live while now < expires_at. ttl is 1..86400 seconds.
* A lease file that cannot be read, is longer than 4096 bytes, is not such an object (JSON,
  every field present, right type, finite) counts as expired, unless its mtime is less than
  60 s from now: then it is held by "unknown" until mtime + 60, and nobody may renew or release it.
* ``<vault>/.wiki-lock.guard`` is an empty sibling file, opened O_RDWR|O_CREAT|O_NOFOLLOW with
  mode 0600 and never deleted. Every change to the lease (read, decide, write or delete) happens
  while holding ``flock(guard, LOCK_EX)`` (take it with LOCK_NB and a deadline); release it right after. Reading only (status)
  needs no flock.
* Write the lease to a new temp file in the vault, then rename it over ``.wiki-lock``, so a reader
  never sees half a file.
* acquire: no live lease, or a live lease with the same holder (renewal): write a new one with
  acquired_at = now, expires_at = now + ttl. Another live holder: refused; to wait, drop the flock
  and try again about every 0.5 s.
* release: delete ``.wiki-lock`` only if it is live and its holder is yours.
* Without flock (non-POSIX): instead of the guard flock, create ``<vault>/.wiki-lock.guard.excl``
  with O_CREAT|O_EXCL (retry while it exists, give up after 10 s) and delete it afterwards.
"""

import argparse
import contextlib
import json
import math
import os
import re
import sys
import tempfile
import time

try:
    from . import vault_io
except ImportError:  # run as a script or loaded by path
    import vault_io

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

LOCK_NAME = ".wiki-lock"
GUARD_NAME = LOCK_NAME + ".guard"
HOLDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}")
MAX_TTL = 86400
MAX_WAIT = 600
MAX_LEASE_BYTES = 4096
CORRUPT_GRACE = 60
POLL = 0.5
EXCL_TIMEOUT = 10     # seconds to get the guard; it is only ever held for a moment


def _check_vault(vault):
    if not os.path.isdir(vault):
        raise ValueError(f"vault is not a directory: {vault}")


def _check_holder(holder):
    if not isinstance(holder, str) or not HOLDER_RE.fullmatch(holder):
        raise ValueError(f"invalid holder: {holder!r}")


@contextlib.contextmanager
def _guard(vault, timeout=EXCL_TIMEOUT):
    path = os.path.join(vault, GUARD_NAME)
    deadline = time.monotonic() + timeout
    if fcntl is not None:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("the guard file is held by another process") from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)  # closing drops the flock
        return
    # shortcut: a .excl file left by a killed process is never broken (that would race) and must be
    # deleted by hand; add owner detection if a non-POSIX install ever runs this.
    path += ".excl"
    while True:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(fd)
        os.unlink(path)


def _read(vault):
    """The live lease, or None. A fresh corrupt file gives a lease marked "corrupt"."""
    path = os.path.join(vault, LOCK_NAME)
    now = time.time()
    try:
        data = json.loads(vault_io.read_regular(path, MAX_LEASE_BYTES).decode("utf-8"))
        lease = {key: data[key] for key in ("holder", "pid", "acquired_at", "expires_at")}
        _check_holder(lease["holder"])
        if type(lease["pid"]) is not int:
            raise ValueError("invalid pid")
        for key in ("acquired_at", "expires_at"):
            if type(lease[key]) not in (int, float) or not math.isfinite(lease[key]):
                raise ValueError(f"invalid {key}")
        if lease["expires_at"] > now + MAX_TTL + CORRUPT_GRACE:
            raise ValueError("expires_at is beyond the longest lease")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        try:
            mtime = os.lstat(path).st_mtime
        except FileNotFoundError:
            return None
        if abs(now - mtime) >= CORRUPT_GRACE:
            return None
        return {"holder": "unknown", "expires_at": mtime + CORRUPT_GRACE, "corrupt": True}
    return lease if now < lease["expires_at"] else None


def _write(vault, lease):
    fd, tmp = tempfile.mkstemp(prefix=LOCK_NAME + ".tmp-", dir=vault)  # mkstemp creates 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(lease, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(vault, LOCK_NAME))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _take(vault, holder, ttl, timeout):
    """(taken, lease): the new lease, or the one of the current holder."""
    with _guard(vault, timeout):
        lease = _read(vault)
        if lease and (lease["holder"] != holder or lease.get("corrupt")):
            return False, lease
        now = time.time()
        lease = {"holder": holder, "pid": os.getpid(), "acquired_at": now, "expires_at": now + ttl}
        _write(vault, lease)
        return True, lease


def acquire(vault, holder, ttl, wait=0):
    _check_vault(vault)
    _check_holder(holder)
    if not 1 <= ttl <= MAX_TTL:
        raise ValueError(f"ttl must be 1..{MAX_TTL}")
    if not 0 <= wait <= MAX_WAIT:
        raise ValueError(f"wait must be 0..{MAX_WAIT}")
    deadline = time.monotonic() + wait
    while True:
        try:
            taken, lease = _take(vault, holder, ttl, max(1, deadline - time.monotonic()))
        except TimeoutError:
            taken, lease = False, {"holder": "unknown", "expires_at": None}
        left = deadline - time.monotonic()
        if taken or left <= 0:
            return {"acquired": taken, "holder": lease["holder"], "expires_at": lease["expires_at"]}
        time.sleep(min(POLL, left))


def probe(vault):
    """Raise when the guard file cannot be used, so that acquiring would fail too."""
    with _guard(vault):
        pass


def release(vault, holder):
    _check_vault(vault)
    _check_holder(holder)
    with _guard(vault):
        lease = _read(vault)
        if lease is None or lease.get("corrupt") or lease["holder"] != holder:
            return {"released": False}
        os.unlink(os.path.join(vault, LOCK_NAME))
    return {"released": True}


def status(vault):
    _check_vault(vault)
    lease = _read(vault)
    return None if lease is None or lease.get("corrupt") else lease


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    parser = _Parser(prog="wiki_lock.py", add_help=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("acquire", "release", "status"):
        command = commands.add_parser(name, add_help=False)
        command.add_argument("--vault", required=True)
        if name != "status":
            command.add_argument("--holder", required=True)
        if name == "acquire":
            command.add_argument("--ttl", type=float, required=True)
            command.add_argument("--wait", type=float, default=0)
    try:
        args = parser.parse_args(argv)
        if args.command == "acquire":
            result = acquire(args.vault, args.holder, args.ttl, args.wait)
            code = 0 if result["acquired"] else 1
        elif args.command == "release":
            result = release(args.vault, args.holder)
            code = 0 if result["released"] else 1
        else:
            result, code = {"lease": status(args.vault)}, 0
    except (ValueError, OSError) as exc:
        result, code = {"error": str(exc)}, 2
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    sys.exit(main())
