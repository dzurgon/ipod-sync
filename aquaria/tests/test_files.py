"""Files view: browse, rename/move files and folders, new folder, upload, trash + restore."""

from pathlib import Path

ALBUM = "0_POP/Charli XCX/BRAT (2025)"
SONG = f"{ALBUM}/01 - 360.flac"


def lib(client):
    return Path(client.get("/healthz").json()["music_root"])


def test_browse(client):
    root = client.get("/api/files").json()
    assert root["path"] == "" and "0_POP" in [d["name"] for d in root["dirs"]]
    assert root["disk"]["total"] > 0
    (lib(client) / ALBUM / ".DS_Store").write_text("x")
    a = client.get("/api/files", params={"path": ALBUM}).json()
    assert a["album"] == ALBUM and a["dirs"] == []
    assert [(f["name"], f["kind"]) for f in a["files"]] == [("01 - 360.flac", "audio"), ("02 - Club classics.flac", "audio"),
                                                          ("cover.jpg", "image")]
    artist = client.get("/api/files", params={"path": "0_POP/Charli XCX"}).json()
    assert artist["album"] is None and {"name": "artist.jpg"} .items() <= next(
        f for f in artist["files"] if f["name"] == "artist.jpg").items()
    assert client.get("/api/files", params={"path": "../.."}).status_code == 400
    assert client.get("/api/files", params={"path": "0_POP/nope"}).status_code == 404
    assert client.get("/api/files/raw", params={"path": SONG}).content.startswith(b"fLaC")


def test_only_the_owner(client, other):
    other.post("/api/auth/register", json={"username": "guest", "password": "hunter2hunter2"})
    assert other.get("/api/files").status_code == 403
    assert other.post("/api/files/trash", json={"paths": [ALBUM]}).status_code == 403
    assert other.post("/api/library/move", json={"src": ALBUM, "dst": ALBUM + " x"}).status_code == 403


def test_rename_a_track_file_keeps_it_in_playlists(client):
    pid = client.post("/api/playlists", json={"name": "Party"}).json()["id"]
    client.post(f"/api/playlists/{pid}/tracks", json={"rel_paths": [SONG]})
    new = f"{ALBUM}/01 - 360 (Remix).flac"
    r = client.post("/api/files/move", json={"moves": [{"src": SONG, "dst": new}]}).json()
    assert r["message"] == "Moved to “01 - 360 (Remix).flac” (1 track) — updated 1 playlist reference in 1 playlist (1 file)"
    item, = client.get(f"/api/playlists/{pid}").json()["items"]
    assert item["raw_line"] == new and item["rel_path"] == new and item["title"] == "360 (Remix)"
    assert (lib(client) / new).is_file() and not (lib(client) / SONG).exists()


def test_move_several_into_a_new_folder(client):
    r = client.post("/api/files/mkdir", json={"path": "0_POP/Singles"}).json()
    assert r["message"] == "Made folder “Singles”"
    assert client.post("/api/files/mkdir", json={"path": "0_POP/Singles"}).status_code == 400
    assert client.post("/api/files/mkdir", json={"path": "0_POP/Bad: name"}).status_code == 400
    r = client.post("/api/files/move", json={"moves": [
        {"src": SONG, "dst": "0_POP/Singles/01 - 360.flac"},
        {"src": f"{ALBUM}/02 - Club classics.flac", "dst": "0_POP/Singles/02 - Club classics.flac"},
        {"src": "0_POP/nope.flac", "dst": "0_POP/Singles/nope.flac"}]}).json()
    assert r["count"] == 2 and r["tracks"] == 2 and len(r["failed"]) == 1
    assert r["message"].startswith("Moved 2 items (2 tracks) — no playlists referenced it · couldn't move “nope.flac”")
    assert (lib(client) / ALBUM).is_dir()                       # emptied folder stays, as in Finder
    assert client.get("/api/files", params={"path": "0_POP/Singles"}).json()["album"] == "0_POP/Singles"


def test_upload(client):
    target = f"{ALBUM}/03 - Bonus.flac"
    r = client.put("/api/files/upload", params={"path": target}, content=b"fLaC bonus")
    assert r.json() == {"path": target, "size": 10}
    assert client.put("/api/files/upload", params={"path": target}, content=b"x").status_code == 409
    assert client.put("/api/files/upload", params={"path": target, "replace": True}, content=b"fLaC 2").status_code == 200
    assert client.put("/api/files/upload", params={"path": "0_POP/nowhere/x.flac"}, content=b"x").status_code == 400
    assert not [p for p in (lib(client) / ALBUM).iterdir() if p.name.endswith(".part")]
    assert client.post("/api/files/refresh").json()["added"] == 1
    titles = [t["title"] for t in client.get("/api/album", params={"folder": ALBUM}).json()["tracks"]]
    assert "Bonus" in titles


def test_trash_and_restore_brings_playlists_back(client):
    pid = client.post("/api/playlists", json={"name": "Party"}).json()["id"]
    client.post(f"/api/playlists/{pid}/tracks", json={"folder": ALBUM})
    r = client.post("/api/files/trash", json={"paths": [ALBUM]}).json()
    assert r["message"] == ("Moved “BRAT (2025)” to the trash (2 tracks) — 2 playlist references in 1 playlist "
                            "now show as missing; restore to bring them back")
    assert not (lib(client) / ALBUM).exists()
    assert all(i["rel_path"] is None for i in client.get(f"/api/playlists/{pid}").json()["items"])
    t = client.get("/api/files/trash").json()
    item, = t["items"]
    assert item["path"] == ALBUM and item["tracks"] == 2 and t["size"] > 0

    r = client.post(f"/api/files/trash/{item['id']}/restore").json()
    assert r["message"] == "Restored “BRAT (2025)” to 0_POP/Charli XCX — 2 playlist references found their tracks again"
    assert [i["rel_path"] for i in client.get(f"/api/playlists/{pid}").json()["items"]] == [
        SONG, f"{ALBUM}/02 - Club classics.flac"]
    assert client.get("/api/files/trash").json()["items"] == []


def test_restore_refuses_to_overwrite_and_trash_empties(client):
    client.post("/api/files/trash", json={"paths": [SONG]})
    client.put("/api/files/upload", params={"path": SONG}, content=b"fLaC new")
    item, = client.get("/api/files/trash").json()["items"]
    assert client.post(f"/api/files/trash/{item['id']}/restore").status_code == 409
    assert client.delete("/api/files/trash").json()["message"] == "Emptied the trash (1 item)"
    assert client.post("/api/files/trash", json={"paths": [""]}).status_code == 400


def test_download_folder_zip(client):
    import io, zipfile
    r = client.get("/download/folder", params={"path": "0_POP/Charli XCX"})
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert f"Charli XCX/BRAT (2025)/01 - 360.flac" in names and "Charli XCX/artist.jpg" in names
