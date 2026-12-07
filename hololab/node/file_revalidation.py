"""Private raw-file validators (RFC 9110 sections 8.8 and 13).

The weak ETag is a local filesystem revision, NOT a digest of the contents.
ctime detects ordinary same-size writes with restored mtime; inode/device detect
replacement. Stale network-filesystem attributes, restored metadata and writes
during a response are outside this guarantee. No model-sized read is required.
"""

import email.utils
import hashlib
import re
import time
from datetime import timezone

from starlette.datastructures import Headers, MutableHeaders

_TAG = re.compile(r'(W/)?"([\x21\x23-\x7e\x80-\xff]*)"')
_HTTP_DATE = re.compile(
    r"(?:[A-Za-z]{3}, \d{2} [A-Za-z]{3} \d{4} \d{2}:\d{2}:\d{2} GMT"
    r"|[A-Za-z]+, \d{2}-[A-Za-z]{3}-\d{2} \d{2}:\d{2}:\d{2} GMT"
    r"|[A-Za-z]{3} [A-Za-z]{3} [ \d]\d \d{2}:\d{2}:\d{2} \d{4})"
)


def _tags(value):
    if value.strip() == "*":
        return "*"
    result = []
    while value:
        value = value.lstrip(" \t,")
        if not value:
            break
        match = _TAG.match(value)
        if not match:
            return None
        result.append((bool(match[1]), match[2]))
        value = value[match.end() :].lstrip(" \t")
        if value and not value.startswith(","):
            return None
    return result or None


def _date(value):
    if not _HTTP_DATE.fullmatch(value.strip()):
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
        # Obsolete asctime HTTP dates have no explicit zone; HTTP means UTC.
        return int(parsed.replace(tzinfo=timezone.utc).timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


def prepare_file_revalidation(st, request: Headers, response: MutableHeaders):
    """After authorization and open/fstat, return (precondition status, range OK).

    A weak ETag cannot satisfy If-Match/If-Range strong comparisons. Dates have
    only second precision: date validation needs a 60-second quiet period and
    must not discard the file's fractional seconds. Otherwise two revisions
    within one HTTP second could validate incorrectly, even much later.
    Modern If-None-Match clients need no such delay or precision restriction.
    """
    revision = ":".join(
        str(v)
        for v in (
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            st.st_ctime_ns,
        )
    )
    opaque = "stat-v2-" + hashlib.blake2b(revision.encode(), digest_size=20).hexdigest()
    response["etag"] = f'W/"{opaque}"'
    changed_ns = max(st.st_mtime_ns, st.st_ctime_ns)
    now = time.time()
    modified = min(changed_ns // 1_000_000_000, int(now))
    response["last-modified"] = email.utils.formatdate(modified, usegmt=True)
    quiet = changed_ns / 1_000_000_000 <= now - 60

    # Retain stronger existing directives, never turn no-store into no-cache.
    policy = response.get("cache-control", "")
    no_store = any(
        part.strip().lower() == "no-store"
        for part in (policy + "," + request.get("cache-control", "")).split(",")
    )
    directives = [
        p.strip() for p in policy.split(",") if p.strip() and p.strip().lower() != "public"
    ]
    for directive in ("private", "no-store" if no_store else "no-cache"):
        if directive not in [p.lower() for p in directives]:
            directives.append(directive)
    response["cache-control"] = ", ".join(directives)
    vary = [v.strip() for v in response.get("vary", "").split(",") if v.strip()]
    if "*" not in vary:
        for name in ("Cookie", "Authorization"):
            if name.lower() not in [v.lower() for v in vary]:
                vary.append(name)
    response["vary"] = ", ".join(vary)

    # Preconditions precede Range. An invalid entity-tag condition is ignored,
    # but its presence still suppresses the corresponding date condition.
    if "if-match" in request:
        tags = _tags(request["if-match"])
        if tags is not None and tags != "*":
            return 412, False  # Our current validator is weak, never strong.
    elif "if-unmodified-since" in request:
        since = _date(request["if-unmodified-since"])
        if since is not None and changed_ns > since * 1_000_000_000:
            return 412, False

    if not no_store:
        if "if-none-match" in request:
            tags = _tags(request["if-none-match"])
            if tags == "*" or (tags and any(tag == opaque for _, tag in tags)):
                return 304, False
        elif "if-modified-since" in request:
            since = _date(request["if-modified-since"])
            if quiet and since is not None and changed_ns <= since * 1_000_000_000:
                return 304, False

    if "if-range" in request:
        since = _date(request["if-range"])
        return None, quiet and since is not None and changed_ns == since * 1_000_000_000
    return None, True
