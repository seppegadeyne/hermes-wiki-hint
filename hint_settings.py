"""Where every setting and the active Hermes home are read (one place, used by all modules).

A gateway can serve several profiles from one process. Hermes then never copies a profile's .env into
os.environ: the values live in a scope bound to the running turn. Reading os.environ directly finds
nothing there (or, worse, the value of another profile), so inside Hermes everything goes through its
scope-aware reader. Outside Hermes (maintenance.py started by a cron wrapper) there is only os.environ.
"""

import os


def raw(name):
    """The value as configured, or None when it is not set for the active profile."""
    try:
        from hermes_cli.config import get_env_value
    except ImportError:
        return os.environ.get(name)
    try:
        return get_env_value(name)
    except Exception:
        # Multiplexed gateway and no profile bound to this call: unset. Falling back to os.environ
        # here could hand out the wiki of another profile.
        return None


def env(name, default=""):
    """The value without surrounding blanks and literal quotes; ``default`` when unset or empty."""
    return (raw(name) or "").strip().strip("\"'").strip() or default


def hermes_home():
    """Home of the active profile (the bound one in a multiplexed gateway)."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return os.path.expanduser(env("HERMES_HOME") or "~/.hermes")
    return str(get_hermes_home())
