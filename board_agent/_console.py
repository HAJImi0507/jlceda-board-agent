"""Keep legacy console encodings from aborting a command on special characters."""
import sys


def configure_console():
    for stream in (sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure) or not isinstance(encoding, str):
            continue
        if encoding.lower().replace("-", "") == "utf8":
            continue
        try:
            reconfigure(errors="replace")
        except (OSError, TypeError, ValueError):
            # A redirected or closed stream may not support changing its policy.
            pass
