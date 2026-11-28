"""Keep frequently used files of Unraid shares on the cache pool."""

import os

__version__ = "0.3.0"


def build_info() -> dict:
    """Which build this is: the commit and date stamped into the image by CI."""
    return {
        "commit": os.environ.get("CACHE_PULLER_BUILD", "").strip()[:7],
        "date": os.environ.get("CACHE_PULLER_BUILD_DATE", "").strip(),
    }


def version_string() -> str:
    build = build_info()
    if not build["commit"]:
        return f"{__version__} (local build)"
    date = f", {build['date'][:10]}" if build["date"] else ""
    return f"{__version__} (build {build['commit']}{date})"
