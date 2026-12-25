#!/usr/bin/env python3
"""Build the Walkman folder from the music library.

The Sony NWZ-B183 plays MP3 (up to 320 kbps) and WMA only, from a FAT filesystem.
This tool keeps MUSIC_DIR/Walkman as a derived copy of the library:

  Spotify/<Folder>/<song>         -> Walkman/<Folder>/<song>.mp3
  Backup/<Group>/<song>           -> Walkman/Backup - <Group>/<song>.mp3
                                     (or the better copy in Upgrades/<Group>/, when one exists)

MP3 sources are copied without re-encoding (only the tags are rewritten as ID3v2.3,
which older Sony players read best). Everything else (FLAC, WAV, M4A, video) is
encoded once to MP3 320 kbps CBR, 44.1 kHz stereo.

Subcommands:
  convert         build or refresh the Walkman folder (default)
  plan-upgrades   write Sockseek list files that look for better copies of Backup songs
  report          show the Walkman folder size per folder against the player's capacity

It only ever deletes files it created itself (tracked in .walkman/manifest.json).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor

MUSIC = os.environ.get("MUSIC_DIR", "/music")
STATE = os.path.join(MUSIC, ".walkman")
WALKMAN = os.path.join(MUSIC, "Walkman")
CAPACITY = int(os.environ.get("WALKMAN_CAPACITY_BYTES", 3_700_000_000))  # usable space on a 4 GB NWZ-B183
AUDIO = {".mp3", ".flac", ".wav", ".aif", ".aiff", ".m4a", ".mp4", ".aac", ".ogg", ".opus",
         ".wma", ".alac", ".ape", ".wv", ".webm", ".mkv"}
FAT_BAD = re.compile(r'[<>:/\\|?*\x00-\x1f]')
SKIP_DIRS = {".sockseek-staging"}
UPGRADE_KEEP_KBPS = 300   # Backup songs at or above this bitrate are left as they are
lock = threading.Lock()


def fat_safe(name, limit=120):
    """A file or folder name the Walkman's FAT and the exFAT share both accept."""
    name = FAT_BAD.sub(" ", name.replace('"', "'"))
    name = re.sub(r"\s+", " ", name).strip().rstrip(".").strip()
    return name[:limit].rstrip(" .") or "_"


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
                          "-show_streams", "-select_streams", "a:0", path],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return None
    d = json.loads(out.stdout or "{}")
    fmt, streams = d.get("format", {}), d.get("streams", [])
    if not streams:
        return None
    s = streams[0]
    tags = {k.lower(): v for k, v in {**fmt.get("tags", {}), **s.get("tags", {})}.items()}
    br = s.get("bit_rate") or fmt.get("bit_rate") or 0
    return {"codec": s.get("codec_name"), "kbps": int(br) // 1000,
            "duration": float(fmt.get("duration") or 0), "tags": tags}


def audio_files(folder):
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for f in sorted(files):
            if not f.startswith(".") and os.path.splitext(f)[1].lower() in AUDIO:
                yield os.path.join(root, f)


def subdirs(path):
    if not os.path.isdir(path):
        return []
    return sorted(d for d in os.listdir(path) if os.path.isdir(os.path.join(path, d)) and not d.startswith("."))


# --- upgrades ---------------------------------------------------------------

def fix_mojibake(s):
    """Names zipped on a Mac and unzipped as CP437 ('Sen╠âorita' -> 'Señorita')."""
    try:
        fixed = s.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s
    return unicodedata.normalize("NFC", fixed)


def strip_accents(s):
    """Search text without accents: Soulseek peers name files both ways."""
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def load_map(group):
    """line number -> stem, append-only so Sockseek's {line} file names stay valid."""
    path = os.path.join(STATE, "upgrades", f"{group}.map.tsv")
    rows = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            n, stem, *_ = line.rstrip("\n").split("\t")
            rows[int(n)] = stem
    return rows


def plan_upgrades(args):
    os.makedirs(os.path.join(STATE, "upgrades"), exist_ok=True)
    for group in subdirs(os.path.join(MUSIC, "Backup")):
        list_path = os.path.join(STATE, "upgrades", f"{group}.txt")
        map_path = os.path.join(STATE, "upgrades", f"{group}.map.tsv")
        lines = open(list_path, encoding="utf-8").read().splitlines() if os.path.exists(list_path) else []
        # A row past the end of the list belongs to a song that was never searched
        # (older versions wrote the map first, and a run can be interrupted).
        known = {stem for n, stem in load_map(group).items() if n <= len(lines)}
        new_rows = []
        skipped = 0
        for src in audio_files(os.path.join(MUSIC, "Backup", group)):
            stem = os.path.splitext(os.path.basename(src))[0]
            if stem in known:
                continue
            # Unreadable (some originals are 0-byte) still gets a search, by file name.
            p = probe(src) or {"codec": None, "kbps": 0, "tags": {}}
            if p["codec"] == "flac" or p["kbps"] >= UPGRADE_KEEP_KBPS:
                skipped += 1
                continue
            artist = p["tags"].get("artist", "").split(";")[0]
            title = p["tags"].get("title", "")
            if not title:
                name = fix_mojibake(stem)
                artist, _, title = name.rpartition(" - ") if " - " in name else ("", "", name)
            clean = lambda s: re.sub(r'[",]', " ", strip_accents(s)).strip()
            # No length condition: many old files are truncated rips, so their length is
            # not the song's. strict-title in the Sockseek profile guards against wrong songs.
            fields = ([f"artist={clean(artist)}"] if artist else []) + [f"title={clean(title)}"]
            # Must beat the original: 320 for a 256 kbps file, otherwise at least 256.
            need = 320 if p["kbps"] >= 256 else 256
            lines.append(f's:"{", ".join(fields)}"  "br>={need}"')
            new_rows.append(f"{len(lines)}\t{stem}\t{p['kbps']}\n")
        # The list first: a run that dies before the map is written searches those
        # songs again under new numbers. The other order would never search them.
        with open(list_path + ".tmp", "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
        os.replace(list_path + ".tmp", list_path)
        with open(map_path, "a", encoding="utf-8") as m:
            m.writelines(new_rows)
        print(f"{group}: {len(new_rows)} new, {len(lines)} in list, {skipped} already {UPGRADE_KEEP_KBPS}+ kbps or lossless")


def upgrade_for(group, stem):
    """Path of a downloaded better copy of Backup/<group>/<stem>, if there is one."""
    rows = upgrade_cache.setdefault(group, {v: k for k, v in load_map(group).items()})
    n = rows.get(stem)
    folder = os.path.join(MUSIC, "Upgrades", group)
    if n is None or not os.path.isdir(folder):
        return None
    for f in os.listdir(folder):
        if os.path.splitext(f)[0] == str(n) and os.path.splitext(f)[1].lower() in AUDIO:
            return os.path.join(folder, f)
    return None


upgrade_cache = {}


# --- convert ----------------------------------------------------------------

def desired():
    """target path relative to Walkman/ -> source path."""
    want = {}
    for folder in subdirs(os.path.join(MUSIC, "Spotify")):
        for src in audio_files(os.path.join(MUSIC, "Spotify", folder)):
            stem = os.path.splitext(os.path.basename(src))[0]
            want[f"{fat_safe(folder)}/{fat_safe(stem)}.mp3"] = src
    for group in subdirs(os.path.join(MUSIC, "Backup")):
        for src in audio_files(os.path.join(MUSIC, "Backup", group)):
            stem = os.path.splitext(os.path.basename(src))[0]
            better = upgrade_for(group, stem)
            if not better and os.path.getsize(src) == 0:
                continue  # an empty original (some are, in the old zips): wait for an upgrade
            name = fat_safe(display_name(src) or fix_mojibake(stem))
            target = f"{fat_safe('Backup - ' + group)}/{name}.mp3"
            n = 2
            while target in want:  # two old files with the same tags
                target = f"{fat_safe('Backup - ' + group)}/{name} ({n}).mp3"
                n += 1
            want[target] = better or src
    return want


def display_name(src):
    """'Artist - Title' from the original file's tags, so the name stays put after an upgrade."""
    p = probe(src)
    if not p:
        return None
    artist, title = p["tags"].get("artist", "").strip(), p["tags"].get("title", "").strip()
    return f"{artist} - {title}" if artist and title else None


def signature(src):
    st = os.stat(src)
    return {"src": os.path.relpath(src, MUSIC), "mtime": int(st.st_mtime), "size": st.st_size}


def encode(src, dst):
    p = probe(src)
    if not p:
        return "unreadable"
    tmp = dst + ".part"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-threads", "1", "-i", src, "-map", "0:a:0",
           "-map_metadata", "0", "-id3v2_version", "3", "-write_id3v1", "1"]
    if p["codec"] == "mp3":
        cmd += ["-c:a", "copy"]
        how = f"copied ({p['kbps']} kbps mp3)"
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", "320k", "-ar", "44100", "-ac", "2"]
        how = f"encoded 320k from {p['codec']}"
    if not p["tags"].get("title"):  # untagged: let the Walkman show the file name's parts
        stem = os.path.splitext(os.path.basename(dst))[0]
        artist, _, title = stem.rpartition(" - ") if " - " in stem else ("", "", stem)
        cmd += ["-metadata", f"title={title}"] + (["-metadata", f"artist={artist}"] if artist else [])
    cmd += ["-f", "mp3", tmp]
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        if os.path.exists(tmp):
            os.remove(tmp)
        return "failed: " + r.stderr.strip().splitlines()[-1][:200] if r.stderr.strip() else "failed"
    os.replace(tmp, dst)
    return how


def convert(args):
    os.makedirs(STATE, exist_ok=True)
    man_path = os.path.join(STATE, "manifest.json")
    manifest = json.load(open(man_path)) if os.path.exists(man_path) else {}
    want = desired()
    todo = [(t, s) for t, s in want.items()
            if manifest.get(t) != signature(s) or not os.path.exists(os.path.join(WALKMAN, t))]
    gone = [t for t in manifest if t not in want]
    print(f"Walkman: {len(want)} songs wanted, {len(todo)} to build, {len(gone)} to remove")
    if args.dry_run:
        for t, s in todo[:args.show]:
            print(f"  would build {t}  <-  {os.path.relpath(s, MUSIC)}")
        for t in gone[:args.show]:
            print(f"  would remove {t}")
        return

    def save():
        with open(man_path + ".tmp", "w") as f:
            json.dump(manifest, f, indent=0, sort_keys=True)
        os.replace(man_path + ".tmp", man_path)

    counts = {}

    def work(item):
        t, s = item
        result = encode(s, os.path.join(WALKMAN, t))
        with lock:
            key = result.split(" (")[0].split(" from ")[0]
            counts[key] = counts.get(key, 0) + 1
            if not result.startswith(("failed", "unreadable")):
                manifest[t] = signature(s)
            else:
                print(f"  {result}: {os.path.relpath(s, MUSIC)}", file=sys.stderr)
            if sum(counts.values()) % 25 == 0:
                save()

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(work, todo))
    for t in gone:
        path = os.path.join(WALKMAN, t)
        if os.path.exists(path):
            os.remove(path)
        manifest.pop(t, None)
        d = os.path.dirname(path)
        while d != WALKMAN and os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
            d = os.path.dirname(d)
    save()
    print("  " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) if counts else "  nothing to do")
    report(args)


def report(args):
    sizes = {}
    for t in json.load(open(os.path.join(STATE, "manifest.json"))) if os.path.exists(os.path.join(STATE, "manifest.json")) else []:
        p = os.path.join(WALKMAN, t)
        if os.path.exists(p):
            folder = t.split("/")[0]
            n, b = sizes.get(folder, (0, 0))
            sizes[folder] = (n + 1, b + os.path.getsize(p))
    total = sum(b for _, b in sizes.values())
    for folder, (n, b) in sorted(sizes.items()):
        print(f"  {b / 1e9:5.2f} GB  {n:4d} songs  {folder}")
    print(f"  {total / 1e9:5.2f} GB total; the Walkman holds about {CAPACITY / 1e9:.1f} GB"
          + ("" if total <= CAPACITY else ": copy only the folders you want"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="convert", choices=["convert", "plan-upgrades", "report"])
    ap.add_argument("--dry-run", action="store_true", help="show what convert would do, change nothing")
    ap.add_argument("--jobs", type=int, default=2, help="parallel ffmpeg processes (default 2)")
    ap.add_argument("--show", type=int, default=20, help="dry run: how many planned items to list")
    args = ap.parse_args()
    {"convert": convert, "plan-upgrades": plan_upgrades, "report": report}[args.command](args)


if __name__ == "__main__":
    main()
