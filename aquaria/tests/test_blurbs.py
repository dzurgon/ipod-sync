"""About blurbs: only the right article is accepted, results (and misses) are cached,
a source being down isn't cached as a miss, and the owner can hide / refresh."""

import urllib.parse

import pytest

ALBUM = "0_ELECTRONIC/yeule/softscars (2023)"


def page(title, desc, extract, i=1):
    return {"title": title, "description": desc, "extract": extract, "index": i,
            "fullurl": "https://en.wikipedia.org/wiki/" + title.replace(" ", "_")}


SOFTSCARS = page("Softscars", "2023 studio album by Yeule",
                 "Softscars is the third studio album by Singaporean musician Yeule. It was released on "
                 "September 22, 2023, through Ninja Tune.\n\nIt was preceded by six singles.", 2)
WRONG = [page("Softscars (film)", "2021 film", "Softscars is a film by someone else entirely.", 1),
         page("Soft Scars", "song by Another Band", "Soft Scars is a single by Another Band.", 3)]
YEULE = page("Yeule", "Singaporean music project",
             "Yeule is the musical project of Nat Ćmiel, a Singaporean singer-songwriter and producer.")


@pytest.fixture
def net(monkeypatch):
    from app import blurbs

    class Calls(list):
        down = False
    calls = Calls()

    def fake(url, timeout=8):
        calls.append(url)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        if calls.down:
            raise OSError("HTTP Error 429: Too Many Requests")
        if "wikipedia" in url:
            s = q["gsrsearch"].lower()
            pages = WRONG + [SOFTSCARS] if "softscars" in s else [YEULE] if "yeule" in s else []
            return {"query": {"pages": pages}}
        return {}
    monkeypatch.setattr(blurbs, "_get_json", fake)
    return calls


def test_picks_the_album_not_the_film(client, net):
    b = client.get("/api/blurb", params={"kind": "album", "folder": ALBUM}).json()
    assert b["source"] == "Wikipedia" and b["title"] == "Softscars"
    assert b["text"].startswith("Softscars is the third studio album") and "\n\nIt was preceded" in b["text"]
    assert b["url"] == "https://en.wikipedia.org/wiki/Softscars"
    n = len(net)
    assert client.get("/api/blurb", params={"kind": "album", "folder": ALBUM}).json()["title"] == "Softscars"
    assert len(net) == n                                     # cached: no second lookup


def test_artist_and_misses(client, net):
    assert client.get("/api/blurb", params={"kind": "artist", "name": "yeule"}).json()["title"] == "Yeule"
    miss = client.get("/api/blurb", params={"kind": "artist", "name": "The Nowhere Trio"}).json()
    assert miss["text"] is None
    n = len(net)
    client.get("/api/blurb", params={"kind": "artist", "name": "The Nowhere Trio"})
    assert len(net) == n                                     # the miss is remembered too


def test_source_down_is_not_cached(client, net):
    net.down = True
    b = client.get("/api/blurb", params={"kind": "album", "folder": ALBUM}).json()
    assert b["text"] is None and b["unavailable"] is True
    net.down = False
    assert client.get("/api/blurb", params={"kind": "album", "folder": ALBUM}).json()["title"] == "Softscars"


def test_owner_hides_and_refreshes(client, other, net):
    b = client.get("/api/blurb", params={"kind": "album", "folder": ALBUM}).json()
    other.post("/api/auth/register", json={"username": "guest", "password": "hunter2hunter2"})
    assert other.post("/api/blurb/hide", json={"kind": "album", "key": b["key"]}).status_code == 403
    assert client.post("/api/blurb/hide", json={"kind": "album", "key": b["key"]}).json() == {"ok": True}
    h = other.get("/api/blurb", params={"kind": "album", "folder": ALBUM}).json()
    assert h["text"] is None and h["hidden"] is True
    n = len(net)
    other.get("/api/blurb", params={"kind": "album", "folder": ALBUM, "refresh": True})
    assert len(net) == n                                     # only the owner can force a lookup
    assert client.get("/api/blurb", params={"kind": "album", "folder": ALBUM, "refresh": True}).json()["title"] == "Softscars"


def test_matching_rules():
    from app import blurbs
    assert blurbs.clean_title("Life's Rich Pageant (Deluxe Edition)") == "Life's Rich Pageant"
    assert blurbs.clean_title("Blue [FLAC 24bit]") == "Blue"
    assert blurbs.clean_title("Music Has the Right to Children") == "Music Has the Right to Children"
    p = page("Lifes Rich Pageant", "1986 studio album by R.E.M.", "Lifes Rich Pageant is the fourth studio album by R.E.M.")
    assert blurbs._album_match(p, "Life's Rich Pageant", "R.E.M.")
    assert not blurbs._album_match(p, "Life's Rich Pageant", "Radiohead")          # someone else's
    assert blurbs._artist_match(page("R.E.M.", "American rock band", "R.E.M. was a rock band."), "REM")
    assert not blurbs._artist_match(page("Blue", "colour", "Blue is a colour."), "Blue")
    assert blurbs._lastfm_text({"content": 'A record by yeule, about bodies and the internet, '
                                'released by Ninja Tune in 2023 to wide acclaim. <a href="x">Read more on Last.fm</a>. '
                                "User-contributed text is available under the Creative Commons"}) == (
        "A record by yeule, about bodies and the internet, released by Ninja Tune in 2023 to wide acclaim.")
