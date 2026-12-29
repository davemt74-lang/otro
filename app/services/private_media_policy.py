"""Shared filename boundary. No examination of package contents by generic jobs."""
import re

# Honor both separator conventions for browser uploads, imported indices and
# mapped folders. Treat double extensions and Windows aliases as private too.
_RESERVED = re.compile(r"(?:^|[/\\])private-r7[. ]*(?:[/\\]|$)|\.vp3b?(?:[. :/\\?#]|$)", re.I)


def private_media_path(path: object) -> bool:
    return _RESERVED.search(str(path)) is not None
