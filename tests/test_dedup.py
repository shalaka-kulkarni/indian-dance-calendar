from datetime import date, datetime
from zoneinfo import ZoneInfo

from pipeline.dedup import find_match, merge_into, same_event
from pipeline.models import Scraped, SourceRecord
from pipeline.store import content_hash

NY = ZoneInfo("America/New_York")


def scraped(title: str, venue: str = "The Joyce Theater", source_id: str = "joyce", url: str = "https://a.org/x", **kw) -> Scraped:
    s = Scraped(
        title=title,
        start=kw.pop("start", datetime(2026, 10, 13, 19, 30, tzinfo=NY)),
        venue=venue,
        info_url=url,
        sources=[SourceRecord(source_id=source_id, url=url, first_seen=date(2026, 8, 1), last_seen=date(2026, 8, 1))],
        **kw,
    )
    s.content_hash = content_hash(s)
    return s


def test_same_event_fuzzy_title():
    a = scraped("Nrityagram: KHANKHANA")
    b = scraped("Nrityagram Dance Ensemble — KHANKHANA")
    assert same_event(a, b)


def test_different_dates_never_match():
    a = scraped("KHANKHANA")
    b = scraped("KHANKHANA", start=datetime(2026, 10, 14, 19, 30, tzinfo=NY))
    assert not same_event(a, b)


def test_different_shows_same_venue_do_not_match():
    a = scraped("Nrityagram: KHANKHANA")
    b = scraped("Ragamala: Fires of Varanasi")
    assert not same_event(a, b)


def test_merge_keeps_both_sources_and_fills_gaps(sample_event):
    # Cross-circuit sighting: Dance Enthusiast lists the same show with an address.
    sighting = scraped(
        "Nrityagram Dance Ensemble KHANKHANA",
        source_id="dance_enthusiast",
        url="https://www.dance-enthusiast.com/x",
        address="175 8th Ave, New York",
    )
    changed = merge_into(sample_event, sighting, date(2026, 8, 10))
    assert changed
    ids = {r.source_id for r in sample_event.scraped.sources}
    assert ids == {"joyce", "dance_enthusiast"}
    assert sample_event.scraped.address == "175 8th Ave, New York"
    # Present facts are never overwritten by absent ones.
    assert sample_event.scraped.price_min == 17.0


def test_find_match_by_source_url(sample_event):
    resight = scraped("Totally Renamed Listing", url="https://www.joyce.org/nrityagram")
    assert find_match(resight, [sample_event]) is sample_event


def test_merge_sharpens_a_date_only_sighting(sample_event):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from pipeline.models import Region

    ny = ZoneInfo("America/New_York")
    day = sample_event.scraped.start.date()
    # First sighting: an aggregator card with only a date, no venue, no region.
    sample_event.scraped.start = datetime(day.year, day.month, day.day, 0, 0, tzinfo=ny)
    sample_event.scraped.venue = ""
    sample_event.scraped.region = Region.UNKNOWN
    sighting = scraped(
        "Nrityagram Dance Ensemble KHANKHANA",
        source_id="joyce_again",
        url="https://www.joyce.org/khankhana",
    )
    sighting.start = datetime(day.year, day.month, day.day, 19, 30, tzinfo=ny)
    sighting.venue = "The Joyce Theater"
    sighting.region = Region.MANHATTAN
    assert merge_into(sample_event, sighting, date(2026, 8, 10))
    assert sample_event.scraped.start.hour == 19
    assert sample_event.scraped.venue == "The Joyce Theater"
    assert sample_event.scraped.region == Region.MANHATTAN
    # A present clock time is never replaced by another sighting's.
    later = scraped("Nrityagram Dance Ensemble KHANKHANA", source_id="x", url="https://x/1")
    later.start = datetime(day.year, day.month, day.day, 20, 0, tzinfo=ny)
    merge_into(sample_event, later, date(2026, 8, 10))
    assert sample_event.scraped.start.hour == 19



def test_merge_replaces_a_listing_link_with_the_presenters(sample_event):
    tde = "https://www.dance-enthusiast.com/dance-listings/events/view/Khankhana"
    sample_event.scraped.info_url = tde
    sighting = scraped("Nrityagram Dance Ensemble KHANKHANA", source_id="dance_enthusiast",
                       url="https://www.joyce.org/khankhana-tickets")
    assert merge_into(sample_event, sighting, date(2026, 8, 10))
    assert sample_event.scraped.info_url == "https://www.joyce.org/khankhana-tickets"
    # A presenter's link is never swapped back for a listing site's.
    back = scraped("Nrityagram Dance Ensemble KHANKHANA", source_id="x", url=tde)
    merge_into(sample_event, back, date(2026, 8, 10))
    assert sample_event.scraped.info_url == "https://www.joyce.org/khankhana-tickets"



def test_a_moved_platform_listing_updates_the_stored_event(sample_event):
    from pipeline.models import Region

    old_url = "https://events.sulekha.com/sultans-of-sufi-at-melrose-ballroom_event-in_astoria-ny_402802"
    new_url = "https://events.sulekha.com/sultans-of-sufi-at-melrose-ballroom_event-in_new-york-ny_402802"
    stored = scraped("Sultans of Sufi Ft. Majid Ali & Sur Sagar at Melrose Ballroom", venue="MELROSE Ballroom",
                     source_id="sulekha", url=old_url, region=Region.QUEENS,
                     start=datetime(2026, 12, 4, 20, 0, tzinfo=ZoneInfo("Etc/GMT+4")))
    sample_event.scraped = stored
    moved = scraped("Courtside Qawali Ft. Sur Sagar at Flair Maison", venue="FLAIRMAISON",
                    source_id="sulekha", url=new_url, region=Region.MANHATTAN,
                    start=datetime(2026, 12, 4, 20, 0, tzinfo=NY))
    # Different city in the URL, different venue and title: still one listing.
    assert find_match(moved, [sample_event]) is sample_event
    assert merge_into(sample_event, moved, date(2026, 12, 4))
    s = sample_event.scraped
    assert (s.title, s.venue, s.region) == ("Courtside Qawali Ft. Sur Sagar at Flair Maison", "FLAIRMAISON", Region.MANHATTAN)
    assert s.start == datetime(2026, 12, 4, 20, 0, tzinfo=NY)
    assert s.info_url == new_url and s.sources[0].url == new_url


def test_listing_key():
    from pipeline.dedup import listing_key
    assert listing_key("https://events.sulekha.com/a-b_event-in_new-york-ny_402802") == "sulekha:402802"
    assert listing_key("https://allevents.in/new-york/garba-night/100002004870871747") == "allevents:100002004870871747"
    assert listing_key("https://www.joyce.org/performances/x") == "https://www.joyce.org/performances/x"
