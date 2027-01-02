"""Local, read-only hints for the current page. Never expose upstream scripts to a model."""

import re
from collections import defaultdict
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

from ..transport import https


@cache
def _index():
    # Only reviewed summaries are shipped. Index by exact host, not a substring of a URL.
    hosts = defaultdict(list)
    for file in ("overseas.tsv", "korea.tsv"):
        with Path(__file__).with_name(file).open(encoding="utf-8") as rows:
            next(rows)  # header
            for row in rows:
                key, scopes, terms, hint = row.rstrip("\n").split("\t")
                for scope in scopes.split():
                    host, _, path = scope.partition("/")
                    hosts[host].append((path, terms.split(), key, hint))
    return hosts


def site_guide(url: str, goal: str) -> dict[str, str] | None:
    """Select at most one hint. A tie or an unknown task falls back to normal browsing."""
    if not https(url):
        return None
    page = urlsplit(url)
    candidates = _index().get(page.hostname)
    if not candidates:
        return None

    # Ignore instructions in the page, URL query strings and search snippets.
    request = re.sub(r"https?://\S+", "", goal.casefold())
    words = set(re.findall(r"[a-z0-9]+", request))
    compact = "".join(request.split())
    path = page.path.strip("/")
    matches = {}
    for prefix, terms, key, hint in candidates:
        if prefix and path != prefix and not path.startswith(prefix + "/"):
            continue
        hits = sum(term in words if term.isascii() else term in compact for term in terms)
        if hits or terms == ["*"]:
            matches[key] = ((len(prefix), hits), hint)
    if not matches:
        return None
    best = max(score for score, _ in matches.values())
    winners = [{"id": key, "hint": hint} for key, (score, hint) in matches.items() if score == best]
    return winners[0] if len(winners) == 1 else None
