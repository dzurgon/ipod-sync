"""Playlist write-path + download endpoints, against the sample library."""

import io
import json
import zipfile
from pathlib import Path


def test_legacy_m3u_imported(client):
    pls = client.get("/api/playlists").json()["playlists"]
    legacy = next(p for p in pls if p["name"] == "Legacy")
    assert legacy["n_tracks"] == 1 and legacy["n_missing"] == 0


def test_playlist_crud_roundtrips_to_m3u(client):
    p = client.post("/api/playlists", json={"name": "Road Trip!"}).json()
    assert p["name"] == "Road Trip"
    m3u = client.pls / "jimin" / "Road Trip.m3u"
    assert m3u.read_text() == "#EXTM3U\n"

    folder = "0_POP/Charli XCX/BRAT (2025)"
    assert client.post(f"/api/playlists/{p['id']}/tracks", json={"folder": folder}).json()["added"] == 2
    assert client.post(f"/api/playlists/{p['id']}/tracks", json={"folder": folder}).json()["added"] == 0
    lines = m3u.read_text().splitlines()[1:]
    assert lines == [f"{folder}/01 - 360.flac", f"{folder}/02 - Club classics.flac"]

    items = client.get(f"/api/playlists/{p['id']}").json()["items"]
    client.post(f"/api/playlists/{p['id']}/items/{items[1]['item_id']}/move", json={"delta": -1})
    assert m3u.read_text().splitlines()[1].endswith("Club classics.flac")
    client.delete(f"/api/playlists/{p['id']}/items/{items[0]['item_id']}")
    assert len(m3u.read_text().splitlines()) == 2

    assert client.post("/api/playlists", json={"name": "road trip"}).status_code == 409
    client.delete(f"/api/playlists/{p['id']}")
    assert not m3u.exists() and (client.pls / "jimin" / "Road Trip.m3u.deleted").exists()


def test_download_track_and_album(client):
    r = client.get("/download/track/0_POP/Charli XCX/BRAT (2025)/01 - 360.flac")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert client.get("/download/track/../../etc/passwd").status_code == 404

    r = client.get("/download/album", params={"folder": "0_POP/Charli XCX/BRAT (2025)"})
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert "Charli XCX - BRAT (2025)/01 - 360.flac" in z.namelist()
    assert z.read("Charli XCX - BRAT (2025)/01 - 360.flac") == b"fLaC01 - 360.flac"


def test_download_playlist_zip(client):
    pid = next(p["id"] for p in client.get("/api/playlists").json()["playlists"] if p["name"] == "Legacy")
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/download/playlist/{pid}").content))
    names = z.namelist()
    assert "Legacy/01 - yeule - sulky baby.flac" in names
    assert z.read("Legacy/Legacy.m3u").decode().splitlines() == ["#EXTM3U", "01 - yeule - sulky baby.flac"]


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\0" * 32


def _folders(client):
    return {f["rel_dir"]: f for f in client.get("/api/folder-art").json()["artists"]}


def test_artist_folders_indexed(client):
    f = _folders(client)
    assert "0_FOLK/Pete Seeger" in f and f["0_FOLK/Pete Seeger"]["image"] is None
    assert not any("Passion Pit" in d for d in f)          # inferred artists have no folder


def test_same_name_convention_detected_on_scan(client):
    lib = Path(client.get("/healthz").json()["music_root"])
    (lib / "0_FOLK/Pete Seeger/pete seeger.JPG").write_bytes(JPG)   # case-insensitive
    client.post("/api/scan")
    assert _folders(client)["0_FOLK/Pete Seeger"]["image"] == "0_FOLK/Pete Seeger/pete seeger.JPG"


def test_art_added_on_disk_shows_without_scan(client):
    lib = Path(client.get("/healthz").json()["music_root"])
    genre = client.get("/api/folder-art").json()["genres"][0]["rel_dir"]
    img = lib / genre / f"{genre}.jpg"
    img.write_bytes(JPG)
    assert next(g for g in client.get("/api/folder-art").json()["genres"]
                if g["rel_dir"] == genre)["image"] == f"{genre}/{genre}.jpg"
    img.unlink()                                           # and removal is noticed too
    assert next(g for g in client.get("/api/folder-art").json()["genres"]
                if g["rel_dir"] == genre)["image"] is None


def test_artwork_is_revalidated_but_audio_is_not(client):
    lib = Path(client.get("/healthz").json()["music_root"])
    img = lib / "0_FOLK/Pete Seeger/Pete Seeger.jpg"
    img.write_bytes(JPG)
    r = client.get("/media/0_FOLK/Pete Seeger/Pete Seeger.jpg")
    assert r.headers["cache-control"] == "no-cache" and r.headers.get("etag")
    assert client.get("/media/0_FOLK/Pete Seeger/Pete Seeger.jpg",
                      headers={"If-None-Match": r.headers["etag"]}).status_code == 304
    img.write_bytes(PNG)                                   # replaced in place, same name
    assert client.get("/media/0_FOLK/Pete Seeger/Pete Seeger.jpg",
                      headers={"If-None-Match": r.headers["etag"]}).content == PNG
    track = next(lib.rglob("*.flac")).relative_to(lib).as_posix()
    assert "cache-control" not in client.get("/media/" + track).headers


def test_audio_served_with_real_types(client, monkeypatch):
    lib = Path(client.get("/healthz").json()["music_root"])
    track = next(lib.rglob("*.flac")).relative_to(lib).as_posix()
    r = client.get("/media/" + track, headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.headers["content-type"] == "audio/flac"
    import app.main as m
    monkeypatch.setattr(m.shutil, "which", lambda _: None)
    assert client.get("/stream/" + track).status_code == 501      # no ffmpeg → clear error


def test_stream_converts_once_and_serves_a_seekable_file(client, monkeypatch, tmp_path):
    import app.main as m
    calls = tmp_path / "calls"
    fake = tmp_path / "ffmpeg"                  # stand-in: writes 1000 bytes to its output path
    fake.write_text(f'#!/bin/sh\necho x >> "{calls}"\nfor a; do out="$a"; done\n'
                    'head -c 1000 /dev/zero > "$out"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(m.shutil, "which", lambda _: str(fake))
    monkeypatch.setattr(m.config, "CACHE_DIR", tmp_path / "cache")
    lib = Path(client.get("/healthz").json()["music_root"])
    a, b = [t.relative_to(lib).as_posix() for t in sorted(lib.rglob("*.flac"))[:2]]

    r = client.get("/stream/" + a)
    assert r.status_code == 200 and r.headers["content-length"] == "1000"   # length known
    r = client.get("/stream/" + a, headers={"Range": "bytes=500-"})
    assert r.status_code == 206 and len(r.content) == 500                    # seekable
    assert calls.read_text().count("x") == 1                                 # converted once

    monkeypatch.setattr(m.config, "CACHE_MAX_BYTES", 1500)                    # room for one
    client.get("/stream/" + b)
    assert len(list((tmp_path / "cache").glob("*.flac"))) == 1


def test_scan_summary_counts(client):
    r = client.post("/api/scan").json()
    assert r["added"] == 0 and r["pruned"] == 0 and r["tracks"] > 0
    assert {"folder_images", "playlists", "seconds"} <= r.keys()


def test_upload_writes_convention_file(client):
    lib = Path(client.get("/healthz").json()["music_root"])
    r = client.post("/api/folder-art/upload", data={"rel_dir": "0_FOLK/Pete Seeger"},
                    files={"file": ("x.png", PNG, "image/png")})
    assert r.json()["image"] == "0_FOLK/Pete Seeger/Pete Seeger.png"
    # a second upload in another format replaces it rather than piling up
    client.post("/api/folder-art/upload", data={"rel_dir": "0_FOLK/Pete Seeger"},
                files={"file": ("x.jpg", JPG, "image/jpeg")})
    imgs = sorted(p.name for p in (lib / "0_FOLK/Pete Seeger").iterdir() if p.is_file())
    assert imgs == ["Pete Seeger.jpg"]
    pete = next(a for a in client.get("/api/library?view=artist").json()["items"]
                if a["artist"] == "Pete Seeger")
    assert pete["image"] == "0_FOLK/Pete Seeger/Pete Seeger.jpg"

    bad = client.post("/api/folder-art/upload", data={"rel_dir": "0_FOLK/Pete Seeger"},
                      files={"file": ("x.txt", b"hello", "text/plain")})
    assert bad.status_code == 400
    assert client.post("/api/folder-art/upload", data={"rel_dir": "../../etc"},
                       files={"file": ("x.png", PNG, "image/png")}).status_code == 404


def test_fetch_uses_exact_match_only(client, monkeypatch):
    from app import folder_art
    calls = []
    def fake_get(url, timeout=15):
        calls.append(url)
        if "api.deezer.com" in url:
            return json.dumps({"data": [
                {"name": "Pete Seeger & Friends", "nb_fan": 9999, "picture_xl": "https://x/artist/aaa/1.jpg"},
                {"name": "pete seeger", "nb_fan": 10, "picture_xl": "https://x/artist/bbb/1.jpg"},
                {"name": "Pete Seeger", "nb_fan": 5, "picture_xl": "https://x/images/artist//1000x1000-0.jpg"},
            ]}).encode()
        return JPG
    monkeypatch.setattr(folder_art, "_get", fake_get)
    r = client.post("/api/folder-art/fetch", json={"rel_dir": "0_FOLK/Pete Seeger"})
    assert r.json()["image"] == "0_FOLK/Pete Seeger/Pete Seeger.jpg"
    assert calls[-1] == "https://x/artist/bbb/1.jpg"       # exact name, real photo, not the placeholder

    monkeypatch.setattr(folder_art, "_get", lambda url, timeout=15: b'{"data": []}')
    assert client.post("/api/folder-art/fetch", json={"rel_dir": "0_POP/Charli XCX"}).status_code == 404


def test_genre_folders_indexed_and_fetched(client, monkeypatch):
    from app import config, folder_art
    g = {x["rel_dir"]: x for x in client.get("/api/folder-art").json()["genres"]}
    assert g["0_POP"]["genre"] == "POP" and g["0_POP"]["image"] is None

    monkeypatch.setitem(config.GENRE_ART_SOURCES, "JAZZ", "wikipedia:KWUR")
    def fake_get(url, timeout=15):
        if url.endswith("/genre"):
            return json.dumps({"data": [
                {"name": "Pop", "picture_xl": "https://x/images/misc/pop/1000x1000-0.jpg"}]}).encode()
        if "wikipedia.org" in url:
            assert url.endswith("/summary/KWUR")
            return json.dumps({"originalimage": {"source": "https://w/Kwur_splotch.png"}}).encode()
        return PNG if url.endswith(".png") else JPG
    monkeypatch.setattr(folder_art, "_get", fake_get)

    r = client.post("/api/folder-art/fetch", json={"rel_dir": "0_POP"})
    assert r.json()["image"] == "0_POP/0_POP.jpg"                  # Deezer "Pop" by label
    r = client.post("/api/folder-art/fetch", json={"rel_dir": "0_JAZZ"})
    assert r.json()["image"] == "0_JAZZ/0_JAZZ.png"                # wikipedia alias, png kept
    assert client.post("/api/folder-art/fetch", json={"rel_dir": "0_FOLK"}).status_code == 404
    # the genre's own artwork must not be mistaken for anything else on rescan
    client.post("/api/scan")
    g = {x["rel_dir"]: x for x in client.get("/api/folder-art").json()["genres"]}
    assert g["0_POP"]["image"] == "0_POP/0_POP.jpg"
    assert client.get("/api/stats").json()["tracks"] == 14


def test_album_cover_upload_becomes_baseline_jpeg(client):
    from PIL import Image
    lib = Path(client.get("/healthz").json()["music_root"])
    album = "0_POP/Charli XCX/BRAT (2025)"
    (lib / album / "cover.png").write_bytes(PNG)              # an older cover in another format
    buf = io.BytesIO()
    Image.new("RGBA", (2000, 1500), (138, 206, 0, 255)).save(buf, "PNG")

    r = client.post("/api/folder-art/upload", data={"rel_dir": album},
                    files={"file": ("brat.png", buf.getvalue(), "image/png")})
    assert r.json()["image"] == f"{album}/cover.jpg"
    covers = sorted(p.name for p in (lib / album).iterdir() if p.name.startswith("cover"))
    assert covers == ["cover.jpg"]
    img = Image.open(lib / album / "cover.jpg")
    assert img.format == "JPEG" and img.size == (1000, 750) and not img.info.get("progressive")
    assert client.get("/art/" + album).content == (lib / album / "cover.jpg").read_bytes()

    # artist-less album folders count as albums too; folders above albums are not albums
    r = client.post("/api/folder-art/upload", data={"rel_dir": "0_POP/Passion Pit - Gossamer (2013)"},
                    files={"file": ("x.jpg", buf.getvalue(), "image/png")})
    assert r.status_code == 200
    assert client.post("/api/folder-art/upload", data={"rel_dir": "0_POP/Charli"},
                       files={"file": ("x.png", PNG, "image/png")}).status_code == 404


def test_page_urls_serve_the_app(client):
    for url in ("/library/0_FOLK/Pete Seeger", "/album/0_POP/Charli XCX/BRAT (2025)",
                "/artist/Charli XCX", "/playlists", "/playlist/1", "/albums", "/search?q=brat"):
        r = client.get(url)
        assert r.status_code == 200 and "<title>Aquaria" in r.text, url
    assert client.get("/api/stats").headers["content-type"].startswith("application/json")
    assert client.get("/nope").status_code == 404


def _real_jpeg(color="navy", size=(1400, 1400)):
    from PIL import Image
    b = io.BytesIO(); Image.new("RGB", size, color).save(b, "JPEG"); return b.getvalue()


def test_missing_album_covers_listed_and_fetched(client, monkeypatch):
    from app import folder_art
    missing = {a["rel_dir"]: a for a in client.get("/api/folder-art").json()["albums_missing"]}
    assert "0_POP/Charli XCX/BRAT (2025)" not in missing             # has cover.jpg
    rh = missing["0_ROCK/Radiohead/OK Computer (1997)"]
    assert (rh["artist"], rh["album"], rh["year"]) == ("Radiohead", "OK Computer", 1997)

    # 1) art embedded in the files wins, no network
    monkeypatch.setattr(folder_art, "embedded_art", lambda files: _real_jpeg("red"))
    monkeypatch.setattr(folder_art, "_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no net")))
    r = client.post("/api/folder-art/fetch", json={"rel_dir": "0_ROCK/Radiohead/OK Computer (1997)"}).json()
    assert r == {"image": "0_ROCK/Radiohead/OK Computer (1997)/cover.jpg", "source": "embedded in the files"}
    assert client.get("/art/0_ROCK/Radiohead/OK Computer (1997)").headers["content-type"] == "image/jpeg"

    # 2) else Deezer, exact artist + title only (bracketed tags ignored)
    monkeypatch.setattr(folder_art, "embedded_art", lambda files: None)
    def fake_get(url, timeout=15):
        if "api.deezer.com" in url:
            return json.dumps({"data": [
                {"title": "We Shall Overcome (Live)", "artist": {"name": "Pete Seeger Tribute"}, "cover_xl": "https://d/wrong.jpg"},
                {"title": "We Shall Overcome [Remastered]", "artist": {"name": "Pete Seeger"}, "cover_xl": "https://d/right.jpg"},
            ]}).encode()
        assert url == "https://d/right.jpg"
        return _real_jpeg()
    monkeypatch.setattr(folder_art, "_get", fake_get)
    r = client.post("/api/folder-art/fetch", json={"rel_dir": "0_FOLK/Pete Seeger/We Shall Overcome (1963)"}).json()
    assert r["source"] == "Deezer"

    # 3) else iTunes, preferring the folder's year; 4) nothing → 404
    monkeypatch.setattr(folder_art, "_itunes_last", 0.0)
    monkeypatch.setattr(folder_art.time, "sleep", lambda s: None)
    def fake_get2(url, timeout=15):
        if "api.deezer.com" in url:
            return b'{"data": []}'
        if "itunes.apple.com" in url:
            return json.dumps({"results": [
                {"artistName": "yeule", "collectionName": "softscars", "releaseDate": "2024-01-01",
                 "artworkUrl100": "https://i/2024/100x100bb.jpg"},
                {"artistName": "yeule", "collectionName": "softscars", "releaseDate": "2023-09-22",
                 "artworkUrl100": "https://i/2023/100x100bb.jpg"}]}).encode()
        assert url == "https://i/2023/1000x1000bb.jpg"
        return _real_jpeg()
    monkeypatch.setattr(folder_art, "_get", fake_get2)
    assert client.post("/api/folder-art/fetch", json={"rel_dir": "0_ELECTRONIC/yeule/softscars (2023)"}).json()["source"] == "iTunes"
    assert client.post("/api/folder-art/fetch", json={"rel_dir": "0_POP/Charli XCX/how i'm feeling now (2020)"}).status_code == 404

    left = {a["rel_dir"] for a in client.get("/api/folder-art").json()["albums_missing"]}
    assert "0_ROCK/Radiohead/OK Computer (1997)" not in left and "0_POP/Charli XCX/how i'm feeling now (2020)" in left


def test_album_lookup_names_from_folder_conventions():
    from app.folder_art import lookup_names
    assert lookup_names("", "Double Cup_DJ Rashad") == ("DJ Rashad", "Double Cup")
    assert lookup_names("", "Techno Bass- The Mission_various.artists") == ("various artists", "Techno Bass- The Mission")
    assert lookup_names("Black Sabbath", "Black Sabbath - Technical Ecstasy") == ("Black Sabbath", "Technical Ecstasy")
    assert lookup_names("Beck", "Odelay") == ("Beck", "Odelay")
    assert lookup_names("", "KWUR 90.3 FM Presents.. UNDERGROUND") == ("", "KWUR 90.3 FM Presents.. UNDERGROUND")


def test_sideways_phone_photo_is_stored_upright(client):
    from PIL import Image
    from app import folder_art
    img = Image.new("RGB", (1200, 400), "red")              # landscape pixels…
    exif = img.getexif(); exif[0x0112] = 6                   # …that the phone says to rotate 90°
    raw = io.BytesIO(); img.save(raw, "JPEG", exif=exif)
    out = Image.open(io.BytesIO(folder_art.to_jpeg(raw.getvalue())))
    assert out.size == (333, 1000) and 0x0112 not in out.getexif()   # upright (and ≤ 1000 px)
    pid = client.post("/api/playlists", json={"name": "Phone pic"}).json()["id"]
    client.post(f"/api/playlists/{pid}/cover", files={"file": ("p.jpg", raw.getvalue(), "image/jpeg")})
    assert Image.open(io.BytesIO(client.get(f"/playlist-cover/{pid}").content)).size == (333, 1000)


def test_favicon(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"] == "image/x-icon" and r.content[:4] == b"\0\0\1\0"
    assert '<link rel="icon" id="favicon" href="/favicon.ico"' in client.get("/").text


def test_home_screen_icon(client):
    assert '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">' in client.get("/").text
    for path in ("/static/apple-touch-icon.png", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
        r = client.get(path)                      # iOS falls back to the root paths
        assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n", path
    m = client.get("/static/manifest.webmanifest").json()
    assert {i["sizes"] for i in m["icons"]} == {"180x180", "192x192", "512x512"}


def test_playlist_about_is_written_by_its_owner(client, other):
    pid = client.post("/api/playlists", json={"name": "Night drive"}).json()["id"]
    assert client.get(f"/api/playlists/{pid}").json()["about"] is None
    r = client.patch(f"/api/playlists/{pid}", json={"about": "  Slow synths for the highway.\n\nBest after 2am.  "}).json()
    assert r["about"] == "Slow synths for the highway.\n\nBest after 2am." and r["is_public"] is True
    other.post("/api/auth/register", json={"username": "roomie", "password": "correct horse"})
    assert other.get(f"/api/playlists/{pid}").json()["about"].startswith("Slow synths")      # others read it
    assert other.patch(f"/api/playlists/{pid}", json={"about": "mine now"}).status_code in (403, 404)
    client.patch(f"/api/playlists/{pid}", json={"is_public": False})                          # untouched by this
    assert client.get(f"/api/playlists/{pid}").json()["about"].startswith("Slow synths")
    assert len(client.patch(f"/api/playlists/{pid}", json={"about": "x" * 5000}).json()["about"]) == 2000
    assert client.patch(f"/api/playlists/{pid}", json={"about": "   "}).json()["about"] is None


def test_ipod_tab_icons_are_served(client):
    for n in ("music", "play", "pause", "blank"):
        r = client.get(f"/static/ipod-{n}.ico")
        assert r.status_code == 200 and r.content[:4] == b"\0\0\1\0", n


def test_heart_likes_into_a_private_liked_playlist(client, other):
    """The ♥ in the player: liking makes the viewer's private "Liked" playlist (an .m3u like any
    other), unliking takes the song out; it's per user, and signed-out viewers have none."""
    a, b = "0_POP/Charli XCX/BRAT (2025)/01 - 360.flac", "0_POP/Charli XCX/BRAT (2025)/02 - Club classics.flac"
    assert client.get("/api/liked").json() == {"rel_paths": [], "playlist_id": None}
    r = client.put("/api/liked", json={"rel_path": a, "liked": True}).json()
    assert r["liked"] and r["playlist_id"]
    client.put("/api/liked", json={"rel_path": b, "liked": True})
    client.put("/api/liked", json={"rel_path": a, "liked": True})             # twice: still once
    assert client.get("/api/liked").json() == {"rel_paths": [a, b], "playlist_id": r["playlist_id"]}
    pl = client.get(f"/api/playlists/{r['playlist_id']}").json()
    assert pl["name"] == "Liked" and not pl["is_public"]
    assert (client.pls / "jimin" / "Liked.m3u").read_text().splitlines()[1:] == [a, b]

    client.put("/api/liked", json={"rel_path": a, "liked": False})
    assert client.get("/api/liked").json()["rel_paths"] == [b]
    assert (client.pls / "jimin" / "Liked.m3u").read_text().splitlines()[1:] == [b]
    assert client.put("/api/liked", json={"rel_path": "nope.flac", "liked": True}).status_code == 404

    assert other.get("/api/liked").json() == {"rel_paths": [], "playlist_id": None}   # signed out
    assert other.put("/api/liked", json={"rel_path": a, "liked": True}).status_code == 401
    assert all(p["name"] != "Liked" for p in other.get("/api/playlists").json()["playlists"])
