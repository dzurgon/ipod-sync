"""Host-side sync staging: little-endian AIFF is converted for Rockbox, case-only renames are
renamed (not recopied), and the dry run reports renames / copies / incomplete files."""

import os
import struct
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server" / "scripts"))
import aquaria_sync as host  # noqa: E402


def sowt_aiff(path: Path, samples=(1, -2, 300, -400), tail=b"ID3 \x00\x00\x00\x04abcd"):
    """A tiny AIFF-C, compression 'sowt' (little-endian 16-bit), mono, then an ID3 chunk."""
    data = b"".join(struct.pack("<h", x) for x in samples)
    comm = struct.pack(">hIh", 1, len(samples), 16) + b"\x40\x0e\xac\x44" + b"\0" * 6 + b"sowt" + b"\x00\x00"
    ssnd = struct.pack(">II", 0, 0) + data
    body = b"AIFC" + b"FVER" + struct.pack(">I", 4) + b"\xa2\x80\x51\x40" \
        + b"COMM" + struct.pack(">I", len(comm)) + comm + b"SSND" + struct.pack(">I", len(ssnd)) + ssnd + tail
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"FORM" + struct.pack(">I", len(body)) + body)
    os.utime(path, (1_700_000_000, 1_700_000_000))
    return path


def test_little_endian_aiff_is_converted_for_rockbox(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "AIFF_CACHE", tmp_path / "cache")
    src = sowt_aiff(tmp_path / "lib" / "01 - Song.aiff")
    assert host._sowt(src)
    out = host.big_endian_aiff(src)
    raw = out.read_bytes()
    assert len(raw) == src.stat().st_size and b"NONE" in raw and b"sowt" not in raw
    i = raw.index(b"SSND") + 16
    assert [struct.unpack(">h", raw[i + 2 * k:i + 2 * k + 2])[0] for k in range(4)] == [1, -2, 300, -400]
    assert raw.endswith(b"ID3 \x00\x00\x00\x04abcd")                          # tags kept
    assert out.stat().st_mtime == src.stat().st_mtime + host.AIFF_MTIME_SHIFT  # ≠ the old copy → replaced
    assert host.big_endian_aiff(out) is None and host.big_endian_aiff(src) == out   # cached


def test_case_only_rename_is_renamed_not_recopied(tmp_path):
    stage, ipod = tmp_path / "stage", tmp_path / "ipod"
    (stage / "0_KWUR/Cat Power/Jukebox").mkdir(parents=True)
    (stage / "0_KWUR/Cat Power/Jukebox/01 - New York.flac").write_bytes(b"x" * 10)
    (ipod / "0_KWUR/cat power/jukebox").mkdir(parents=True)
    f = ipod / "0_KWUR/cat power/jukebox/01 - New York.flac"
    f.write_bytes(b"x" * 10)
    ino = f.stat().st_ino
    host.cmd_relocate(NS(stage=str(stage), dest=str(ipod)))
    names = sorted(p.relative_to(ipod).as_posix() for p in ipod.rglob("*"))
    assert names == ["0_KWUR", "0_KWUR/Cat Power", "0_KWUR/Cat Power/Jukebox", "0_KWUR/Cat Power/Jukebox/01 - New York.flac"]
    assert (ipod / "0_KWUR/Cat Power/Jukebox/01 - New York.flac").stat().st_ino == ino     # same file


def test_dry_run_reports_and_changes_nothing(tmp_path, capsys):
    stage, ipod = tmp_path / "stage", tmp_path / "ipod"
    def put(root, rel, size, mtime=1_700_000_000):
        p = root / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"a" * size); os.utime(p, (mtime, mtime))
    # The server's new layout…
    put(stage, "0_KWUR/DJ Rashad/Double Cup/01 - Feelin.mp3", 1000)
    put(stage, "0_KWUR/DJ Rashad/Double Cup/02 - Show U.mp3", 2000)
    put(stage, "0_KWUR/Coldcut/Let Us Play/01 - Return.mp3", 3000)
    # …and the iPod in the old flat one, with one file cut short by an interrupted sync.
    put(ipod, "0_KWUR/Double Cup_DJ Rashad/01 - Feelin.mp3", 1000)
    put(ipod, "0_KWUR/Double Cup_DJ Rashad/02 - Show U.mp3", 1200)
    before = sorted(p.relative_to(ipod).as_posix() for p in ipod.rglob("*"))
    host.cmd_preview(NS(stage=str(stage), dest=str(ipod)))
    out = capsys.readouterr().out
    assert "0_KWUR/Double Cup_DJ Rashad  ->  0_KWUR/DJ Rashad/Double Cup" in out
    assert "SUMMARY renamed=1 copied=2 replaced=0 deleted=1 incomplete=1" in out
    assert "1200" not in out or "Incomplete on the iPod" in out
    assert sorted(p.relative_to(ipod).as_posix() for p in ipod.rglob("*")) == before     # untouched


def test_a_manifest_stands_in_for_the_stage_tree(tmp_path, capsys):
    """Syncing from another computer (mac/ipod-helper): the stage tree stays on the server, and
    relocate / preview work from its manifest just as from the tree itself."""
    import json
    def put(root, rel, size, mtime=1_700_000_000):
        p = root / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"a" * size); os.utime(p, (mtime, mtime))
    stage = tmp_path / "stage"
    put(stage, "0_KWUR/Cat Power/Jukebox/01 - New York.flac", 10)
    put(stage, "0_KWUR/DJ Rashad/Double Cup/01 - Feelin.mp3", 1000)
    put(stage, "0_KWUR/Coldcut/Let Us Play/01 - Return.mp3", 3000)

    def ipod(name):
        root = tmp_path / name
        put(root, "0_KWUR/cat power/jukebox/01 - New York.flac", 10)
        put(root, "0_KWUR/Double Cup_DJ Rashad/01 - Feelin.mp3", 1000)
        return root
    assert host.cmd_manifest(NS(stage=str(stage))) == 0
    manifest = tmp_path / "manifest.json"
    manifest.write_text(capsys.readouterr().out)
    assert json.loads(manifest.read_text())["0_KWUR/Coldcut/Let Us Play/01 - Return.mp3"][0] == 3000

    host.cmd_preview(NS(stage=str(stage), dest=str(ipod("a"))))
    from_tree = capsys.readouterr().out
    host.cmd_preview(NS(manifest=str(manifest), dest=str(ipod("b"))))
    assert capsys.readouterr().out == from_tree and "SUMMARY renamed=3 copied=1 replaced=0 deleted=0" in from_tree

    host.cmd_relocate(NS(manifest=str(manifest), dest=str(tmp_path / "b")))
    names = sorted(p.relative_to(tmp_path / "b").as_posix() for p in (tmp_path / "b").rglob("*") if p.is_file())
    assert names == ["0_KWUR/Cat Power/Jukebox/01 - New York.flac", "0_KWUR/DJ Rashad/Double Cup/01 - Feelin.mp3"]


def test_mirror_from_a_mac_copies_only_what_changed(tmp_path, capsys):
    """On a Mac the iPod's names read decomposed and its times 6 h off (FAT has no time zone:
    the server reads UTC, macOS local time). Nothing the server already copied is copied again,
    renamed albums are moved, and copies get times the server will read as its own."""
    import json
    import time
    import unicodedata
    T = 1_769_487_886                                       # a January (standard time) mtime
    off = -time.localtime(T).tm_gmtoff or 21600             # how this machine reads the server's times
    def put(root, rel, size, mtime):
        p = root / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"a" * size); os.utime(p, (mtime, mtime))
    nfd = lambda s: unicodedata.normalize("NFD", s)
    want = {"0_ROCK/Blue Öyster Cult/Agents of Fortune/01 - Reaper.mp3": [100, T],
            "0_ROCK/Cat Power/Jukebox/01 - New York.flac": [200, T],
            "0_ROCK/Cat Power/Jukebox/02 - Ramblin.flac": [300, T],
            "0_JAZZ/Dave Brubeck/Time Out/01 - Blue Rondo.flac": [400, T],     # new
            "0_POP/yeule/Glitch/01 - Bites.flac": [500, T + 10]}              # changed on the server
    manifest = tmp_path / "manifest.json"; manifest.write_text(json.dumps(want))
    ipod = tmp_path / "ipod"
    put(ipod, nfd("0_ROCK/Blue Öyster Cult/Agents of Fortune/01 - Reaper.mp3"), 100, T + off)  # synced by the server
    put(ipod, "0_ROCK/Jukebox_Cat Power/01 - New York.flac", 200, T + off)    # the old layout: renamed since
    put(ipod, "0_ROCK/Jukebox_Cat Power/02 - Ramblin.flac", 300, T)           # synced from this Mac before
    put(ipod, "0_POP/yeule/Glitch/01 - Bites.flac", 500, T + off)
    put(ipod, "0_POP/yeule/Glitch/._01 - Bites.flac", 4, T)                   # macOS's sidecar
    put(ipod, "0_POP/yeule/Glitch.bmark", 9, T)                               # a Rockbox bookmark
    put(ipod, "0_OLD/Gone/01 - Gone.flac", 600, T + off)                      # left the plan

    ns = dict(manifest=str(manifest), dest=str(ipod), out=str(tmp_path / "out"), max_delete=200, keep_audiobooks=False)
    assert host.cmd_mirror(NS(**ns, dry_run=True)) == 0
    assert "SUMMARY renamed=2 copied=2 deleted=1 " in capsys.readouterr().out
    assert host.cmd_mirror(NS(**{**ns, "max_delete": 0}, dry_run=False)) == 25       # over the cap: nothing changed
    assert (ipod / "0_OLD/Gone/01 - Gone.flac").exists()

    assert host.cmd_mirror(NS(**ns, dry_run=False)) == 0
    files = sorted(p.relative_to(ipod).as_posix() for p in ipod.rglob("*") if p.is_file())
    assert [unicodedata.normalize("NFC", f) for f in files] == [
        "0_POP/yeule/Glitch.bmark", "0_POP/yeule/Glitch/01 - Bites.flac",
        "0_ROCK/Blue Öyster Cult/Agents of Fortune/01 - Reaper.mp3",
        "0_ROCK/Cat Power/Jukebox/01 - New York.flac", "0_ROCK/Cat Power/Jukebox/02 - Ramblin.flac"]
    copy = (tmp_path / "out/copy.lst").read_bytes().split(b"\0")[:-1]
    assert sorted(c.decode() for c in copy) == ["0_JAZZ/Dave Brubeck/Time Out/01 - Blue Rondo.flac",
                                                "0_POP/yeule/Glitch/01 - Bites.flac"]
    times = json.loads((tmp_path / "out/times.json").read_text())
    assert times["0_JAZZ/Dave Brubeck/Time Out/01 - Blue Rondo.flac"] == T + off           # reads as T on the server
    assert times["0_ROCK/Cat Power/Jukebox/02 - Ramblin.flac"] == T + off                  # its time put right
    assert "0_ROCK/Cat Power/Jukebox/01 - New York.flac" not in times
    host.cmd_settimes(NS(dest=str(ipod), times=str(tmp_path / "out/times.json")))
    assert (ipod / "0_ROCK/Cat Power/Jukebox/02 - Ramblin.flac").stat().st_mtime == T + off


def test_dotclean_removes_macos_sidecars(tmp_path):
    for rel in ("FLAC/a/._01.flac", "FLAC/a/01.flac", "Playlists/._Run.m3u", ".aquaria/._id"):
        p = tmp_path / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"x")
    host.cmd_dotclean(NS(mount=str(tmp_path)))
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()) == ["FLAC/a/01.flac"]
