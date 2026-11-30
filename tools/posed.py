"""
Posed skins: a skin with a pose marker stamped into its unused top-left corner, which the
resource pack's shaders draw seated, kneeling and so on.

Only the pairs listed in posed.json at the repository root are produced - never every skin
times every pose:

    {
      "skins": {
        "DEFAULT_MALE_WHITE": ["seated", "kneeling"],
        "MAN": ["seated"]
      }
    }

Each pair is uploaded as its own manifest entry named <BASE>@<POSE> (`MAN@SEATED`), stamped
from the base's PNG at release time, so nothing but the list is committed.

The marker (two pixels, both alpha 255; everything else is the base skin unchanged):

    (0,0)  the tag, 80, 79, 83
    (1,0)  R marker version (2), G kind (0 wide/Steve, 1 slim/Alex: the base's .slim marker),
           B the pose's id (0-63)

The pose names and ids belong to the resource pack, which publishes them as poses.json in
its release. Ids are append-only, so an id recorded in the manifest stays right.

    python tools/posed.py --check                      # check posed.json (fetches poses.json)
    python tools/posed.py --check --poses run/poses.json --markdown report.md
    python tools/posed.py --stamp IN.png OUT.png --id 0 --kind slim
"""

import argparse
import collections
import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from skinfile import NAME_RE, iter_skins

ROOT = Path(__file__).resolve().parent.parent
SKINS = ROOT / "skins"
LIST = ROOT / "posed.json"

# The release the server's test and dev worlds are sent. Pose ids are append-only, so it is
# always a superset of the live (`resourcepack`) release's poses. Public: no token needed.
POSES_URL = "https://github.com/Dablakbandit/minescape-resourcepack/releases/download/patreon/poses.json"
POSES_ENV = "POSES_JSON"
USER_AGENT = "MineScapeSkinPosed/1.0 (+https://github.com/AshleyThew/minescape-skins)"
TIMEOUT = 30

SEPARATOR = "@"
POSES_FORMAT = 2
MARKER_VERSION = 2
TAG = (80, 79, 83)
KINDS = {"wide": 0, "slim": 1}
MAX_POSE_ID = 63
# What the shader reads as "opaque": alpha >= 0.996, i.e. 254 or 255.
TAG_ALPHA = 254

POSE_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# Rows in the PR comment before it is truncated - GitHub caps comment length.
MAX_REPORTED = 40


class PosesUnavailable(Exception):
    """The pack's poses.json could not be fetched or is not a file this can stamp from."""


class StampError(Exception):
    """A base skin that cannot be stamped."""


def posed_name(base, pose):
    """How the server looks a posed skin up in the manifest: BOB + seated -> BOB@SEATED."""
    return base + SEPARATOR + pose.upper()


def is_posed(name):
    return SEPARATOR in name


# --------------------------------------------------------------------- the pack's poses.json

class Poses:
    """The pack's poses: name -> id, and the marker it reads."""

    def __init__(self, ids, tag=TAG, kinds=None, source=None):
        self.ids = dict(ids)
        self.tag = tuple(tag)
        self.kinds = dict(kinds or KINDS)
        self.source = source

    def __contains__(self, pose):
        return pose in self.ids

    def __repr__(self):
        return "Poses(" + str(self.source) + ", " + str(self.ids) + ")"


def parse_poses(text, source=None):
    """A poses.json document -> Poses. Raises PosesUnavailable for anything this cannot stamp from."""
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise PosesUnavailable("poses.json is not valid JSON: " + str(e))
    if not isinstance(doc, dict):
        raise PosesUnavailable("poses.json is not an object")
    if doc.get("format") != POSES_FORMAT:
        raise PosesUnavailable("poses.json is format " + str(doc.get("format")) + ", this reads format "
                               + str(POSES_FORMAT))
    marker = doc.get("marker") or {}
    if marker.get("version") != MARKER_VERSION:
        raise PosesUnavailable("poses.json marker version " + str(marker.get("version")) + ", this stamps version "
                               + str(MARKER_VERSION))
    tag = marker.get("tag", list(TAG))
    if not (isinstance(tag, list) and len(tag) == 3 and all(isinstance(v, int) and 0 <= v <= 255 for v in tag)):
        raise PosesUnavailable("poses.json marker tag " + str(tag) + " is not three bytes")
    kinds = marker.get("kinds", KINDS)
    if not isinstance(kinds, dict) or set(kinds) != set(KINDS) \
            or not all(isinstance(v, int) and 0 <= v <= 255 for v in kinds.values()):
        raise PosesUnavailable("poses.json marker kinds " + str(kinds) + " must give wide and slim a byte each")

    ids = {}
    seen = {}
    for p in doc.get("poses") or []:
        name = p.get("name") if isinstance(p, dict) else None
        pid = p.get("id") if isinstance(p, dict) else None
        if not isinstance(name, str) or not POSE_RE.match(name.lower()):
            raise PosesUnavailable("poses.json has a pose with a bad name: " + str(p))
        if not isinstance(pid, int) or not 0 <= pid <= MAX_POSE_ID:
            raise PosesUnavailable("poses.json pose " + name + " has id " + str(pid) + ", not 0-" + str(MAX_POSE_ID))
        name = name.lower()
        if name in ids:
            raise PosesUnavailable("poses.json names pose " + name + " twice")
        if pid in seen:
            raise PosesUnavailable("poses.json gives id " + str(pid) + " to both " + seen[pid] + " and " + name)
        ids[name] = pid
        seen[pid] = name
    if not ids:
        raise PosesUnavailable("poses.json lists no poses")
    return Poses(ids, tag, kinds, source)


def load_poses(where=None):
    """
    The pack's poses from a local path or a URL: `where`, else $POSES_JSON, else the pack's
    release. A URL is checked against the .sha1 published beside it, as the server does.
    Raises PosesUnavailable when there is none (the pack has not released one yet) or it is unusable.
    """
    where = str(where or os.getenv(POSES_ENV) or POSES_URL)
    if not where.startswith(("http://", "https://")):
        path = Path(where)
        if not path.is_file():
            raise PosesUnavailable("no poses.json at " + where)
        return parse_poses(path.read_text(encoding="utf-8"), where)

    import requests
    headers = {"User-Agent": USER_AGENT}
    try:
        r = requests.get(where, headers=headers, timeout=TIMEOUT)
    except Exception as e:
        raise PosesUnavailable("could not fetch " + where + " (" + str(e) + ")")
    if r.status_code == 404:
        raise PosesUnavailable("the pack's release has no poses.json yet (" + where + ")")
    if not r.ok:
        raise PosesUnavailable("fetching " + where + " answered HTTP " + str(r.status_code))
    body = r.content
    try:
        s = requests.get(where + ".sha1", headers=headers, timeout=TIMEOUT)
    except Exception as e:
        raise PosesUnavailable("could not fetch " + where + ".sha1 (" + str(e) + ")")
    if s.ok:
        expected = s.text.strip().split()[0].lower() if s.text.strip() else ""
        if expected and hashlib.sha1(body).hexdigest() != expected:
            raise PosesUnavailable("poses.json does not match the SHA-1 published beside it")
    return parse_poses(body.decode("utf-8"), where)


# --------------------------------------------------------------------- stamping

def kind_of(value):
    """'wide' / 'slim' / 0 / 1 -> the kind byte."""
    if isinstance(value, str) and value in KINDS:
        return KINDS[value]
    k = int(value)
    if k not in KINDS.values():
        raise StampError("kind " + str(value) + " is neither wide (0) nor slim (1)")
    return k


def marker_pixels(pose_id, kind, tag=TAG):
    """{(x, y): (r, g, b, a)}: the two pixels a posed skin carries."""
    if not 0 <= pose_id <= MAX_POSE_ID:
        raise StampError("pose id " + str(pose_id) + " is not 0-" + str(MAX_POSE_ID))
    if not 0 <= kind <= 255:
        raise StampError("kind " + str(kind) + " is not a byte")
    return {(0, 0): tuple(tag) + (255,), (1, 0): (MARKER_VERSION, kind, pose_id, 255)}


def carries_tag(image, tag=TAG):
    """True when the skin's (0,0) already reads as a marker to the shader."""
    px = image.convert("RGBA").getpixel((0, 0))
    return tuple(px[:3]) == tuple(tag) and px[3] >= TAG_ALPHA


def stamp(image, pose_id, kind, tag=TAG):
    """
    The base skin (a PIL image) with the marker stamped in, as a new RGBA image.

    Refuses a base that is not 64x64 or already carries the tag, and checks afterwards that
    no pixel but the two marker pixels differs from the base.
    """
    base = image.convert("RGBA")
    if base.size != (64, 64):
        raise StampError("a posed skin is 64x64, not " + str(base.size[0]) + "x" + str(base.size[1]))
    if carries_tag(base, tag):
        raise StampError("the base already carries a pose marker in its top-left corner")
    out = base.copy()
    marker = marker_pixels(pose_id, kind, tag)
    for xy, colour in marker.items():
        out.putpixel(xy, colour)
    verify_stamp(base, out, marker)
    return out


def verify_stamp(base, out, marker):
    a, b = base.tobytes(), out.tobytes()
    if len(a) != len(b):
        raise StampError("stamping changed the image size")
    skip = {(y * 64 + x) * 4 for (x, y) in marker}
    for i in range(0, len(a), 4):
        if i in skip:
            continue
        if a[i:i + 4] != b[i:i + 4]:
            raise StampError("stamping changed pixel " + str((i // 4) % 64) + "," + str((i // 4) // 64))
    for (x, y), colour in marker.items():
        if out.getpixel((x, y)) != colour:
            raise StampError("marker pixel " + str((x, y)) + " did not take")


def encode(image):
    """PNG bytes, the same for the same pixels: no metadata, fixed compression."""
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=False, compress_level=9)
    return buf.getvalue()


def stamp_file(src, pose_id, kind, tag=TAG):
    """The stamped PNG's bytes for a base PNG on disk, re-read to prove the encoding kept every pixel."""
    with Image.open(src) as im:
        im.load()
        stamped = stamp(im, pose_id, kind, tag)
    data = encode(stamped)
    with Image.open(io.BytesIO(data)) as back:
        if back.convert("RGBA").tobytes() != stamped.tobytes():
            raise StampError("the encoded PNG does not decode to the stamped pixels")
    return data


# --------------------------------------------------------------------- posed.json

class Pair:
    """One listed (base, pose): the manifest entry BASE@POSE."""

    def __init__(self, base, pose, skin):
        self.base = base
        self.pose = pose
        self.skin = skin          # the base's SkinFile
        self.name = posed_name(base, pose)

    @property
    def slim(self):
        return self.skin.slim

    @property
    def variant(self):
        return self.skin.variant

    @property
    def kind_name(self):
        return "slim" if self.skin.slim else "wide"

    def __repr__(self):
        return "Pair(" + self.name + ")"


def _no_duplicate_keys(pairs):
    seen = collections.OrderedDict()
    dupes = []
    for k, v in pairs:
        if k in seen:
            dupes.append(k)
        seen[k] = v
    if dupes:
        seen["\0duplicates"] = dupes
    return seen


def load_list(path=None):
    """(raw mapping base -> [pose strings], errors). A missing file is an empty list."""
    path = Path(path or LIST)
    rel = path.name
    if not path.exists():
        return {}, []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_duplicate_keys)
    except ValueError as e:
        return {}, [(rel, "is not valid JSON: " + str(e))]
    errors = []
    for container in (doc, doc.get("skins") if isinstance(doc, dict) else None):
        if isinstance(container, dict):
            for k in container.pop("\0duplicates", []):
                errors.append((rel, "'" + k + "' is listed more than once - merge its poses into one entry"))
    skins = doc.get("skins", doc) if isinstance(doc, dict) else None
    if not isinstance(skins, dict):
        return {}, errors + [(rel, 'must be an object of skin name -> list of pose names, '
                                    'optionally wrapped in a "skins" key')]
    return dict(skins), errors


def check(raw, files, poses=None):
    """
    Validates the list against the skins on disk and, when it is known, the pack's poses.

    Returns (pairs, errors, warnings). `pairs` is every well-formed pair; with `poses` given,
    only those whose pose the pack has.
    """
    rel = LIST.name
    errors, warnings, pairs = [], [], []
    taken = set(files)
    slugs = {n.lower(): n for n in files}

    for base in sorted(raw):
        poses_listed = raw[base]
        if SEPARATOR in base:
            errors.append((rel, "'" + base + "' contains '" + SEPARATOR + "' - list the base skin's name, "
                                "the pose goes in its list"))
            continue
        if not NAME_RE.match(base):
            errors.append((rel, "'" + base + "' is not a skin name (UPPER_SNAKE_CASE, as its file is named)"))
            continue
        skin = files.get(base)
        if skin is None:
            errors.append((rel, "'" + base + "' has no PNG under skins/"))
            continue
        if not isinstance(poses_listed, list) or not poses_listed \
                or not all(isinstance(p, str) for p in poses_listed):
            errors.append((rel, "'" + base + "' must map to a non-empty list of pose names"))
            continue
        size = skin.size()
        if size != (64, 64):
            errors.append((rel, "'" + base + "' is " + ("not a PNG" if size is None else
                                str(size[0]) + "x" + str(size[1])) + " - a posed skin needs a 64x64 base"))
            continue
        try:
            with Image.open(skin.path) as im:
                tagged = carries_tag(im, poses.tag if poses else TAG)
        except Exception as e:
            errors.append((skin.relpath, "could not be read: " + str(e)))
            continue
        if tagged:
            errors.append((skin.relpath, "already carries a pose marker in pixel (0,0) - a base skin must be unposed"))
            continue

        seen = set()
        for p in poses_listed:
            pose = p.strip().lower()
            if not POSE_RE.match(pose):
                errors.append((rel, "'" + base + "': '" + p + "' is not a pose name (lower_snake_case)"))
                continue
            if pose in seen:
                errors.append((rel, "'" + base + "' lists pose '" + pose + "' twice"))
                continue
            seen.add(pose)
            pair = Pair(base, pose, skin)
            if pair.name in taken:
                errors.append((rel, "'" + pair.name + "' is already a skin name"))
                continue
            # minescape-content turns manifest names into ids by lower-casing and replacing
            # anything outside [a-z0-9_] with '_', so BOB@SEATED and a real BOB_SEATED collide there.
            twin = slugs.get(re.sub(r"[^a-z0-9_]", "_", pair.name.lower()))
            if twin:
                warnings.append((rel, "'" + pair.name + "' and the skin '" + twin + "' share the id '"
                                      + twin.lower() + "' in tools that slug skin names"))
            if poses is not None and pose not in poses:
                errors.append((rel, "'" + base + "': the pack has no pose '" + pose + "' (it has: "
                                    + ", ".join(sorted(poses.ids)) + ")"))
                continue
            taken.add(pair.name)
            pairs.append(pair)

    return pairs, errors, warnings


def current_files(skins_dir=None):
    return {f.name: f for f in iter_skins(skins_dir or SKINS) if f.path.suffix == ".png"}


# --------------------------------------------------------------------- report

def markdown_report(pairs, errors, warnings, poses_problem):
    lines = []
    if errors:
        lines += ["### Posed skins: posed.json has problems", "",
                  "| Where | Problem |", "| --- | --- |"]
        for where, message in errors[:MAX_REPORTED]:
            lines.append("| `" + where + "` | " + message.replace("|", "\\|") + " |")
        if len(errors) > MAX_REPORTED:
            lines += ["", "...and " + str(len(errors) - MAX_REPORTED) + " more. Run `python tools/posed.py --check`."]
    else:
        lines += ["### Posed skins checked", "", str(len(pairs)) + " posed skin(s) listed in `posed.json`."]
    if poses_problem:
        lines += ["", "> **Warning:** the pose names could not be checked: " + poses_problem
                  + ". Merging publishes no new posed skins until the pack's `poses.json` is available."]
    for where, message in warnings:
        lines += ["", "> Note: " + message]
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(description="Check posed.json, or stamp one posed skin.")
    ap.add_argument("--check", action="store_true", help="check posed.json against skins/ and the pack's poses")
    ap.add_argument("--poses", help="poses.json path or URL (default $" + POSES_ENV + ", else the pack's release)")
    ap.add_argument("--require-poses", action="store_true",
                    help="fail when poses.json cannot be had, instead of warning")
    ap.add_argument("--markdown", type=Path, help="write a PR-comment report to this path")
    ap.add_argument("--stamp", nargs=2, metavar=("IN", "OUT"), help="stamp one base PNG")
    ap.add_argument("--id", type=int, help="--stamp: the pose id")
    ap.add_argument("--pose", help="--stamp: the pose name, looked up in poses.json")
    ap.add_argument("--kind", default="wide", help="--stamp: wide/slim or 0/1 (default wide)")
    args = ap.parse_args(argv)

    if args.stamp:
        src, dst = args.stamp
        try:
            if args.id is not None:
                pose_id, tag = args.id, TAG
            elif args.pose:
                poses = load_poses(args.poses)
                if args.pose.lower() not in poses:
                    print("the pack has no pose '" + args.pose + "'", file=sys.stderr)
                    return 1
                pose_id, tag = poses.ids[args.pose.lower()], poses.tag
            else:
                print("--stamp needs --id or --pose", file=sys.stderr)
                return 2
            data = stamp_file(src, pose_id, kind_of(args.kind), tag)
        except (StampError, PosesUnavailable) as e:
            print("ERROR " + src + ": " + str(e), file=sys.stderr)
            return 1
        Path(dst).write_bytes(data)
        print(dst + ": pose id " + str(pose_id) + ", kind " + str(kind_of(args.kind)))
        return 0

    if not args.check:
        ap.print_help()
        return 2

    raw, errors = load_list()
    poses, problem = None, None
    if raw:
        try:
            poses = load_poses(args.poses)
        except PosesUnavailable as e:
            problem = str(e)
    pairs, check_errors, warnings = check(raw, current_files(), poses)
    errors += check_errors

    if args.markdown and (raw or errors):
        args.markdown.write_text(markdown_report(pairs, errors, warnings, problem), encoding="utf-8")

    for where, message in errors:
        print("ERROR " + where + ": " + message, file=sys.stderr)
    for where, message in warnings:
        print("warning " + where + ": " + message)
    if problem:
        print("warning: pose names not checked - " + problem)
        print("         merging publishes no new posed skins until the pack's poses.json is available")
    if errors:
        return 1
    if problem and args.require_poses:
        return 1
    print("ok - " + str(len(pairs)) + " posed skin(s) listed"
          + ("" if poses is None else " (poses from " + str(poses.source) + ")"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
