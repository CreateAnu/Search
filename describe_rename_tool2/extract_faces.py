#!/usr/bin/env python3
"""Find the people in a Google Drive folder and keep their best face crops, one folder per person.

    python extract_faces.py <folder id or link>            # first run: Person 1 = seen in the most photos, ...
    python extract_faces.py <folder id> --dry-run --limit 200   # try it on 200 photos, write nothing
    python extract_faces.py <id1> <id2>                    # several folders go into the same people
    python extract_faces.py <id>                           # run again later: only NEW photos are looked at
    python extract_faces.py --renumber                     # re-sort the people you have not renamed

The crops land in ./faces (or `faces = "..."` in settings.toml), the folder describe_rename.py already uses:
rename "Person 1" to "Phoebe" and she is named in the descriptions. See describe_lib/facebank.py for how folders
you edit (rename, move a crop, delete a crop, _others) are learned from.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from describe_lib.cli import setup_console
from describe_lib.detect import detect_remote
from describe_lib.errors import ConfigError, RcloneError
from describe_lib.facebank import Opts, run
from describe_lib.faces import Engine
from describe_lib.folders import Config, build_remote, extract_folder_id, find_config, load_config
from describe_lib.logger import L
from describe_lib.rclone import Rclone
from describe_lib.settings import apply_settings
from describe_lib.smart import split_command

HERE = Path(__file__).resolve().parent


def parse(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    B = argparse.BooleanOptionalAction
    p.add_argument("folders", nargs="*", metavar="FOLDER",
                   help="Google Drive folder ID or link (or an rclone path such as gdrive:Photos); several allowed. "
                        "None = only re-organise what is already in the bank (e.g. with --renumber)")
    p.add_argument("--out", metavar="DIR", help="where the people folders go (default: faces in settings.toml, else ./faces)")
    p.add_argument("--dry-run", action="store_true", help="show what would happen; write nothing")
    p.add_argument("--limit", type=int, default=0, metavar="N", help="only look at the first N new photos")
    p.add_argument("--renumber", action="store_true", help="re-sort 'Person N' folders by number of photos (named people keep their names)")
    p.add_argument("--recursive", action=B, default=True, help="include sub-folders (default: yes)")
    g = p.add_argument_group("tuning (defaults suit most archives)")
    g.add_argument("--keep-min", type=int, default=8, help="crops per person, at least (if that many exist)")
    g.add_argument("--keep-max", type=int, default=20, help="crops per person, at most")
    g.add_argument("--min-photos", type=int, default=3, help="photos a face must appear in to become a person")
    g.add_argument("--min-face", type=int, default=64, help="ignore faces narrower than this many pixels")
    g.add_argument("--join", type=float, default=0.45, help="similarity to count as the same person; raise it if people get mixed")
    g.add_argument("--batch", type=int, default=50, help="photos downloaded per round")
    g.add_argument("--label", default="Person {n}", help='folder name pattern (default "Person {n}")')
    g.add_argument("--config", metavar="FILE", help="settings.toml to use")
    g.add_argument("--drive-remote", default=None, metavar="NAME")
    g.add_argument("--face-model", choices=("buffalo_l", "buffalo_s"), default=None)
    g.add_argument("--face-det-size", type=int, default=None, help="detector resolution; bigger finds smaller faces, slower")
    g.add_argument("-q", "--quiet", action="store_true")
    return p.parse_args(argv)


def targets_for(args, rclone_args) -> list:
    out, remote_name = [], ""
    for raw in args.folders:
        try:
            fid = extract_folder_id(raw)
        except ConfigError:
            if ":" not in raw:
                raise
            out.append((raw, raw))                               # a plain rclone path
            continue
        remote_name = remote_name or rclone_args.drive_remote or detect_remote(rclone_args)
        out.append((build_remote(remote_name, fid), fid))
    return out


def main(argv=None, rclone=None, engine=None) -> int:
    setup_console()
    args = parse(argv)
    try:
        path = find_config(args.config, HERE)
        cfg = load_config(path) if path else Config()
        home = path.parent if path else HERE
        ns = argparse.Namespace(faces="off", drive_remote=args.drive_remote, face_model=args.face_model,
                                face_det_size=args.face_det_size)
        apply_settings(ns, cfg.settings, home)
        out = Path(args.out or cfg.settings.get("faces") or "faces").expanduser()
        faces_dir = out if out.is_absolute() else home / out
        workdir = Path(ns.workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        L.register("facebank", workdir / "logs")
        L.set_verbosity(0 if args.quiet else 1)
        rclone = rclone or Rclone(ns.rclone, split_command(ns.rclone_flags) if ns.rclone_flags else [])
        targets = targets_for(args, ns)
        if not targets and not args.renumber:
            raise ConfigError("give a Google Drive folder ID or link (or --renumber to re-sort the existing people)")
        o = Opts(keep_min=args.keep_min, keep_max=args.keep_max, min_photos=args.min_photos, min_face=args.min_face,
                 join=args.join, label=args.label, min_det=max(ns.face_det_thresh, 0.6))
        if o.keep_min > o.keep_max:
            raise ConfigError("--keep-min cannot be bigger than --keep-max")
        L.log(f"faces -> {faces_dir}", level=1)
        engine = engine or Engine(ns.face_model, ns.face_det_size, ns.face_det_thresh)
        run(engine, rclone, targets, faces_dir, workdir / "facebank_tmp", o, recursive=args.recursive,
            batch=args.batch, limit=args.limit, dry=args.dry_run, renum=args.renumber)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except RcloneError as exc:
        print(f"error: {exc}" + ("\n  (looks like a connection problem - run again to carry on where it stopped)"
                                 if exc.network else ""), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nstopped - the photos already looked at are saved; run again to carry on", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
