"""iPod linking, sync profiles, plans and the host API."""

import json
import shutil

H = {"X-Aquaria-Token": "host-secret"}
SIG = "000A27001A2B3C4D"


def seen(c, sig=SIG):
    return c.post(f"/api/host/ipods/{sig}/seen", headers=H,
                  json={"metadata": {"model": "iPod Video 5.5G", "rockbox": "4.0"}}).json()


def link(c, sig=SIG, name="Ben's iPod"):
    return c.post("/api/ipods", json={"signature": sig, "name": name}).json()


def test_host_api_needs_token(client):
    assert client.post(f"/api/host/ipods/{SIG}/seen", json={}).status_code == 401
    assert client.get(f"/api/host/ipods/{SIG}/plan", headers={"X-Aquaria-Token": "x"}).status_code == 401


def test_unknown_ipod_is_listed_then_linked(client, other):
    assert seen(client) == {"linked": False}
    un = client.get("/api/ipods").json()["unclaimed"]
    assert [u["signature"] for u in un] == [SIG] and un[0]["metadata"]["model"] == "iPod Video 5.5G"
    assert client.get(f"/api/host/ipods/{SIG}/plan", headers=H).status_code == 404

    ip = link(client)
    assert ip["sync"]["music"] == "all" and ip["layout"] == "genre"
    assert seen(client)["owner"] == "jimin"
    assert client.get("/api/ipods").json()["unclaimed"] == []
    other.post("/api/auth/register", json={"username": "roomie", "password": "correct horse"})
    assert other.post("/api/ipods", json={"signature": SIG, "name": "mine!"}).status_code == 409
    assert other.patch(f"/api/ipods/{ip['id']}", json={"name": "x"}).status_code == 404


def test_plan_all_genre_layout(client):
    seen(client); link(client)
    plan = client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json()
    src = {m["src"] for m in plan["music"]}
    assert "0_POP/Charli XCX/BRAT (2025)" in src                 # album root, not single files
    assert "0_POP/Passion Pit - Gossamer (2013)" in src          # artist-less album folder
    assert all(m["src"] == m["dst"] for m in plan["music"])
    assert plan["summary"]["tracks"] == 14
    legacy = next(p for p in plan["playlists"] if p["name"] == "Legacy")
    assert legacy["m3u"] == "#EXTM3U\n/FLAC/0_ELECTRONIC/yeule/softscars (2023)/02. sulky baby.flac\n"
    assert plan["scrobble"] == {"enabled": False, "lastfm_user": None, "session_key": None}


def test_plan_includes_albums_added_since_last_scan(client, tmp_path):
    seen(client); link(client)
    shutil.copytree(tmp_path / "lib/0_POP/Charli XCX/BRAT (2025)", tmp_path / "lib/0_WORLD/Boukan Ginen/Jou A Rive")
    shutil.rmtree(tmp_path / "lib/0_POP/Passion Pit - Gossamer (2013)")
    src = {m["src"] for m in client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json()["music"]}
    assert "0_WORLD/Boukan Ginen/Jou A Rive" in src
    assert "0_POP/Passion Pit - Gossamer (2013)" not in src


def test_plan_selected_flat_and_scrobble(client, other):
    seen(client); ip = link(client)
    other.post("/api/auth/register", json={"username": "roomie", "password": "correct horse"})
    theirs = other.post("/api/playlists", json={"name": "Folk Mix"}).json()
    other.post(f"/api/playlists/{theirs['id']}/tracks", json={"folder": "0_FOLK/Pete Seeger/We Shall Overcome (1963)"})

    r = client.patch(f"/api/ipods/{ip['id']}", json={"layout": "flat", "sync": {
        "music": "selected", "genres": ["0_ROCK"], "own_playlists": False,
        "playlists": [theirs["id"]], "scrobble": True}})
    assert r.status_code == 200 and r.json()["summary"]["albums"] == 2   # ROCK album + Folk Mix album

    from app import state
    state.conn.execute("UPDATE users SET lastfm_user='jfm', lastfm_session='sk1' WHERE username='jimin'")
    plan = client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json()
    dst = {m["dst"] for m in plan["music"]}
    assert dst == {"Radiohead/OK Computer (1997)", "Pete Seeger/We Shall Overcome (1963)"}
    assert [p["name"] for p in plan["playlists"]] == ["Liked", "Folk Mix"]    # Liked always goes (empty here)
    assert "/FLAC/Pete Seeger/We Shall Overcome (1963)/" in plan["playlists"][1]["m3u"]
    assert plan["scrobble"] == {"enabled": True, "lastfm_user": "jfm", "session_key": "sk1"}

    # their playlist going private drops it from my iPod
    other.patch(f"/api/playlists/{theirs['id']}", json={"is_public": False})
    assert [p["name"] for p in client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json()["playlists"]] == ["Liked"]


def test_pull_playlist_from_ipod_and_report(client):
    seen(client); ip = link(client)
    r = client.post(f"/api/host/ipods/{SIG}/playlists", headers=H, json={
        "name": "made on ipod", "lines": ["/FLAC/0_POP/Charli XCX/BRAT (2025)/01 - 360.flac"]})
    pl = client.get(f"/api/playlists/{r.json()['id']}").json()
    assert pl["is_public"] is False and pl["items"][0]["title"] == "360"
    assert (client.pls / "jimin" / "made on ipod.m3u").exists()
    act = client.get("/api/activity").json()["activity"][0]
    assert act["detail"] == {"playlist_id": pl["id"], "playlist": "made on ipod"}   # UI links it

    client.post(f"/api/host/ipods/{SIG}/report", headers=H,
                json={"status": "ok", "message": "Synced 14 tracks", "stats": {"tracks": 14}})
    mine = client.get("/api/ipods").json()["ipods"][0]
    assert mine["last_status"] == "ok: Synced 14 tracks"
    kinds = [a["kind"] for a in client.get("/api/activity").json()["activity"]]
    assert kinds == ["sync", "playlist", "link"]     # sighting before linking logs nothing for the owner


def test_sync_in_progress_then_result(client):
    seen(client); link(client)
    client.post(f"/api/host/ipods/{SIG}/report", headers=H, json={"status": "syncing"})
    mine = client.get("/api/ipods").json()["ipods"][0]
    assert mine["host"]["state"] == "syncing" and mine["host"]["sync_started"]
    assert mine["last_sync"] is None and mine["last_status"] is None   # not a result yet

    client.post(f"/api/host/ipods/{SIG}/report", headers=H, json={"status": "ok", "message": "Synced"})
    mine = client.get("/api/ipods").json()["ipods"][0]
    assert mine["host"]["state"] == "ok" and mine["host"]["sync_started"] is None
    assert mine["last_status"] == "ok: Synced"
    msgs = [a["message"] for a in client.get("/api/activity").json()["activity"]]
    assert msgs[0] == "Synced" and msgs[1].startswith("Sync of ") and msgs[1].endswith(" started")
    for live in ("unmounting", "safe"):                      # state only, result kept
        client.post(f"/api/host/ipods/{SIG}/report", headers=H, json={"status": live})
        mine = client.get("/api/ipods").json()["ipods"][0]
        assert mine["host"]["state"] == live and mine["last_status"] == "ok: Synced"
    assert len(client.get("/api/activity").json()["activity"]) == len(msgs)
    assert client.post(f"/api/host/ipods/{SIG}/report", headers=H,
                       json={"status": "bogus"}).status_code == 422


def test_rockbox_m3u8_paths_imported(client):
    seen(client); link(client)
    r = client.post(f"/api/host/ipods/{SIG}/playlists", headers=H, json={
        "name": "SUM", "lines": ["/<HDD0>/FLAC/0_POP/Charli XCX/BRAT (2025)/01 - 360.flac"]})
    pl = client.get(f"/api/playlists/{r.json()['id']}").json()
    assert [i["title"] for i in pl["items"]] == ["360"]


def test_unlink(client):
    seen(client); ip = link(client)
    client.delete(f"/api/ipods/{ip['id']}")
    assert client.get("/api/ipods").json()["ipods"] == []
    assert [u["signature"] for u in client.get("/api/ipods").json()["unclaimed"]] == [SIG]


def test_same_ipod_under_another_serial_is_not_a_new_device(client):
    rockbox, apple = "300000000000A2700149D8299", "000A2700149D8299"   # one iPod, two firmwares
    meta = lambda serial, fs="5906-AD78": {"metadata": {"usb_serial": serial, "fs_uuid": fs}}
    client.post(f"/api/host/ipods/{rockbox}/seen", headers=H, json=meta(rockbox))
    link(client, rockbox, "JiminPod")

    r = client.post(f"/api/host/ipods/{apple}/seen", headers=H, json=meta(apple)).json()
    assert r == {"linked": True, "name": "JiminPod", "owner": "jimin", "dry_run": False}
    assert client.get(f"/api/host/ipods/{apple}/plan", headers=H).status_code == 200
    mine = client.get("/api/ipods").json()
    assert mine["unclaimed"] == [] and [i["name"] for i in mine["ipods"]] == ["JiminPod"]
    assert client.post("/api/ipods", json={"signature": apple, "name": "dupe"}).status_code == 409

    client.post(f"/api/host/ipods/{apple}/report", headers=H, json={"status": "syncing"})
    assert client.get("/api/ipods").json()["ipods"][0]["host"]["state"] == "syncing"

    # A different iPod (other disk, unrelated serial) is still new.
    client.post("/api/host/ipods/000A2700FFFF0000/seen", headers=H, json=meta("000A2700FFFF0000", "1234-ABCD"))
    assert [u["signature"] for u in client.get("/api/ipods").json()["unclaimed"]] == ["000A2700FFFF0000"]


def test_playlist_cover_shows_in_app_and_travels_to_the_ipod(client, other):
    import io
    from PIL import Image
    png = io.BytesIO(); Image.new("RGB", (1600, 1200), "teal").save(png, "PNG")
    seen(client); link(client)
    pid = client.post("/api/playlists", json={"name": "Night Drive", "is_public": False}).json()["id"]

    assert client.post(f"/api/playlists/{pid}/cover", files={"file": ("x.txt", b"nope")}).status_code == 400
    pl = client.post(f"/api/playlists/{pid}/cover", files={"file": ("c.png", png.getvalue())}).json()
    assert pl["cover"]
    jpg = client.get(f"/playlist-cover/{pid}")
    assert jpg.headers["content-type"] == "image/jpeg"
    img = Image.open(io.BytesIO(jpg.content))
    assert img.format == "JPEG" and max(img.size) <= 1000 and not img.info.get("progressive")
    assert other.get(f"/playlist-cover/{pid}").status_code == 404         # private playlist
    assert other.post(f"/api/playlists/{pid}/cover", files={"file": ("c.png", png.getvalue())}).status_code == 401

    entry = next(p for p in client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json()["playlists"]
                 if p["id"] == pid)
    assert entry["cover"] is True
    assert client.get(f"/api/host/ipods/{SIG}/playlists/{pid}/cover", headers=H).content == jpg.content

    assert client.delete(f"/api/playlists/{pid}/cover").json()["cover"] is None
    assert client.get(f"/playlist-cover/{pid}").status_code == 404
    assert client.get(f"/api/host/ipods/{SIG}/playlists/{pid}/cover", headers=H).status_code == 404


def test_ipod_gets_small_baseline_artwork(client, tmp_path):
    import io
    from PIL import Image
    seen(client); link(client)
    album = tmp_path / "lib/0_POP/Charli XCX/BRAT (2025)"
    Image.new("RGB", (2800, 2800), "lime").save(album / "cover.jpg", "JPEG", progressive=True)
    Image.new("RGB", (6000, 4000), "red").save(album / "back.png")

    url = f"/api/host/ipods/{SIG}/art/0_POP/Charli XCX/BRAT (2025)/"
    for name, size in (("cover.jpg", (320, 320)), ("back.png", (320, 213))):
        r = client.get(url + name, headers=H)
        img = Image.open(io.BytesIO(r.content))
        assert r.headers["content-type"] == "image/jpeg" and img.format == "JPEG"
        assert img.size == size and not img.info.get("progressive")
    assert client.get(url + "../../../../data/aquaria.db", headers=H).status_code == 404
    assert client.get(f"/api/host/ipods/{SIG}/art/" + "0_POP/Charli XCX/BRAT (2025)/01 - 360.flac",
                      headers=H).status_code == 404
    assert client.get(f"/api/host/ipods/NOPE/art/0_POP/Charli XCX/BRAT (2025)/cover.jpg",
                      headers=H).status_code == 404
    assert len(list((tmp_path / "data/ipod-art").glob("*.jpg"))) == 2


def test_rockbox_playback_log_is_scrobbled_to_the_owner(client, monkeypatch):
    from app import accounts
    seen(client); ip = link(client)
    sent = []
    monkeypatch.setattr(accounts, "lastfm_post", lambda m, p, sk: sent.append((m, p, sk)) or
                        {"scrobbles": {"@attr": {"accepted": sum(k.startswith("artist[") for k in p)}}})
    rel = client.get("/api/search?q=sulky").json()["tracks"][0]["rel_path"]   # yeule, sulky baby
    when = 1_763_000_000                     # Rockbox clock: Chicago local time, stored as if UTC
    lines = ["# comment",
             f"{when}:200000:201000:/<HDD0>/FLAC/{rel}",         # heard in full
             f"{when + 300}:20000:201000:/FLAC/{rel}",           # skipped after 20 s
             f"{when + 600}:250000:600000:/FLAC/{rel}",          # 4+ min of a long track
             f"{when + 900}:20000:25000:/FLAC/{rel}",            # under 30 s long
             f"{when + 999}:200000:201000:/FLAC/0_X/Nobody/Nothing/01 x.flac",
             "garbage"]
    body = {"lines": lines, "tz": "America/Chicago"}

    first = client.post(f"/api/host/ipods/{SIG}/plays", headers=H, json=body).json()
    assert first["off"] and first["recorded"] == 2          # no Last.fm yet: still recorded
    monkeypatch.setattr(accounts, "lastfm_get_session", lambda token: ("blgondzur", "sk-1"))
    client.get("/lastfm/callback?token=t", follow_redirects=False)
    r = client.post(f"/api/host/ipods/{SIG}/plays", headers=H, json=body).json()
    assert r == {"scrobbled": 2, "sent": 2, "skipped": 2, "unknown": 1, "recorded": 0, "clock_skew": 0, "history_skew": 0}
    (method, p, sk), = sent
    assert (method, sk, p["artist[0]"], p["track[0]"]) == ("track.scrobble", "sk-1", "yeule", "sulky baby")
    assert p["timestamp[0]"] == when + 6 * 3600                 # CST is UTC-6 in November
    act = client.get("/api/activity").json()["activity"][0]["message"]
    assert act == "Scrobbled 2 plays from Ben's iPod to last.fm/user/blgondzur"

    client.patch(f"/api/ipods/{ip['id']}", json={"sync": {"scrobble": False}})
    assert client.post(f"/api/host/ipods/{SIG}/plays", headers=H, json=body).json()["off"]


def test_live_flag_and_sync_now_request(client, tmp_path):
    seen(client); ip = link(client)
    mine = lambda: client.get("/api/ipods").json()["ipods"][0]
    report = lambda st: client.post(f"/api/host/ipods/{SIG}/report", headers=H, json={"status": st})
    req = tmp_path / "data/sync-requests" / SIG

    assert mine()["live"] is True                                   # just seen = plugged in
    report("syncing")
    assert client.post(f"/api/ipods/{ip['id']}/sync").status_code == 409    # already syncing
    report("safe")
    assert mine()["live"] is True                                   # unmounted, still attached
    assert client.post(f"/api/ipods/{ip['id']}/sync").json() == {"ok": True}
    assert req.is_file() and mine()["host"]["state"] == "requested"
    req.unlink()

    report("removed")
    assert mine()["live"] is False
    r = client.post(f"/api/ipods/{ip['id']}/sync")
    assert r.status_code == 409 and "isn't plugged" in r.json()["detail"] and not req.exists()
    assert mine()["last_sync"] is None                              # state-only, not a result


def test_sync_lists_the_albums_it_added(client):
    from pathlib import Path
    seen(client); link(client)
    lib = Path(client.get("/healthz").json()["music_root"])
    sync = lambda: (client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json(),
                    client.post(f"/api/host/ipods/{SIG}/report", headers=H, json={"status": "ok", "message": "Synced"}))
    last = lambda: client.get("/api/activity").json()["activity"][0]["detail"]

    plan, _ = sync()                          # first sync: what's there now counts as already on it
    assert "_included" not in plan and last()["added_albums"] == 0

    new = lib / "0_JAZZ" / "Kamasi Washington" / "The Epic (2015)"
    new.mkdir(parents=True)
    for n in ("01 - Change of the Guard.flac", "02 - Askim.flac"):
        (new / n).write_bytes(b"fLaC" + n.encode())
    sync()
    d = last()
    assert (d["added_albums"], d["added_tracks"], d["status"]) == (1, 2, "ok")
    assert d["albums"] == [{"folder": "0_JAZZ/Kamasi Washington/The Epic (2015)", "artist": "Kamasi Washington",
                            "album": "The Epic", "year": 2015, "tracks": 2}]

    # Renamed in Aquaria: same tracks, so nothing counts as added; nor does a sync that fails.
    client.post("/api/library/move", json={"src": "0_JAZZ/Kamasi Washington/The Epic (2015)",
                                           "dst": "0_JAZZ/Kamasi Washington/The Epic (Deluxe) (2015)"})
    sync()
    assert last()["added_albums"] == 0
    (new.parent / "The Epic (Deluxe) (2015)" / "03 - Leroy.flac").write_bytes(b"fLaC 3")
    client.get(f"/api/host/ipods/{SIG}/plan", headers=H)
    client.post(f"/api/host/ipods/{SIG}/report", headers=H, json={"status": "error", "message": "rsync failed",
                                                                  "stats": {"albums": 7, "tracks": 70}})
    assert last()["albums"] == 7                # the plan's count, not a list — and the feed still loads
    sync()                                    # …so the next good sync still lists it
    assert [(a["album"], a["tracks"]) for a in last()["albums"]] == [("The Epic (Deluxe)", 1)]


def test_dry_run_flag_reaches_the_host_and_its_report_changes_nothing(client):
    from app import state
    seen(client); ip = link(client)
    state.conn.execute("UPDATE ipods SET dry_run=1 WHERE id=?", (ip["id"],)); state.conn.commit()
    assert seen(client)["dry_run"] is True
    r = client.post(f"/api/host/ipods/{SIG}/report", headers=H,
                    json={"status": "dryrun", "message": "Dry run: renamed=129 copied=180 — nothing changed"})
    assert r.status_code == 200
    a = client.get("/api/activity").json()["activity"][0]
    assert a["message"].startswith("Dry run:") and a["detail"] == {"status": "dryrun"}
    assert client.get("/api/ipods").json()["ipods"][0]["last_sync"] is None          # not a sync


def test_liked_goes_to_the_ipod_and_hearts_come_back(client, tmp_path, monkeypatch):
    """Liked always rides along (even empty, so there's something to add to on the iPod); songs
    added to it — or taken out — on the iPod come back as ♥ at the next sync, then both sides match."""
    import shutil
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server" / "scripts"))
    import aquaria_sync as host
    seen(client); link(client)
    client.patch(f"/api/ipods/{SIG}", json={"own_playlists": False})       # Liked goes regardless

    def api(method, path, body=None, ok404=False):
        r = client.request(method, path, json=body, headers=H)
        assert r.status_code < 300, r.text
        return r.json()
    monkeypatch.setattr(host, "api", api)
    monkeypatch.setattr(host, "fetch", lambda path: None)
    ns = lambda **k: type("A", (), k)()
    ipod = tmp_path / "ipod"; (ipod / "Playlists").mkdir(parents=True); (ipod / ".aquaria").mkdir()
    a, b = "0_POP/Charli XCX/BRAT (2025)/01 - 360.flac", "0_POP/Charli XCX/BRAT (2025)/02 - Club classics.flac"

    def sync():
        host.cmd_pull(ns(mount=str(ipod), sig=SIG))
        stage = tmp_path / f"stage{len(list(tmp_path.glob('stage*')))}"
        host.cmd_stage(ns(mount=str(ipod), sig=SIG, music_root=str(tmp_path / "lib"), out=str(stage)))
        for f in (stage / "playlists").glob("*.m3u"):                       # the playlists push
            shutil.copyfile(f, ipod / "Playlists" / f.name)
        host.cmd_prune(ns(mount=str(ipod), pushed=str(stage / "pushed.json")))
        shutil.copyfile(stage / "pushed.json", ipod / ".aquaria" / "pushed.json")
        return (ipod / "Playlists" / "Liked.m3u").read_text().splitlines()[1:]

    assert sync() == []                                                     # there, empty, before any ♥
    client.put("/api/liked", json={"rel_path": a, "liked": True})           # ♥ on the web
    assert sync() == [f"/FLAC/{a}"]

    # On the iPod: Rockbox's "Add to playlist" appends with its volume prefix; one song taken out.
    (ipod / "Playlists" / "Liked.m3u").write_text(f"#EXTM3U\n/<HDD0>/FLAC/{b}\n")
    assert sync() == [f"/FLAC/{b}"]
    assert client.get("/api/liked").json()["rel_paths"] == [b]              # the web player's ♥
    assert any(x["message"].startswith("Liked on ") for x in client.get("/api/activity").json()["activity"])
    assert sync() == [f"/FLAC/{b}"]                                         # settled: nothing more changes
