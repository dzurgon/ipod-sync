"""Audiobooks from BookLog: in the plan (FLAC/0_AUDIOBOOKS), their plays back to BookLog (never Last.fm),
and the host staging them and reading Rockbox's bookmarks."""

import sys
from pathlib import Path

from app import booklog

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server" / "scripts"))
import aquaria_sync as host  # noqa: E402

H = {"X-Aquaria-Token": "host-secret"}
SIG = "000A27001A2B3C4D"
BOOK = {"dir": "Kurt Vonnegut/Slaughterhouse Five", "title": "Slaughterhouse Five", "author": "Kurt Vonnegut",
        "tags": {"artist": "Kurt Vonnegut", "album": "Slaughterhouse-Five"}}
ITEMS = [{"src": f"Authors/Vonnegut Kurt/Slaughterhouse Five/{i} of 2.mp3",
          "dst": f"0_AUDIOBOOKS/Kurt Vonnegut/Slaughterhouse Five/{i} of 2.mp3", "size": 100} for i in (1, 2)]


def setup(client, monkeypatch, answer=None):
    asked = []

    def fake(mode, fresh=False):
        asked.append(mode)
        if mode == "off":
            return {"ok": True, "mode": mode, "items": [], "books": [], "bytes": 0}
        return answer or {"ok": True, "mode": mode, "items": ITEMS, "books": [BOOK], "bytes": 200}
    monkeypatch.setattr(booklog, "audiobooks", fake)
    monkeypatch.setenv("BOOKLOG_URL", "http://booklog:8338")
    client.post(f"/api/host/ipods/{SIG}/seen", headers=H, json={"metadata": {}})
    ip = client.post("/api/ipods", json={"signature": SIG, "name": "Ben's iPod"}).json()
    return ip, asked


def test_audiobooks_are_off_until_chosen_then_planned(client, monkeypatch):
    ip, asked = setup(client, monkeypatch)
    plan = client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json()
    assert plan["audiobooks"]["ok"] and plan["audiobooks"]["items"] == []           # off: the folder empties
    r = client.patch(f"/api/ipods/{ip['id']}", json={"sync": {"audiobooks": "reading"}})
    assert r.status_code == 200 and r.json()["summary"]["audiobooks"] == 1
    plan = client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json()
    assert plan["audiobooks"]["mode"] == "reading" and [i["dst"] for i in plan["audiobooks"]["items"]] == \
        [i["dst"] for i in ITEMS]
    assert client.patch(f"/api/ipods/{ip['id']}", json={"sync": {"audiobooks": "some"}}).status_code == 400
    assert client.get("/api/ipods").json()["booklog"] is True


def test_booklog_down_keeps_what_the_ipod_has(client, monkeypatch):
    ip, _ = setup(client, monkeypatch, {"ok": False, "mode": "all", "items": [], "books": [], "bytes": 0,
                                        "error": "can't reach BookLog (URLError)"})
    client.patch(f"/api/ipods/{ip['id']}", json={"sync": {"audiobooks": "all"}})
    plan = client.get(f"/api/host/ipods/{SIG}/plan", headers=H).json()
    assert plan["audiobooks"]["ok"] is False and "reach BookLog" in plan["summary"]["audiobooks_error"]


def test_audiobook_plays_go_to_booklog_not_lastfm(client, monkeypatch):
    ip, _ = setup(client, monkeypatch)
    client.patch(f"/api/ipods/{ip['id']}", json={"sync": {"audiobooks": "reading"}})
    client.get(f"/api/host/ipods/{SIG}/plan", headers=H)                    # remembers the books' tags
    sent = []
    monkeypatch.setattr(booklog, "send_listening", lambda plays, marks: sent.append((plays, marks)) or
                        {"new": len(plays), "sittings": 1, "positions": 1})
    when = 1_763_000_000                     # Rockbox clock: Chicago wall time as if UTC
    body = {"tz": "America/Chicago",
            "lines": [f"{when}:600000:612000:/<HDD0>/FLAC/0_AUDIOBOOKS/Kurt Vonnegut/Slaughterhouse Five/1 of 2.mp3"],
            "scrobbler": [f"Kurt Vonnegut\tSlaughterhouse-Five\tPart 1\t1\t612\tL\t{when}\t"],
            "bookmarks": [{"path": "/<HDD0>/FLAC/0_AUDIOBOOKS/Kurt Vonnegut/Slaughterhouse Five/2 of 2.mp3",
                           "elapsed_ms": 90000, "clock": when + 3600}]}
    r = client.post(f"/api/host/ipods/{SIG}/plays", headers=H, json=body).json()
    assert r["audiobooks"] == {"new": 1, "sittings": 1, "positions": 1}
    assert r["recorded"] == 0 and r["sent"] == 0 and r["unknown"] == 0      # not music, not scrobbled
    (plays, marks), = sent
    import datetime as dt
    local = dt.datetime.fromtimestamp(when, dt.timezone.utc).replace(tzinfo=None).isoformat()
    assert plays == [{"end": local, "elapsed": 600.0,
                      "path": "/<HDD0>/FLAC/0_AUDIOBOOKS/Kurt Vonnegut/Slaughterhouse Five/1 of 2.mp3"}]
    assert marks[0]["elapsed"] == 90.0 and marks[0]["at"].endswith("T" + local[11:13].replace(local[11:13], f"{(int(local[11:13]) + 1) % 24:02d}") + local[13:])


def test_booklog_unreachable_is_reported_and_plays_kept(client, monkeypatch):
    setup(client, monkeypatch)

    def down(plays, marks):
        raise booklog.BookLogError("can't reach BookLog (URLError)")
    monkeypatch.setattr(booklog, "send_listening", down)
    body = {"tz": "America/Chicago", "lines": ["1763000000:600000:612000:/FLAC/0_AUDIOBOOKS/A B/C/1.mp3"]}
    r = client.post(f"/api/host/ipods/{SIG}/plays", headers=H, json=body).json()
    assert "sent again next sync" in r["audiobooks_error"]


def test_host_stages_audiobooks_from_the_books_folder(tmp_path, monkeypatch, capsys):
    books, music, out = tmp_path / "books", tmp_path / "stage/music", tmp_path / "stage"
    music.mkdir(parents=True)
    for i in (1, 2):
        p = books / f"Authors/Vonnegut Kurt/Slaughterhouse Five/{i} of 2.mp3"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 10)
    (tmp_path / "secret.txt").write_text("no")
    monkeypatch.setattr(host, "BOOKS_DIR", books)
    bad = [{"src": "../secret.txt", "dst": "0_AUDIOBOOKS/x/y/secret.txt"},
           {"src": ITEMS[0]["src"], "dst": "0_POP/sneaky.mp3"}]
    host._stage_audiobooks({"ok": True, "mode": "reading", "items": ITEMS + bad}, music, out)
    staged = sorted(p.relative_to(music).as_posix() for p in music.rglob("*.mp3"))
    assert staged == [i["dst"] for i in ITEMS]
    assert (music / ITEMS[0]["dst"]).resolve() == (books / ITEMS[0]["src"]).resolve()
    assert not (out / "keep-audiobooks").exists()
    host._stage_audiobooks({"ok": False, "error": "BookLog down"}, music, out)
    assert (out / "keep-audiobooks").exists()


def test_rockbox_bookmarks_are_read(tmp_path):
    d = tmp_path / "FLAC/0_AUDIOBOOKS/Kurt Vonnegut"
    d.mkdir(parents=True)
    (d / "Slaughterhouse Five.bmark").write_text(
        ">3;1;4567890;0;1234567;0;0;100;100;/<HDD0>/FLAC/0_AUDIOBOOKS/Kurt Vonnegut/Slaughterhouse Five/;2 of 9.mp3\n"
        ">3;0;100;0;5000;0;0;100;100;/<HDD0>/FLAC/0_AUDIOBOOKS/Kurt Vonnegut/Slaughterhouse Five/;1 of 9.mp3\n")
    (tmp_path / ".rockbox").mkdir()
    (tmp_path / ".rockbox/most-recent.bmark").write_text(
        "1;200;0;0;42000;0;0;/FLAC/0_POP/A/B/;01.flac\n")             # old format, music: ignored
    got = host.audiobook_bookmarks(tmp_path)
    assert got == [{"path": "/<HDD0>/FLAC/0_AUDIOBOOKS/Kurt Vonnegut/Slaughterhouse Five/2 of 9.mp3",
                    "elapsed_ms": 1234567, "clock": got[0]["clock"]}]
    assert host._bookmark("1;200;0;0;42000;0;0;/FLAC/x/;01.flac") == (42000, "/FLAC/x/01.flac")
