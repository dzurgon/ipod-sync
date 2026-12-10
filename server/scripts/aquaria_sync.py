#!/usr/bin/env python3
"""
aquaria_sync.py — host-side helper that lets ipod-sync.sh sync per-iPod, per-user plans
saved in Aquaria (the web app), instead of mirroring everything to every iPod.

Deploy to: /usr/local/lib/ipod-sync/aquaria_sync.py   (stdlib only)

Reads AQUARIA_URL (default http://127.0.0.1:8337) and AQUARIA_HOST_TOKEN from the
environment (ipod-sync.sh sources /etc/ipod-sync/aquaria.env). Subcommands:

  identify  --mount M [--devname D]   print the iPod's signature: the .aquaria/id marker
                                      on the iPod, else USB serial, else FS UUID, else
                                      a new marker. Writes metadata to M/.aquaria/host.json
  seen      --mount M --sig S         register with Aquaria. exit 0 linked · 10 not linked
                                      · 20 Aquaria unreachable / host API disabled
  pull      --mount M --sig S         import playlists created on the iPod (.m3u/.m3u8, not ones
                                      we pushed); each original is kept as <name>.imported
  relocate  --stage DIR --dest DIR    before the music rsync: files that only moved or were
                                      renamed on the server (same size + mtime) are renamed on
                                      the iPod instead of deleted and copied again. --manifest
                                      FILE in place of --stage: the stage tree as `manifest` wrote
                                      it (syncing from another computer, mac/ipod-helper)
  manifest  --stage DIR               print the stage tree as JSON {path: [size, mtime]}
  mirror    --manifest F --dest DIR --out DIR [--max-delete N] [--keep-audiobooks] [--dry-run]
                                      syncing from a Mac: renames + deletions on the iPod, and the
                                      copy list / times for rsync (FAT names and times read
                                      differently there — see cmd_mirror)
  settimes  --dest DIR --times FILE   after that copy: the times mirror worked out
  dotclean  --mount M                 remove the ._ files macOS writes beside files on the iPod
  prune     --mount M --pushed FILE   delete playlists we pushed before that left the plan,
                                      and covers (<name>.jpg) we no longer push
                                      (never touches playlists made on the iPod)
  stage     --mount M --sig S --music-root R --out DIR
            builds DIR/music      symlink tree: <iPod path> -> <server file/folder>
                   DIR/playlists  the .m3u files this iPod should hold
                   DIR/pushed.json  names we pushed (copied to the iPod after a good push)
                   DIR/scrobble.env  Last.fm user + session for the owner (mode 600), if on
                   DIR/music/0_AUDIOBOOKS/<Author>/<Title>/  BookLog's audiobooks for this iPod, from
                                  BOOKS_DIR (default /mnt/data/media/books); DIR/keep-audiobooks when
                                  BookLog couldn't be asked (the sync then leaves the iPod's copy alone)
  plays     --mount M --sig S         send Rockbox's .rockbox/playback.log to Aquaria, which
                                      scrobbles it to the owner's Last.fm; sent lines move to
                                      .rockbox/playback_scrobbled.log (IPOD_TIMEZONE = the
                                      iPod clock's zone, e.g. America/Chicago). Rockbox bookmarks
                                      in FLAC/0_AUDIOBOOKS go along (BookLog: where you got to)
  rockbox-db --mount M                turn on the Rockbox database's Auto Update, so the iPod's
                                      next start-up adds what this sync copied (Rockbox scans
                                      only then, and never after USB). exit 3: no database yet
  report    --sig S --status syncing|ok|warning|error|unmounting|safe|removed [--message TEXT] [--stats JSON]
                                      ok/warning/error are results; syncing/unmounting/safe/removed
                                      only update the live state shown on the My iPod page
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from pathlib import Path

URL = os.environ.get("AQUARIA_URL", "http://127.0.0.1:8337").rstrip("/")
TOKEN = os.environ.get("AQUARIA_HOST_TOKEN", "")
_ROCKBOX_VOLUME = re.compile(r"^/<[A-Za-z]+\d*>(?=/)")   # Rockbox writes /<HDD0>/FLAC/…
STATE_DIR = ".aquaria"            # on the iPod: id marker, pushed.json, host.json
BOOKS_DIR = Path(os.environ.get("BOOKS_DIR", "/mnt/data/media/books"))   # BookLog's library (audiobooks)
AUDIOBOOKS = "0_AUDIOBOOKS"       # their folder inside the iPod's music folder


class Unreachable(Exception):
    pass


def api(method: str, path: str, body: dict | None = None, ok404: bool = False):
    req = urllib.request.Request(
        URL + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-Aquaria-Token": TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        if ok404 and e.code == 404:
            return None
        raise Unreachable(f"{method} {path}: HTTP {e.code} {e.read()[:200]!r}")
    except (urllib.error.URLError, OSError) as e:
        raise Unreachable(f"{method} {path}: {e}")


def fetch(path: str) -> bytes | None:
    """Raw GET (images); None on 404."""
    req = urllib.request.Request(URL + path, headers={"X-Aquaria-Token": TOKEN})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise Unreachable(f"GET {path}: HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        raise Unreachable(f"GET {path}: {e}")


def sig_path(sig: str) -> str:
    return "/api/host/ipods/" + urllib.parse.quote(sig, safe="")


# ── identify ─────────────────────────────────────────────────────────────────

def udev_props(dev: str) -> dict:
    try:
        out = subprocess.run(["udevadm", "info", "--query=property", f"--name={dev}"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return dict(l.split("=", 1) for l in out.splitlines() if "=" in l)


def rockbox_info(mount: Path) -> dict:
    info = {}
    try:
        for line in (mount / ".rockbox" / "rockbox-info.txt").read_text(errors="replace").splitlines():
            k, _, v = line.partition(":")
            info[k.strip().lower()] = v.strip()
    except OSError:
        pass
    return info


def cmd_identify(a) -> int:
    mount = Path(a.mount)
    dev = a.devname
    if not dev:
        try:
            dev = subprocess.run(["findmnt", "-n", "-o", "SOURCE", str(mount)],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            dev = ""
    props = udev_props(dev) if dev else {}
    state = mount / STATE_DIR
    marker = state / "id"
    # The marker wins: the USB serial the kernel reports for the same iPod can change
    # between plugs (e.g. 300000000000A2700149D8299 vs 000A2700149D8299).
    if marker.is_file() and marker.read_text().strip():
        sig = marker.read_text().strip()
    elif props.get("ID_SERIAL_SHORT"):
        sig = props["ID_SERIAL_SHORT"]
    elif props.get("ID_FS_UUID"):
        sig = "fs-" + props["ID_FS_UUID"]
    else:
        sig = "aq-" + uuid.uuid4().hex[:16]
    state.mkdir(exist_ok=True)
    if not marker.is_file():
        marker.write_text(sig + "\n")

    rb = rockbox_info(mount)
    du = shutil.disk_usage(mount)
    meta = {
        "model": rb.get("target") or props.get("ID_MODEL", "").replace("_", " ") or None,
        "rockbox": rb.get("version"),
        "capacity": f"{du.total / 1e9:.0f} GB",
        "free": f"{du.free / 1e9:.1f} GB",
        "usb_serial": props.get("ID_SERIAL_SHORT"),
        "fs_uuid": props.get("ID_FS_UUID"),
    }
    (state / "host.json").write_text(json.dumps({k: v for k, v in meta.items() if v}, indent=1))
    print(sig)
    return 0


def _meta(mount: Path) -> dict:
    try:
        return json.loads((mount / STATE_DIR / "host.json").read_text())
    except (OSError, ValueError):
        return {}


# ── seen / pull / stage / report ─────────────────────────────────────────────

def cmd_seen(a) -> int:
    if not TOKEN:
        print("AQUARIA_HOST_TOKEN not set", file=sys.stderr)
        return 20
    try:
        r = api("POST", sig_path(a.sig) + "/seen", {"metadata": _meta(Path(a.mount))})
    except Unreachable as e:
        print(e, file=sys.stderr)
        return 20
    if not r.get("linked"):
        return 10
    print(f"{r['name']} (owner: {r['owner']})")
    return 11 if r.get("dry_run") else 0          # 11: look, report, change nothing


PUSHED_COPIES = "pushed"       # STATE_DIR/pushed/<name>.m3u: each playlist as we last pushed it


def _m3u_lines(f: Path) -> list[str]:
    """A playlist's tracks as comparable lines: no comments, no Rockbox volume (/<HDD0>), one
    Unicode form."""
    out = []
    for l in f.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff").splitlines():
        l = l.strip()
        if l and not l.startswith("#"):
            out.append(_nfc(_ROCKBOX_VOLUME.sub("", l)))
    return out


def _pull_liked(mount: Path, sig: str, plan: dict) -> None:
    """Songs added to (or removed from) Liked on the iPod since we last pushed it → ♥ in Aquaria,
    so they survive this sync's push and show in the web player. Without a copy of the last push
    (the first time), only additions count."""
    name = next((p["name"] for p in plan["playlists"] if p.get("liked")), None)
    if not name:
        return
    f = mount / "Playlists" / (_safe_name(name) + ".m3u")
    if not f.is_file():
        return                                     # gone from the iPod: no reason to un-♥ everything
    now = _m3u_lines(f)
    base_f = mount / STATE_DIR / PUSHED_COPIES / f.name
    base = _m3u_lines(base_f) if base_f.is_file() else []
    added = [l for l in dict.fromkeys(now) if l not in set(base)]
    removed = [l for l in dict.fromkeys(base) if l not in set(now)] if base_f.is_file() else []
    if not added and not removed:
        return
    r = api("POST", sig_path(sig) + "/liked", {"added": added, "removed": removed})
    print(f"  Liked on the iPod: {r['added']} song(s) added, {r['removed']} removed → ♥ in Aquaria")


def cmd_pull(a) -> int:
    mount = Path(a.mount)
    pdir = mount / "Playlists"
    pushed_file = mount / STATE_DIR / "pushed.json"
    try:
        pushed = set(json.loads(pushed_file.read_text()))
    except (OSError, ValueError):
        pushed = set()
    plan = api("GET", sig_path(a.sig) + "/plan")
    known = {_nfc(p["name"]).casefold() for p in plan["playlists"]} | {_nfc(n).casefold() for n in pushed}
    n = 0
    files = [f for f in pdir.iterdir() if f.is_file() and f.suffix.lower() in (".m3u", ".m3u8")
             and not f.name.startswith("._")] if pdir.is_dir() else []
    for f in sorted(files):
        if _nfc(f.stem).casefold() in known:
            continue
        lines = [l.strip() for l in f.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff").splitlines()
                 if l.strip() and not l.startswith("#")]
        r = api("POST", sig_path(a.sig) + "/playlists", {"name": f.stem, "lines": lines})
        # Saved on the server now; it comes back as <name>.m3u in the push. Keep the
        # original as a backup Rockbox won't list (so the iPod doesn't show it twice).
        f.rename(f.with_name(f.name + ".imported"))
        print(f"  imported playlist from iPod: {f.name} -> {r['name']} (original kept as {f.name}.imported)")
        n += 1
    _pull_liked(mount, a.sig, plan)
    print(f"  {n} new playlist(s) imported from the iPod.")
    return 0


def _tree(root: Path, follow: bool) -> dict[str, tuple[int, float]]:
    """rel path -> (size, mtime) for every file under root."""
    out = {}
    for d, _, files in os.walk(root, followlinks=follow):
        for f in files:
            p = Path(d) / f
            try:
                st = p.stat()
            except OSError:
                continue
            out[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime)
    return out


def _want(a):
    """The plan's files {rel path: (size, mtime)} and a lister for its folders (rel path → {name:
    is a folder}): from the stage tree, or from --manifest, the server's JSON of it (a sync run
    from another computer, where the stage tree is on the server)."""
    if getattr(a, "manifest", None):
        want = {k: tuple(v) for k, v in json.loads(Path(a.manifest).read_text()).items()}
        kids: dict[str, dict[str, bool]] = {}
        for k in want:
            parts = k.split("/")
            for i in range(len(parts)):
                kids.setdefault("/".join(parts[:i]), {})[parts[i]] = i < len(parts) - 1
        return want, lambda rel: kids.get(rel, {})
    stage = Path(a.stage)

    def ls(rel: str) -> dict[str, bool]:
        try:
            return {c.name: c.is_dir() for c in (stage / rel).iterdir()}
        except OSError:
            return {}
    return _tree(stage, follow=True), ls


def cmd_manifest(a) -> int:
    """The stage tree as JSON {rel path: [size, mtime]}, for relocate / preview --manifest."""
    print(json.dumps(_tree(Path(a.stage), follow=True)))
    return 0


def cmd_relocate(a) -> int:
    """Rename files already on the iPod whose server copy moved, so rsync doesn't delete
    and recopy them. rsync keeps mtimes, so a moved file has the same size and mtime (to
    FAT's 2 s) at its new path. Only unambiguous matches move; nothing is overwritten."""
    dest = Path(a.dest)
    dry = getattr(a, "dry_run", False)
    if not dest.is_dir():
        return 0
    want, ls = _want(a)
    recased = _fix_case(ls, dest, dry)
    have = _tree(dest, follow=False)
    if dry and recased:                      # pretend the case fixes happened
        have = {recased.get(k, k): v for k, v in have.items()}
    have_ci = {k.casefold() for k in have}                     # FAT ignores case
    missing = [k for k in sorted(want) if k.casefold() not in have_ci]
    spare: dict[int, list[str]] = {}
    for k in have:
        if k not in want:
            spare.setdefault(have[k][0], []).append(k)
    moved = 0
    for k in missing:
        size, mtime = want[k]
        cands = [c for c in spare.get(size, []) if abs(have[c][1] - mtime) <= 2]
        if len(cands) > 1:                                     # same size+time: prefer same name
            cands = [c for c in cands if c.rsplit("/", 1)[-1] == k.rsplit("/", 1)[-1]]
        if len(cands) != 1:
            continue
        src, dst = dest / cands[0], dest / k
        if dst.exists():
            continue
        if dry:
            spare[size].remove(cands[0]); moved += 1
            MOVES.append((cands[0], k))
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        except OSError as e:
            print(f"  couldn't move {cands[0]}: {e}", file=sys.stderr)
            continue
        spare[size].remove(cands[0])
        moved += 1
    for d, _, _ in sorted(os.walk(dest), key=lambda t: -len(t[0])):   # tidy emptied folders
        if Path(d) != dest:
            try:
                Path(d).rmdir()
            except OSError:
                pass
    if moved and not dry:
        print(f"  Moved {moved} file(s) on the iPod to match renames on the server (no recopy).")
    return 0


MOVES: list[tuple[str, str]] = []           # dry run: the renames relocate would make


def _nfc(s: str) -> str:
    """macOS lists the iPod's names decomposed (e + combining accent), the server composed:
    compare them in one form."""
    return unicodedata.normalize("NFC", s)


def _fix_case(ls, dest: Path, dry: bool, norm=lambda s: s) -> dict[str, str]:
    """Folders / files whose name changed only in capitalisation. FAT treats them as the same
    name, so rsync --delete would remove the old one and copy it all again; rename it in
    place instead (through a temporary name, as FAT needs). Returns {old path: new path}."""
    out: dict[str, str] = {}

    def walk(srel: str, d: Path):
        entries = ls(srel)                           # the stage folder's {name: is a folder}
        wanted = {norm(n).casefold(): n for n in entries}
        try:
            here = [c for c in d.iterdir()]
        except OSError:
            return
        rel = srel + "/" if srel else ""
        for c in here:
            want = wanted.get(norm(c.name).casefold())
            if want is None:
                continue
            if norm(want) != norm(c.name):
                old_rel, new_rel = f"{rel}{c.name}", f"{rel}{want}"
                if dry:
                    MOVES.append((old_rel, new_rel))
                else:
                    tmp = c.with_name(c.name + ".aquaria-case")
                    try:
                        c.rename(tmp); tmp.rename(d / want)
                    except OSError as e:
                        print(f"  couldn't fix the case of {old_rel}: {e}", file=sys.stderr)
                        continue
                if c.is_dir():
                    for sub, _, files in os.walk(c if dry else d / want):
                        for f in files:
                            p = (Path(sub) / f).relative_to(c if dry else d / want).as_posix()
                            out[f"{old_rel}/{p}"] = f"{new_rel}/{p}"
                else:
                    out[old_rel] = new_rel
            nd = d / (c.name if dry else want)
            if entries[want] and nd.is_dir():
                walk(f"{rel}{want}", nd)
    walk("", dest)
    if out and not dry:
        print(f"  Fixed the capitalisation of {len(out)} file(s) on the iPod (renamed, not recopied).")
    return out


# ── Syncing from a Mac (mac/ipod-helper) ─────────────────────────────────────────
# There rsync can't decide what changed: macOS lists the iPod's names decomposed (so every
# accented name looks new) and reads its file times as local time where the server reads UTC
# (FAT stores no time zone, so everything the server copied looks hours off). `mirror` works
# out the renames, deletions and copies itself; rsync then only copies the list it's given,
# and `settimes` stamps the copies so the server, reading them as UTC, sees its own times.

def _calibrate(pairs) -> dict[bool, int | None]:
    """How far the iPod's file times read from the server's on this computer, learnt from files
    both have (same size): a whole number of quarter hours, by season (daylight saving or not).
    None for a season with no such file."""
    seen: dict[bool, Counter] = {False: Counter(), True: Counter()}
    for have_mt, want_mt in pairs:
        d = have_mt - want_mt
        q = round(d / 900) * 900
        if q and abs(d - q) <= 2 and abs(q) <= 14 * 3600:
            seen[bool(time.localtime(want_mt).tm_isdst)][q] += 1
    return {dst: (c.most_common(1)[0][0] if c else None) for dst, c in seen.items()}


def _junk(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return name == ".DS_Store" or name.startswith("._") or name.endswith(".tmp")


def cmd_mirror(a) -> int:
    """Make --dest match the plan (--manifest), the way the server's rsync --delete would:
    renames first (moved / renamed / recased on the server: no recopy), then deletions, then
    --out/copy.lst (NUL-separated server paths for rsync --files-from) and --out/times.json
    ({path: mtime to set} for the copies, and for files whose time reads in this computer's
    zone). Rockbox bookmarks (*.bmark) stay; so does 0_AUDIOBOOKS with --keep-audiobooks.
    exit 25 (and nothing changed) when it would delete more than --max-delete files.
    --dry-run: print what it would do, change nothing."""
    dest, out = Path(a.dest), Path(a.out) if a.out else None
    dry = a.dry_run
    want, ls = _want(a)
    recased = _fix_case(ls, dest, dry, norm=_nfc) if dest.is_dir() else {}
    have = _tree(dest, follow=False) if dest.is_dir() else {}
    if dry and recased:
        have = {recased.get(k, k): v for k, v in have.items()}
    key = lambda k: _nfc(k).casefold()                              # FAT: one name, any case/form
    W = {key(k): k for k in want}
    H = {key(k): k for k in have}
    cal = _calibrate((have[H[x]][1], want[W[x]][1]) for x in W.keys() & H.keys()
                     if have[H[x]][0] == want[W[x]][0])

    def offset(mt: float) -> int:          # this computer's reading of a time the server wrote
        o = cal[bool(time.localtime(mt).tm_isdst)]
        return o if o is not None else -time.localtime(mt).tm_gmtoff

    def same(h: tuple, w: tuple) -> bool:
        return h[0] == w[0] and (abs(h[1] - w[1]) <= 2 or abs(h[1] - w[1] - offset(w[1])) <= 2)

    def kept(rel: str) -> bool:
        return rel.endswith(".bmark") or (a.keep_audiobooks and rel.startswith(AUDIOBOOKS + "/"))

    # 1. Renames: a missing file whose bytes are already on the iPod under another name.
    spare: dict[int, list[str]] = {}
    for hk, rel in H.items():
        if hk not in W and not kept(rel) and not _junk(rel):
            spare.setdefault(have[rel][0], []).append(hk)
    moves = []
    for x in sorted(W.keys() - H.keys()):
        w = want[W[x]]
        cands = [c for c in spare.get(w[0], []) if same(have[H[c]], w)]
        if len(cands) > 1:
            cands = [c for c in cands if c.rsplit("/", 1)[-1] == x.rsplit("/", 1)[-1]]
        if len(cands) == 1:
            moves.append((H[cands[0]], W[x]))
            spare[w[0]].remove(cands[0])
    moved = {key(o): n for o, n in moves}
    for o, n in moves:
        have[n] = have.pop(o)
    H = {key(k): k for k in have}

    # 2. Copies (new, or different from the server's) and times to put right.
    copy, times = [], {}
    for x, rel in W.items():
        w = want[rel]
        h = have.get(H[x]) if x in H else None
        if h is None or not same(h, w):
            copy.append(rel)
            times[rel] = w[1] + offset(w[1])
        elif abs(h[1] - w[1] - offset(w[1])) > 2:                  # same file, time in our zone
            times[rel] = w[1] + offset(w[1])
    delete = [rel for hk, rel in H.items() if hk not in W and not kept(rel)]
    real = [d for d in delete if not _junk(d)]

    size = sum(want[r][0] for r in copy)
    print(f"  {len(moves) + len(recased)} renamed, {len(copy)} to copy ({size / 1e9:.2f} GB), "
          f"{len(real)} to delete, {len(times) - len(copy)} time(s) to correct")
    print(f"SUMMARY renamed={len(moves) + len(recased)} copied={len(copy)} deleted={len(real)} copy_gb={size / 1e9:.2f}")
    if len(real) > a.max_delete:
        for d in sorted(real)[:20]:
            print(f"   would delete {d}", file=sys.stderr)
        print(f"  stopped: it would delete {len(real)} files (more than {a.max_delete})", file=sys.stderr)
        return 25
    if dry:
        for o, n in moves[:50]:
            print(f"   rename  {o}  ->  {n}")
        for d in sorted(real)[:50]:
            print(f"   delete  {d}")
        return 0

    for o, n in moves:
        src, dst = dest / o, dest / n
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        except OSError as e:
            print(f"  couldn't move {o}: {e}", file=sys.stderr)
            copy.append(n); times[n] = want[n][1] + offset(want[n][1])
    for d in delete:
        try:
            (dest / d).unlink()
        except OSError as e:
            print(f"  couldn't delete {d}: {e}", file=sys.stderr)
    for d, _, _ in sorted(os.walk(dest), key=lambda t: -len(t[0])):   # tidy emptied folders
        if Path(d) != dest:
            try:
                Path(d).rmdir()
            except OSError:
                pass
    if moves:
        print(f"  Moved {len(moves)} file(s) on the iPod to match renames on the server (no recopy).")
    if delete:
        print(f"  Deleted {len(delete)} file(s) no longer in the plan.")
    out.mkdir(parents=True, exist_ok=True)
    (out / "copy.lst").write_bytes(b"".join(r.encode() + b"\0" for r in sorted(copy)))
    (out / "times.json").write_text(json.dumps(times))
    return 0


def cmd_settimes(a) -> int:
    """After the copy: give each file in --times its time (see mirror)."""
    dest, bad = Path(a.dest), 0
    for rel, t in json.loads(Path(a.times).read_text()).items():
        try:
            os.utime(dest / rel, (t, t))
        except OSError:
            bad += 1
    if bad:
        print(f"  couldn't set the time of {bad} file(s); they'll be copied again next sync", file=sys.stderr)
    return 0


def cmd_dotclean(a) -> int:
    """Delete the ._<name> files macOS leaves beside files it wrote on the iPod (Rockbox would
    list ._song.flac as a song)."""
    n = 0
    for top in ("FLAC", "Playlists", STATE_DIR, ".rockbox"):
        for d, dirs, files in os.walk(Path(a.mount) / top):
            for f in files:
                if f.startswith("._"):
                    try:
                        (Path(d) / f).unlink(); n += 1
                    except OSError:
                        pass
    if n:
        print(f"  removed {n} macOS ._ file(s)")
    return 0


def cmd_preview(a) -> int:
    """Dry run: what a sync would do to the iPod — renames, copies, replacements (files that
    differ: changed on the server, or incomplete on the iPod) and deletions — per album.
    Nothing on the iPod is changed."""
    dest = Path(a.dest)
    a.dry_run = True
    MOVES.clear()
    cmd_relocate(a)
    want, _ = _want(a)
    have = _tree(dest, follow=False) if dest.is_dir() else {}
    moved_from = {o for o, _ in MOVES}
    for o, n in MOVES:                        # apply the simulated renames
        if o in have:
            have[n] = have.pop(o)
    have_ci = {k.casefold(): k for k in have}
    new, replace, short = [], [], []
    for k, (size, mtime) in want.items():
        h = have_ci.get(k.casefold())
        if h is None:
            new.append((k, size))
        elif have[h][0] != size or abs(have[h][1] - mtime) > 2:
            replace.append((k, size))
            if have[h][0] < size and k.lower().endswith(AUDIO_EXTS):
                short.append((k, have[h][0], size))
    want_ci = {k.casefold() for k in want}
    delete = [(k, v[0]) for k, v in have.items() if k.casefold() not in want_ci]
    # A deleted file that's a shorter copy of a file being copied (same name): it was incomplete.
    want_by_name: dict[str, list[int]] = {}
    for k, (size, _) in want.items():
        want_by_name.setdefault(k.rsplit("/", 1)[-1].casefold(), []).append(size)
    for k, size in delete:
        if k.lower().endswith(AUDIO_EXTS) and any(size < w for w in want_by_name.get(k.rsplit("/", 1)[-1].casefold(), [])):
            short.append((k, size, max(want_by_name[k.rsplit("/", 1)[-1].casefold()])))

    def by_album(items):
        g: dict[str, list] = {}
        for k, size in items:
            g.setdefault(k.rsplit("/", 1)[0] if "/" in k else ".", []).append(size)
        return g

    def show(title, items, verb):
        g = by_album(items)
        print(f"\n{title}: {len(items)} file(s), {sum(s for _, s in items) / 1e9:.2f} GB in {len(g)} folder(s)")
        for alb, sizes in sorted(g.items()):
            print(f"   {verb} {len(sizes):4d} files {sum(sizes) / 1e6:9.1f} MB  {alb}")

    rn: dict[tuple[str, str], int] = {}
    folder = lambda k: k.rsplit("/", 1)[0] if "/" in k else "."
    for o, n in MOVES:
        rn[(folder(o), folder(n))] = rn.get((folder(o), folder(n)), 0) + 1
    print(f"\nRenamed on the iPod (moved, not copied): {len(MOVES)} file(s)")
    for (o, n), c in sorted(rn.items()):
        print(f"   {c:4d}  {o}  ->  {n}")
    show("Copied (new on the iPod)", new, "+")
    show("Replaced (differ from the server)", replace, "~")
    show("Deleted from the iPod", delete, "-")
    if short:
        print(f"\nIncomplete on the iPod (shorter than the server's file): {len(short)}")
        for k, h, s in short[:50]:
            print(f"   {h / 1e6:8.1f} of {s / 1e6:8.1f} MB  {k}")
    print(f"\nSUMMARY renamed={len(MOVES)} copied={len(new)} replaced={len(replace)} deleted={len(delete)} "
          f"incomplete={len(short)} copy_gb={sum(s for _, s in new + replace) / 1e9:.2f}")
    return 0


def cmd_prune(a) -> int:
    """Remove playlists *we* pushed last time that aren't in this push. Anything else in
    the folder (made on the iPod, or by another tool) is never touched."""
    pdir = Path(a.mount) / "Playlists"
    try:
        before = set(json.loads((Path(a.mount) / STATE_DIR / "pushed.json").read_text()))
    except (OSError, ValueError):
        before = set()
    now = set(json.loads(Path(a.pushed).read_text()))
    for name in sorted(before - now):
        f = pdir / (_safe_name(name) + ".m3u")
        if f.is_file():
            f.unlink()
            print(f"  removed playlist no longer synced to this iPod: {f.name}")
    # Covers travel as <name>.jpg next to the .m3u: drop ours whose cover was removed too.
    staged = Path(a.pushed).parent / "playlists"
    for name in sorted(before | now):
        jpg = _safe_name(name) + ".jpg"
        if not (staged / jpg).is_file() and (pdir / jpg).is_file():
            (pdir / jpg).unlink()
    # What we just pushed, for the next sync to see what changed on the iPod (_pull_liked).
    copies = Path(a.mount) / STATE_DIR / PUSHED_COPIES
    copies.mkdir(parents=True, exist_ok=True)
    keep = {f.name for f in staged.glob("*.m3u")}
    for f in copies.glob("*.m3u"):
        if f.name not in keep:
            f.unlink()
    for name in keep:
        shutil.copyfile(staged / name, copies / name)
    return 0


def _safe_name(name: str) -> str:
    return "".join("_" if c in '/\\:*?"<>|' else c for c in name).strip() or "playlist"


IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


AUDIO_EXTS = (".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aif", ".aiff", ".alac", ".wma")
AIFF_EXTS = (".aif", ".aiff")
# Converted copies of little-endian AIFF, by source path + size + mtime (kept between syncs).
AIFF_CACHE = Path(os.environ.get("IPOD_AIFF_CACHE", Path.home() / ".cache" / "aquaria-ipod" / "aiff"))
# The converted file differs from the original, so it must not look like the copy already on
# the iPod (same size): its mtime is the original's plus this, so rsync replaces old copies.
AIFF_MTIME_SHIFT = 10


def _sowt(path: Path) -> tuple[int, int, int, int] | None:
    """Little-endian AIFF-C ("sowt", what macOS / iTunes write) — Rockbox can't decode it.
    Returns (offset of the compression type, data start, data length, bytes per sample)."""
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024)
    except OSError:
        return None
    if head[:4] != b"FORM" or head[8:12] != b"AIFC":
        return None
    i, ctype, bits, data = 12, None, None, None
    while i + 8 <= len(head):
        cid, n = head[i:i + 4], int.from_bytes(head[i + 4:i + 8], "big")
        if cid == b"COMM" and n >= 22:
            bits = int.from_bytes(head[i + 14:i + 16], "big")
            ctype = i + 8 + 18
        elif cid == b"SSND":
            off = int.from_bytes(head[i + 8:i + 12], "big")
            data = (i + 16 + off, n - 8 - off)
            break
        i += 8 + n + (n & 1)
    if ctype is None or data is None or head[ctype:ctype + 4] != b"sowt" or bits not in (16, 24, 32):
        return None
    return ctype, data[0], data[1], bits // 8


def _swap(buf: bytes, width: int) -> bytes:
    import array
    if width == 2:
        a = array.array("h"); a.frombytes(buf); a.byteswap(); return a.tobytes()
    if width == 4:
        a = array.array("i"); a.frombytes(buf); a.byteswap(); return a.tobytes()
    b = bytearray(buf)                                   # 24-bit: reverse each 3-byte sample
    b[0::3], b[2::3] = buf[2::3], buf[0::3]
    return bytes(b)


def big_endian_aiff(src: Path) -> Path | None:
    """A copy of a "sowt" AIFF-C with big-endian samples (compression "NONE"), which Rockbox
    plays. Same length, same tags and chunks; cached. None if src isn't one."""
    info = _sowt(src)
    if not info:
        return None
    ctype, start, length, width = info
    st = src.stat()
    key = f"{src}\0{st.st_size}\0{st.st_mtime_ns}".encode()
    import hashlib
    out = AIFF_CACHE / (hashlib.sha1(key).hexdigest() + ".aiff")
    if out.is_file():
        return out
    AIFF_CACHE.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(f".{os.getpid()}.tmp")
    chunk = 4 * 1024 * 1024 // (width * 2) * (width * 2)
    with open(src, "rb") as f, open(tmp, "wb") as w:
        head = bytearray(f.read(start))
        head[ctype:ctype + 4] = b"NONE"
        w.write(head)
        left = length - length % width
        while left > 0:
            buf = f.read(min(chunk, left))
            if not buf:
                break
            w.write(_swap(buf[:len(buf) - len(buf) % width], width))
            left -= len(buf)
        shutil.copyfileobj(f, w)                          # whatever follows (ID3, …) as is
    shift = AIFF_MTIME_SHIFT * 10**9
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns + shift))
    tmp.replace(out)
    return out


def _has_images(folder: Path) -> bool:
    return any(f.lower().endswith(IMAGE_EXTS) for _, _, files in os.walk(folder) for f in files)


def _needs_files(folder: Path) -> bool:
    """Rebuild this folder file by file (artwork to shrink, AIFF to convert)?"""
    for d, _, files in os.walk(folder):
        for f in files:
            low = f.lower()
            if low.endswith(IMAGE_EXTS) or (low.endswith(AIFF_EXTS) and _sowt(Path(d) / f)):
                return True
    return False


def _place(src: Path, target: Path, root: Path, sig: str) -> None:
    """Stage src at target: a symlink, except that artwork is swapped for the small
    baseline JPEG Aquaria makes for iPods (written as <name>.jpg; the library's original
    is untouched). Folders holding artwork are rebuilt file by file to make room for it."""
    if src.is_dir():
        if not _needs_files(src):
            target.symlink_to(src)
            return
        target.mkdir()
        for child in sorted(src.iterdir()):           # cover.jpg before cover.png
            if not child.name.startswith("."):
                _place(child, target / child.name, root, sig)
    elif src.suffix.lower() in IMAGE_EXTS:
        out = target.with_suffix(".jpg")
        if out.exists():
            return                                     # cover.jpg and cover.png: first wins
        try:
            art = fetch(sig_path(sig) + "/art/" + urllib.parse.quote(src.relative_to(root).as_posix()))
        except Unreachable as e:
            print(f"  artwork skipped ({e})", file=sys.stderr)
            art = None
        if art:
            out.write_bytes(art)
            st = src.stat()
            os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns))   # same file next sync → no recopy
    elif src.suffix.lower() in AIFF_EXTS and (conv := big_endian_aiff(src)):
        target.symlink_to(conv)                    # Rockbox can't play little-endian AIFF
        AIFF_USED.add(conv.name)
    else:
        target.symlink_to(src)


AIFF_USED: set[str] = set()


def cmd_stage(a) -> int:
    root, out = Path(a.music_root), Path(a.out)
    plan = api("GET", sig_path(a.sig) + "/plan")
    music, plsdir = out / "music", out / "playlists"
    music.mkdir(parents=True)
    plsdir.mkdir()

    linked: set[str] = set()
    for item in sorted(plan["music"], key=lambda m: m["dst"].count("/")):
        dst = item["dst"]
        if any(dst.startswith(p + "/") for p in linked):
            continue                                   # already inside a linked folder
        src = root / item["src"]
        if not src.exists():
            print(f"  missing on server, skipped: {item['src']}", file=sys.stderr)
            continue
        target = music / dst
        # Never create anything through a symlink — that would write into the real library.
        if any(p.is_symlink() for p in target.parents if p != music and music in p.parents):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            continue                                   # flat-layout collision: first wins
        _place(src, target, root, a.sig)
        linked.add(dst)

    names = []
    for p in plan["playlists"]:
        fname = _safe_name(p["name"]) + ".m3u"
        (plsdir / fname).write_text(p["m3u"], encoding="utf-8")
        names.append(Path(fname).stem)
        cover = p.get("cover") and fetch(f"{sig_path(a.sig)}/playlists/{p['id']}/cover")
        if cover:                                  # Rockbox opens it in its image viewer
            (plsdir / (Path(fname).stem + ".jpg")).write_bytes(cover)
    if AIFF_USED:                                  # drop conversions no longer needed
        print(f"  {len(AIFF_USED)} little-endian AIFF file(s) staged as big-endian AIFF for Rockbox")
        for f in AIFF_CACHE.glob("*.aiff"):
            if f.name not in AIFF_USED:
                f.unlink(missing_ok=True)
    (out / "pushed.json").write_text(json.dumps(names))
    (out / "plan.json").write_text(json.dumps(plan["summary"]))
    _stage_audiobooks(plan.get("audiobooks"), music, out)

    sc = plan["scrobble"]
    if sc["enabled"]:
        env = out / "scrobble.env"
        env.touch(mode=0o600)
        env.write_text(f"LASTFM_SYNC_USER={sc['lastfm_user']}\nLASTFM_SESSION_KEY_OVERRIDE={sc['session_key']}\n")
    s = plan["summary"]
    print(f"  plan for {plan['ipod']['name']} ({plan['owner']}, {plan['ipod']['layout']} layout): "
          f"{s['albums']} albums, {s['tracks']} tracks, {s['bytes'] / 1e9:.1f} GB, "
          f"{s['playlists']} playlists, scrobble {'on' if sc['enabled'] else 'off'}")
    return 0


def _stage_audiobooks(ab: dict | None, music: Path, out: Path) -> None:
    """BookLog's audiobooks → music/0_AUDIOBOOKS/<Author>/<Title>/<file> (symlinks to the books folder)."""
    if not ab or not ab.get("ok"):
        (out / "keep-audiobooks").touch()
        why = (ab or {}).get("error") or "this Aquaria doesn't send audiobooks"
        print(f"  audiobooks: left as they are on the iPod ({why})", file=sys.stderr)
        return
    root = BOOKS_DIR.resolve()
    n, size = 0, 0
    for item in ab.get("items", []):
        dst, src = Path(item["dst"]), (root / item["src"]).resolve()
        if dst.is_absolute() or ".." in dst.parts or dst.parts[0] != AUDIOBOOKS or root not in src.parents:
            continue                                   # only files from the books folder, only into 0_AUDIOBOOKS
        if not src.is_file():
            print(f"  audiobook file missing on server, skipped: {item['src']}", file=sys.stderr)
            continue
        target = music / dst
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.symlink_to(src)
            n += 1
            size += src.stat().st_size
    if n:
        print(f"  audiobooks ({ab.get('mode')}): {n} files, {size / 1e9:.2f} GB → FLAC/{AUDIOBOOKS}")


def _bookmark(line: str) -> tuple[int, str] | None:
    """(elapsed ms, file path) of a Rockbox bookmark line. New format: '>flags;index;offset;seed;elapsed;repeat;
    shuffle[;pitch;speed];<playlist>;<file>' (the file is a basename when the playlist is a folder ending in /);
    old format: the same without '>' and flags. Elapsed is the 5th number either way."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    f = line[1:].split(";") if line.startswith(">") else line.split(";")
    if len(f) < 7:
        return None
    try:
        elapsed = int(f[4])
    except ValueError:
        return None
    playlist, name = f[-2], f[-1]
    path = name if "/" in name else playlist.rstrip("/") + "/" + name
    return elapsed, path


def audiobook_bookmarks(mount: Path) -> list[dict]:
    """The newest bookmark of each audiobook folder (<folder>.bmark beside it) and of the most-recent list."""
    out = []
    files = sorted((mount / "FLAC" / AUDIOBOOKS).rglob("*.bmark")) if (mount / "FLAC" / AUDIOBOOKS).is_dir() else []
    recent = mount / ".rockbox" / "most-recent.bmark"
    for f in files + ([recent] if recent.is_file() else []):
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            clock = int(f.stat().st_mtime)
        except OSError:
            continue
        for line in lines:
            b = _bookmark(line)
            if b and f"/{AUDIOBOOKS}/" in b[1]:
                out.append({"path": b[1], "elapsed_ms": b[0], "clock": clock})
                break                                  # the first line is the newest
    return out


def _local_zone() -> str:
    tz = os.environ.get("IPOD_TIMEZONE", "").strip()
    if tz:
        return tz
    try:
        return Path("/etc/timezone").read_text().strip() or "UTC"
    except OSError:
        return "UTC"


def _shift(line: str, seconds: int) -> str:
    """A playback.log line with its start time moved back by `seconds`."""
    head, sep, rest = line.partition(":")
    return f"{int(head) - seconds}{sep}{rest}" if seconds and head.isdigit() else line


HISTORY_DAYS = 90       # iPod plays already scrobbled, re-sent each sync so Aquaria/nucOS have them


def cmd_plays(a) -> int:
    """New plays (playback.log, and .scrobbler.log if Rockbox's plugin made one) go to Aquaria,
    which records them (nucOS) and scrobbles them; afterwards they're kept on the iPod in
    .rockbox/playback_scrobbled.log. Recent history from that file is sent along every sync:
    Aquaria's ids are stable, so it only fills in what Aquaria hasn't seen."""
    root, rb = Path(a.mount), Path(a.mount) / ".rockbox"
    logs = sorted(rb.glob("playback_[0-9][0-9][0-9][0-9].log")) + [rb / "playback.log"]
    logs = [f for f in logs if f.is_file()]
    lines = [l for f in logs for l in f.read_text(encoding="utf-8", errors="replace").splitlines()]
    sl = root / ".scrobbler.log"
    scrobbler = sl.read_text(encoding="utf-8", errors="replace").splitlines() if sl.is_file() else []
    done_log = rb / "playback_scrobbled.log"
    cutoff = time.time() - HISTORY_DAYS * 86400 - 86400
    history = [l for l in (done_log.read_text(encoding="utf-8", errors="replace").splitlines()
                           if done_log.is_file() else [])
               if l.split(":", 1)[0].isdigit() and int(l.split(":", 1)[0]) >= cutoff]
    bookmarks = audiobook_bookmarks(root)
    if not lines and not any(l and not l.startswith("#") for l in scrobbler) and not bookmarks:
        has_logging = any(rb.glob("playback*.log"))
        print("  No new plays on the iPod." + ("" if has_logging else
              " Turn on Rockbox's playback log: run Plugins → Applications → Last.fm Scrobbler"
              " once and let it enable logging."))
        if not history:
            return 0
    collected = done_log.stat().st_mtime if done_log.is_file() else None
    try:
        r = api("POST", sig_path(a.sig) + "/plays",
                {"lines": lines, "scrobbler": scrobbler, "history": history, "tz": _local_zone(),
                 "history_collected_at": collected, "bookmarks": bookmarks})
    except Unreachable as e:
        print(f"  Recording plays failed, kept on the iPod for next sync: {e}", file=sys.stderr)
        return 0
    if r.get("audiobooks"):
        ab = r["audiobooks"]
        print(f"  Audiobooks → BookLog: {ab.get('new', 0)} new play(s), {ab.get('sittings', 0)} sitting(s), "
              f"{ab.get('positions', 0)} position(s)")
    elif r.get("audiobooks_error"):
        print(f"  WARN: audiobooks: {r['audiobooks_error']}", file=sys.stderr)
    if r.get("clock_skew"):
        print(f"  WARN: the iPod's clock is about {r['clock_skew'] / 3600:g} h fast — plays were "
              "shifted back. Fix it on the iPod: Settings → Time & Date.")
    if r.get("history_skew") and done_log.is_file():
        # History written before clocks were checked: store it corrected, once, so re-reading
        # it never yields the same plays at other times.
        hs = int(r["history_skew"])
        done_log.write_text("".join(_shift(l, hs) + "\n" for l in
                                    done_log.read_text(encoding="utf-8", errors="replace").splitlines()),
                            encoding="utf-8")
        print(f"  Corrected {hs / 3600:g} h of iPod clock error in the play history.")
    if r.get("off"):
        print(f"  Recorded {r['recorded']} new play(s); scrobbling is off for this iPod (or its owner "
              "hasn't connected Last.fm), so new plays stay on the iPod.")
        return 0
    if lines:
        with open(done_log, "a", encoding="utf-8") as done:            # kept with corrected times
            done.write("".join(_shift(l, int(r.get("clock_skew") or 0)) + "\n" for l in lines))
        for f in logs:
            f.unlink()
    if scrobbler:
        with open(root / ".scrobbler.log.done", "a", encoding="utf-8") as done:
            done.write("".join(l + "\n" for l in scrobbler))
        sl.unlink()
    print(f"  Scrobbled {r['scrobbled']} of {r['sent']} plays to Last.fm "
          f"({r['skipped']} skipped or too short, {r['unknown']} not in the library); "
          f"{r['recorded']} new play(s) recorded for nucOS.")
    return 0


# Rockbox's database (tagcache) only scans for new and changed files once, shortly after it
# starts — and only when its "Auto Update" setting is on (off by default) and a database
# already exists. Nothing on the disk can trigger a scan, and leaving USB mode doesn't either.
# So each sync makes sure the setting is on; the iPod's next start-up then adds this sync.
ROCKBOX_AUTOUPDATE = "tagcache_autoupdate: on"
NO_ROCKBOX_DB = 3


def _autoupdate_on(cfg: Path) -> bool | None:
    """Ensure cfg (a Rockbox config.cfg) has Auto Update on. True = changed, False = already
    on, None = left alone (not text we can safely rewrite)."""
    try:
        text = cfg.read_bytes().decode("utf-8") if cfg.exists() else ""
    except (OSError, UnicodeDecodeError):
        return None
    nl = "\r\n" if "\r\n" in text else "\n"
    out, done = [], False
    for line in text.splitlines():
        if line.strip().lower().startswith("tagcache_autoupdate"):
            if done:
                continue                                   # a duplicate: drop it
            line, done = ROCKBOX_AUTOUPDATE, True
        out.append(line)
    if not done:
        out.append(ROCKBOX_AUTOUPDATE)
    new = nl.join(out) + nl
    if new == text:
        return False
    tmp = cfg.with_name(cfg.name + ".aquaria-tmp")
    tmp.write_bytes(new.encode("utf-8"))
    os.replace(tmp, cfg)                                   # never a half-written config
    return True


def cmd_rockbox_db(a) -> int:
    rb = Path(a.mount) / ".rockbox"
    if not rb.is_dir():
        print("  Not a Rockbox iPod — no database to update.")
        return 0
    cfgs = [rb / "config.cfg"] + ([rb / "config.cfg.new"] if (rb / "config.cfg.new").exists() else [])
    changed = [_autoupdate_on(c) for c in cfgs]           # .new replaces config.cfg at boot
    if None in changed:
        print("  Couldn't read Rockbox's config.cfg — turn on Settings → General Settings → Database → "
              "Auto Update on the iPod yourself.")
    if not (rb / "database_idx.tcd").exists():
        print("  Rockbox has no music database yet. On the iPod, once: Settings → General Settings → "
              "Database → Initialize Now. After that it updates itself when it starts up.")
        return NO_ROCKBOX_DB
    print(f"  Rockbox database: Auto Update {'turned on' if any(changed) else 'is on'} — the iPod adds this "
          "sync's music the next time it starts up. To see it now: unplug, then hold Menu + Select to restart.")
    return 0


def cmd_report(a) -> int:
    try:
        api("POST", sig_path(a.sig) + "/report",
            {"status": a.status, "message": a.message, "stats": json.loads(a.stats or "{}")})
    except Unreachable as e:
        print(e, file=sys.stderr)
        return 20
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("identify"); p.add_argument("--mount", required=True); p.add_argument("--devname", default="")
    for name in ("relocate", "preview"):
        p = sub.add_parser(name); p.add_argument("--dest", required=True)
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--stage"); g.add_argument("--manifest")
    sub.choices["relocate"].add_argument("--dry-run", action="store_true")
    p = sub.add_parser("manifest"); p.add_argument("--stage", required=True)
    p = sub.add_parser("mirror"); p.add_argument("--manifest", required=True); p.add_argument("--dest", required=True)
    p.add_argument("--out", default=""); p.add_argument("--max-delete", type=int, default=200)
    p.add_argument("--keep-audiobooks", action="store_true"); p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("settimes"); p.add_argument("--dest", required=True); p.add_argument("--times", required=True)
    p = sub.add_parser("dotclean"); p.add_argument("--mount", required=True)
    p = sub.add_parser("plays"); p.add_argument("--mount", required=True); p.add_argument("--sig", required=True)
    p = sub.add_parser("seen"); p.add_argument("--mount", required=True); p.add_argument("--sig", required=True)
    p = sub.add_parser("pull"); p.add_argument("--mount", required=True); p.add_argument("--sig", required=True)
    p = sub.add_parser("stage"); p.add_argument("--mount", default=""); p.add_argument("--sig", required=True)
    p.add_argument("--music-root", required=True); p.add_argument("--out", required=True)
    p = sub.add_parser("prune"); p.add_argument("--mount", required=True); p.add_argument("--pushed", required=True)
    p = sub.add_parser("rockbox-db"); p.add_argument("--mount", required=True)
    p = sub.add_parser("report"); p.add_argument("--sig", required=True)
    p.add_argument("--status", required=True, choices=["syncing", "ok", "warning", "error", "unmounting", "safe", "removed", "dryrun"])
    p.add_argument("--message", default=""); p.add_argument("--stats", default="")
    a = ap.parse_args()
    try:
        return {"identify": cmd_identify, "seen": cmd_seen, "pull": cmd_pull, "stage": cmd_stage,
                "prune": cmd_prune, "relocate": cmd_relocate, "preview": cmd_preview, "manifest": cmd_manifest,
                "mirror": cmd_mirror, "settimes": cmd_settimes, "dotclean": cmd_dotclean, "plays": cmd_plays,
                "rockbox-db": cmd_rockbox_db, "report": cmd_report}[a.cmd](a)
    except Unreachable as e:
        print(f"Aquaria error: {e}", file=sys.stderr)
        return 20


if __name__ == "__main__":
    sys.exit(main())
