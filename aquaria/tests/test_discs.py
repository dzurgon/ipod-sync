"""Albums stored as Disc N sub-folders are one album; covers are found in any capitalisation;
changes made on disk outside Aquaria are noticed and rescanned."""

from pathlib import Path

from app.parser import album_folder_of, parse_rel_path

AHDN = "0_ROCK/The Beatles/A Hard Day's Night (1964)"


def test_parser_folds_disc_folders_into_the_album():
    t = parse_rel_path(f"{AHDN}/Disc 2 - Mono [PC-108]/03 - If I Fell (RS1 Take 15).flac")
    assert (t.artist, t.album, t.year, t.disc_no, t.track_no, t.title) == (
        "The Beatles", "A Hard Day's Night", 1964, 2, 3, "If I Fell (RS1 Take 15)")
    assert album_folder_of(t.rel_path) == AHDN
    t = parse_rel_path("0_POP/Passion Pit - Gossamer (2013)/CD1/01. Take a Walk.flac")
    assert (t.artist, t.album, t.disc_no) == ("Passion Pit", "Gossamer", 1)
    assert album_folder_of(t.rel_path) == "0_POP/Passion Pit - Gossamer (2013)"
    # Not disc folders: left exactly as before.
    t = parse_rel_path("0_JAZZ/Kamasi Washington - The Epic  3 Cd/Volume 1 - The Plan/01 - Change.flac")
    assert (t.album, t.disc_no) == ("Volume 1 - The Plan", None)
    assert album_folder_of("0_POP/Charli XCX/BRAT (2025)/01 - 360.flac") == "0_POP/Charli XCX/BRAT (2025)"


def lib(client):
    return Path(client.get("/healthz").json()["music_root"])


def make_beatles(root: Path):
    for disc, names in (("Disc 1 - Stereo [PC-107]", ["01 - A Hard Day's Night.flac", "02 - I Should Have Known Better.flac"]),
                        ("Disc 2 - Mono [PC-108]", ["01 - A Hard Day's Night.flac", "02 - I Should Have Known Better.flac"])):
        d = root / AHDN / disc
        d.mkdir(parents=True)
        for n in names:
            (d / n).write_bytes(b"fLaC" + disc.encode() + n.encode())
    (root / AHDN / "Disc 1 - Stereo [PC-107]" / "Cover.JPG").write_bytes((root / "0_POP/Charli XCX/BRAT (2025)/cover.jpg").read_bytes())


def test_disc_album_is_one_album_everywhere(client):
    root = lib(client)
    make_beatles(root)
    client.post("/api/scan")
    albums = [a for a in client.get("/api/library", params={"view": "all_albums"}).json()["items"]
              if a["artist"] == "The Beatles"]
    assert [(a["album"], a["folder"], a["n_tracks"]) for a in albums] == [("A Hard Day's Night", AHDN, 4)]
    tracks = client.get("/api/album", params={"folder": AHDN}).json()["tracks"]
    assert [(t["disc_no"], t["track_no"]) for t in tracks] == [(1, 1), (1, 2), (2, 1), (2, 2)]
    assert client.get("/art/" + AHDN).status_code == 200                     # Cover.JPG, a disc deeper
    assert AHDN not in [m["rel_dir"] for m in client.get("/api/folder-art").json()["albums_missing"]]
    disc = client.get("/api/files", params={"path": AHDN + "/Disc 2 - Mono [PC-108]"}).json()
    assert disc["album"] == AHDN                                              # "Open album" → the whole album
    assert client.get("/api/files", params={"path": "0_ROCK/The Beatles"}).json()["album"] is None


def test_cover_names_any_case(client):
    from app import folder_art
    root = lib(client)
    d = root / "0_POP/Charli XCX/BRAT (2025)"
    (d / "cover.jpg").rename(d / "FOLDER.JPG")
    assert folder_art.album_cover(d).name == "FOLDER.JPG"
    (d / "FOLDER.JPG").rename(d / "Cover.Jpg")
    assert folder_art.album_cover(d).name == "Cover.Jpg"


def test_changes_on_disk_are_noticed(client):
    from app import config, indexer, main
    root = lib(client)
    v = client.get("/api/stats").json()["version"]
    assert indexer.fingerprint(config.MUSIC_ROOT) == indexer.LAST_FP           # nothing changed yet
    make_beatles(root)                                                        # e.g. Syncthing drops an album in
    assert indexer.fingerprint(config.MUSIC_ROOT) != indexer.LAST_FP
    main._scan_and_sync()                                                     # what the autoscanner then runs
    s = client.get("/api/stats").json()
    assert s["version"] > v and indexer.fingerprint(config.MUSIC_ROOT) == indexer.LAST_FP
    assert any(a["album"] == "A Hard Day's Night"
               for a in client.get("/api/library", params={"view": "all_albums"}).json()["items"])
