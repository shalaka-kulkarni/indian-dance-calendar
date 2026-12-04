"""Cross-source deduplication.

Same event seen by two sources (e.g. The Joyce's own calendar AND The Dance
Enthusiast) must become ONE event that keeps BOTH source links — a
cross-circuit sighting is a signal worth showing, not noise.

Match rule: same date + (same venue OR either venue blank) + fuzzy title
match >= 85 (token_set_ratio, so "Nrityagram: KHANKHANA" matches
"Nrityagram Dance Ensemble — KHANKHANA").
"""

from __future__ import annotations

import re
from datetime import date, time

from rapidfuzz import fuzz

from pipeline.models import Event, Region, Scraped
from pipeline.store import content_hash

TITLE_THRESHOLD = 85
VENUE_THRESHOLD = 80


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9\s]", " ", text.lower()).split())


def same_event(a: Scraped, b: Scraped) -> bool:
    if a.start.date() != b.start.date():
        return False
    va, vb = _norm(a.venue), _norm(b.venue)
    if va and vb and fuzz.token_set_ratio(va, vb) < VENUE_THRESHOLD:
        return False
    return fuzz.token_set_ratio(_norm(a.title), _norm(b.title)) >= TITLE_THRESHOLD


# Listing platforms put the city in the URL, so a listing that changes venue
# changes URL too: Sulekha listing 402802 moved from .../event-in_astoria-ny_402802
# to .../event-in_new-york-ny_402802 on 4 Dec 2026 and arrived as a second
# event. The numeric listing id is what stays put.
_LISTING_IDS = [
    (re.compile(r"^https?://events\.sulekha\.com/\S+_(\d{5,})/?(?:[?#].*)?$", re.I), "sulekha"),
    (re.compile(r"^https?://(?:www\.)?allevents\.in/[^/]+/[^/]+/(\d{6,})", re.I), "allevents"),
]


def listing_key(url: str) -> str:
    """A platform listing's stable identity, or the URL itself elsewhere."""
    for pattern, platform in _LISTING_IDS:
        m = pattern.match(url or "")
        if m:
            return f"{platform}:{m.group(1)}"
    return url or ""


def _is_platform_key(key: str) -> bool:
    return key.startswith(tuple(f"{p}:" for _, p in _LISTING_IDS))


def find_match(candidate: Scraped, existing: list[Event]) -> Event | None:
    # Fast path: the same listing already recorded.
    wanted = listing_key(candidate.sources[0].url)
    for event in existing:
        for record in event.scraped.sources:
            if record.url and wanted and listing_key(record.url) == wanted:
                return event
    for event in existing:
        if same_event(candidate, event.scraped):
            return event
    return None


# Listings sites whose event page only points onward to the presenter's.
AGGREGATOR_HOSTS = ("dance-enthusiast.com",)


def is_aggregator_url(url: str) -> bool:
    from urllib.parse import urlparse

    host = urlparse(url).netloc.lower().removeprefix("www.")
    return any(host == h or host.endswith("." + h) for h in AGGREGATOR_HOSTS)


def _same_platform_listing(stored: Scraped, candidate: Scraped) -> bool:
    keys = {listing_key(r.url) for r in stored.sources}
    return any(
        _is_platform_key(k) and k in keys for k in (listing_key(r.url) for r in candidate.sources)
    )


def merge_into(event: Event, candidate: Scraped, today: date) -> bool:
    """Merge a new sighting into an existing event. Returns True if scraped
    facts changed (caller decides on re-validation via store.save_event)."""
    changed = False
    # A platform listing seen again under its own id is the platform's current
    # version of the same event: where it now differs on venue, time or title,
    # the old facts are stale, not a second opinion to keep.
    if _same_platform_listing(event.scraped, candidate):
        for field in ("title", "venue", "address", "region", "start", "end", "info_url"):
            incoming = getattr(candidate, field)
            if incoming not in (None, "") and getattr(event.scraped, field) != incoming:
                setattr(event.scraped, field, incoming)
                changed = True
        for record in event.scraped.sources:
            for fresh in candidate.sources:
                if listing_key(record.url) == listing_key(fresh.url) and record.url != fresh.url:
                    record.url = fresh.url
                    changed = True
    known_ids = {r.source_id for r in event.scraped.sources}
    for record in candidate.sources:
        if record.source_id not in known_ids:
            event.scraped.sources.append(record)
            changed = True
        else:
            for existing_record in event.scraped.sources:
                if existing_record.source_id == record.source_id:
                    existing_record.last_seen = today
    # Fill gaps from the new sighting — never overwrite a present fact with an
    # absent one.
    fillable = [
        "end", "address", "price_min", "price_max", "price_note",
        "ticket_url", "description_snippet",
    ]
    for field in fillable:
        current = getattr(event.scraped, field)
        incoming = getattr(candidate, field)
        if (current in (None, "", [])) and incoming not in (None, "", []):
            setattr(event.scraped, field, incoming)
            changed = True
    if candidate.is_free and not event.scraped.is_free:
        event.scraped.is_free = True
        changed = True
    # The presenter's own page beats a listing site's pointer to it.
    if (
        candidate.info_url
        and is_aggregator_url(event.scraped.info_url)
        and not is_aggregator_url(candidate.info_url)
    ):
        event.scraped.info_url = candidate.info_url
        changed = True
    if not event.scraped.venue and candidate.venue:
        event.scraped.venue = candidate.venue
        changed = True
    if event.scraped.region is Region.UNKNOWN and candidate.region is not Region.UNKNOWN:
        event.scraped.region = candidate.region
        changed = True
    # A date-only listing arrives as midnight; a later sighting of the same day
    # with a clock time is a sharper version of the same fact.
    current, incoming = event.scraped.start, candidate.start
    if (
        current.time() == time(0, 0)
        and incoming.date() == current.date()
        and incoming.time() != time(0, 0)
    ):
        event.scraped.start = incoming
        changed = True
    new_hash = content_hash(event.scraped)
    if new_hash != event.scraped.content_hash:
        event.scraped.content_hash = new_hash
        changed = True
    return changed
