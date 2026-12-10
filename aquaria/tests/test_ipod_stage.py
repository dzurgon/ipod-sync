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
