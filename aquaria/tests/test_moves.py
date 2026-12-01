"""Renaming / moving library folders from the web UI: playlists follow, old paths resolve,
and an iPod that still has the old layout ends up right after its next sync."""

import os
import shutil
import sys
from pathlib import Path

H = {"X-Aquaria-Token": "host-secret"}
SIG = "300000000000A2700149D8299"
OLD = "0_POP/Charli XCX/BRAT (2025)"
NEW = "0_POP/Charli XCX/BRAT (Deluxe) (2025)"


def lib(client):
    return Path(client.get("/healthz").json()["music_root"])


def track_id(client, rel):
    from app import state
    return state.conn.execute("SELECT id FROM tracks WHERE rel_path=?", (rel,)).fetchone()["id"]


def test_rename_album_rewrites_playlists_and_keeps_ids(client):
    song = f"{OLD}/01 - 360.flac"
    tid = track_id(client, song)
    a = client.post("/api/playlists", json={"name": "Party"}).json()["id"]
    b = client.post("/api/playlists", json={"name": "Gym"}).json()["id"]
    client.post(f"/api/playlists/{a}/tracks", json={"folder": OLD})
    client.post(f"/api/playlists/{b}/tracks", json={"rel_paths": [song]})

    r = client.post("/api/library/move", json={"src": OLD, "dst": NEW}).json()
    assert (r["tracks"], r["references"], r["playlists"], r["files"]) == (2, 3, 2, 2)
    assert r["message"] == ("Moved to “BRAT (Deluxe) (2025)” (2 tracks) — updated 3 playlist references "
                            "in 2 playlists (2 files)")
    assert not (lib(client) / OLD).exists() and (lib(client) / NEW / "01 - 360.flac").is_file()
    assert track_id(client, f"{NEW}/01 - 360.flac") == tid                  # same track, same id
    items = client.get(f"/api/playlists/{a}").json()["items"]
    assert [i["raw_line"] for i in items] == [f"{NEW}/01 - 360.flac", f"{NEW}/02 - Club classics.flac"]
    assert all(i["album"] == "BRAT (Deluxe)" for i in items)                # re-parsed from the new name
    m3u = (client.pls / "jimin" / "Gym.m3u").read_text()
    assert f"{NEW}/01 - 360.flac" in m3u and OLD + "/" not in m3u
    assert client.get("/album/" + NEW).status_code == 200


def test_move_artist_folder_to_another_genre_and_back(client):
    from app import moves, state
    client.post("/api/playlists", json={"name": "Mix"})
    r = client.post("/api/library/move", json={"src": "0_POP/Charli XCX", "dst": "0_ELECTRONIC/Charli XCX"}).json()
    assert r["tracks"] == 3 and r["references"] == 0
    assert r["message"].endswith("no playlists referenced it")
    assert moves.current_path(state.conn, f"{OLD}/01 - 360.flac") == "0_ELECTRONIC/Charli XCX/BRAT (2025)/01 - 360.flac"
    client.post("/api/library/move", json={"src": "0_ELECTRONIC/Charli XCX", "dst": "0_POP/Charli XCX"})
    # Back where it started: no loop, and the old path is simply live again.
    assert moves.current_path(state.conn, f"{OLD}/01 - 360.flac") == f"{OLD}/01 - 360.flac"
    assert state.conn.execute("SELECT genre FROM tracks WHERE rel_path=?", (f"{OLD}/01 - 360.flac",)).fetchone()[0] == "POP"


def test_bad_moves_are_refused(client):
    for dst, why in [(f"{OLD}: Deluxe", "character the iPod can't store"),
                     ("0_POP/Charli XCX/BRAT.", "can't end with a dot"),
                     ("0_POP/Passion Pit - Gossamer (2013)", "already exists"),
                     (f"{OLD}/inside", "inside itself"),
                     ("../../etc/x", "use a path like")]:
        r = client.post("/api/library/move", json={"src": OLD, "dst": dst})
        assert r.status_code == 400 and why in r.json()["detail"], (dst, r.json())
    assert client.post("/api/library/move", json={"src": "0_POP/Nope", "dst": "0_POP/X"}).status_code == 400
    assert (lib(client) / OLD).is_dir()


def test_rename_then_ipod_playlist_with_old_path_then_sync(client, tmp_path, monkeypatch):
    """The required scenario: the album is renamed on the web UI; before the iPod syncs, a song
    from it is added to a playlist on the iPod (so Rockbox writes the OLD path); then the iPod
    syncs. Everything should line up: the playlist, the plays, and the files on the iPod."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server" / "scripts"))
    import aquaria_sync as host
    root = lib(client)
    client.post(f"/api/host/ipods/{SIG}/seen", headers=H, json={"metadata": {}})
    client.post("/api/ipods", json={"signature": SIG, "name": "JiminPod"})

    # The iPod as the last sync left it: the old album folder — the audio as on the server (same
    # bytes + mtimes), the cover as the small copy the sync writes (with the original's mtime).
    from PIL import Image
    from app import config, folder_art
    Image.new("RGB", (900, 900), "lime").save(root / OLD / "cover.jpg")
    ipod = tmp_path / "ipod"
    shutil.copytree(root / OLD, ipod / "FLAC" / OLD, copy_function=shutil.copy2)
    small = folder_art.ipod_art(root / OLD / "cover.jpg", config.IPOD_ART_DIR, config.IPOD_ART_PX)
    shutil.copyfile(small, ipod / "FLAC" / OLD / "cover.jpg")
    st = (root / OLD / "cover.jpg").stat()
    os.utime(ipod / "FLAC" / OLD / "cover.jpg", ns=(st.st_atime_ns, st.st_mtime_ns))

    # 1. Renamed on the web UI.
    assert client.post("/api/library/move", json={"src": OLD, "dst": NEW}).status_code == 200

    # 2. On the iPod (not synced yet), a playlist gets a song from it — with the old path.
    (ipod / "Playlists").mkdir()
    (ipod / "Playlists" / "Run.m3u8").write_text(
        f"﻿#EXTM3U\n/<HDD0>/FLAC/{OLD}/02 - Club classics.flac\n", encoding="utf-8")
    (ipod / ".rockbox").mkdir()
    (ipod / ".rockbox" / "playback.log").write_text(f"1763000000:150000:160000:/<HDD0>/FLAC/{OLD}/01 - 360.flac\n")

    # 3. The sync, step by step as ipod-sync.sh runs it, with the host script talking to Aquaria.
    def api(method, path, body=None, ok404=False):
        r = client.request(method, path, json=body, headers=H)
        if ok404 and r.status_code == 404:
            return None
        assert r.status_code < 300, r.text
        return r.json()

    def fetch(path):
        r = client.get(path, headers=H)
        return r.content if r.status_code == 200 else None
    monkeypatch.setattr(host, "api", api)
    monkeypatch.setattr(host, "fetch", fetch)
    ns = lambda **k: type("A", (), k)()

    host.cmd_pull(ns(mount=str(ipod), sig=SIG))                            # 3a. import iPod playlists
    host.cmd_plays(ns(mount=str(ipod), sig=SIG))                           #     (plays, at the end)
    stage = tmp_path / "stage"
    host.cmd_stage(ns(mount=str(ipod), sig=SIG, music_root=str(root), out=str(stage)))   # 3b. the plan
    host.cmd_relocate(ns(stage=str(stage / "music"), dest=str(ipod / "FLAC")))           # 3c. moves on the iPod

    # The imported playlist points at the album's new path…
    run = next(p for p in client.get("/api/playlists").json()["playlists"] if p["name"] == "Run")
    item, = client.get(f"/api/playlists/{run['id']}").json()["items"]
    assert item["raw_line"] == f"{NEW}/02 - Club classics.flac" and item["title"] == "Club classics"
    # …and so does the copy pushed back to the iPod.
    assert (stage / "playlists" / "Run.m3u").read_text().splitlines()[1] == f"/FLAC/{NEW}/02 - Club classics.flac"
    # The iPod's album folder was renamed in place (same files, nothing to copy), the old one is gone.
    assert sorted(p.name for p in (ipod / "FLAC" / NEW).iterdir()) == ["01 - 360.flac", "02 - Club classics.flac", "cover.jpg"]
    assert not (ipod / "FLAC" / OLD).exists()
    # The play logged against the old path was recognised.
    played = client.get("/api/plays").json()["plays"]
    assert [(p["title"], p["album"]) for p in played] == [("360", "BRAT (Deluxe)")]
    # The original iPod playlist was kept as .imported (not deleted).
    assert (ipod / "Playlists" / "Run.m3u8.imported").is_file()


def test_old_paths_keep_working_after_a_rename(client):
    """Links made before a rename — an Activity row, a remembered tab, the play queue, a
    Files bookmark — all reach the album at its new place."""
    from app import state
    root = lib(client)
    song = "01 - 360.flac"
    # An Activity row from a sync that added the album under its old name.
    state.conn.execute("INSERT INTO activity(user_id, ipod_id, ts, kind, message, detail) "
                       "SELECT id, NULL, 1, 'sync', 'Synced', ? FROM users WHERE username='jimin'",
                       ('{"status": "ok", "added_albums": 2, "albums": [{"folder": "%s", "artist": "Charli XCX", '
                        '"album": "BRAT", "year": 2025, "tracks": 2}, {"folder": "0_POP/Gone/Away (2001)", '
                        '"artist": "Gone", "album": "Away", "year": 2001, "tracks": 1}]}' % OLD,))
    state.conn.commit()
    client.post("/api/library/move", json={"src": OLD, "dst": NEW})

    a, gone = client.get("/api/activity").json()["activity"][0]["detail"]["albums"]
    assert (a["folder"], a["album"], a.get("gone")) == (NEW, "BRAT (Deluxe)", None)
    assert gone["gone"] is True
    assert client.get("/api/album", params={"folder": OLD}).json()["folder"] == NEW
    assert client.get("/art/" + OLD).status_code == 200                       # the cover, via the old link
    assert client.get(f"/media/{OLD}/{song}").content.startswith(b"fLaC")     # a queued track still plays
    assert client.get("/api/files", params={"path": OLD}).json()["path"] == NEW
    assert client.get("/api/moved", params={"path": OLD + "/" + song}).json() == {"path": f"{NEW}/{song}", "moved": True}
    assert client.get("/api/moved", params={"path": "0_POP/Nope"}).status_code == 404
    assert (root / NEW / song).is_file()
    assert client.get("/download/album", params={"folder": OLD}).status_code == 200     # an old page's buttons
    pid = client.post("/api/playlists", json={"name": "Late"}).json()["id"]
    client.post(f"/api/playlists/{pid}/tracks", json={"folder": OLD})
    assert len(client.get(f"/api/playlists/{pid}").json()["items"]) == 2


def test_renaming_an_artist_folder_takes_its_photo_along(client):
    root = lib(client)
    (root / "0_POP/Charli XCX/artist.jpg").unlink()
    (root / "0_POP/Charli XCX/Charli XCX.jpg").write_bytes((root / OLD / "cover.jpg").read_bytes())
    client.post("/api/library/move", json={"src": "0_POP/Charli XCX", "dst": "0_POP/Charli"})
    assert (root / "0_POP/Charli/Charli.jpg").is_file() and not (root / "0_POP/Charli/Charli XCX.jpg").exists()
    arts = {a["rel_dir"]: a["image"] for a in client.get("/api/folder-art").json()["artists"]}
    assert arts["0_POP/Charli"] == "0_POP/Charli/Charli.jpg"
