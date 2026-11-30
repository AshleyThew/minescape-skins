"""
Rebuilds the skin manifest from the PNGs under skins/.

A skin is only sent to MineSkin when its PNG content actually changed - the image_sha256
recorded in the previous manifest is compared against the file on disk. Everything
unchanged is copied through byte-for-byte, so signatures that have worked for years are
never regenerated. Moving a skin between region folders is therefore free.

A changed skin does not always need an upload either: if pending/ carries a texture Mojang
has already signed for that exact image (see tools/pending.py), it is adopted as it is.

The manifest is not kept in git: main takes pull requests only and CI cannot commit to it,
so the published release is the store. --baseline points at the previous manifest (the
release asset) and --output at where to write the new one.

Posed skins (see tools/posed.py) are built here too: each pair listed in posed.json is
stamped from its base PNG and uploaded as its own entry, BASE@POSE, through the same quota
and retries. A pair is re-uploaded only when its base image, its model or its pose id
changes. The pose ids come from the resource pack's poses.json (--poses); without one no
posed skin is uploaded and the ones already published are kept as they are.

    python tools/build_manifest.py --check --baseline previous.json
    python tools/build_manifest.py --verify --baseline previous.json
    python tools/build_manifest.py --upload --baseline previous.json --output manifest.json
"""

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pending as pending_textures
import posed as posed_skins
import upload as mineskin
import validate as validator
from skinfile import iter_skins

ROOT = Path(__file__).resolve().parent.parent
SKINS = ROOT / "skins"
POSED_LIST = ROOT / "posed.json"

# Replacing an existing skin throws away a texture and signature that were working, so a
# push that rewrites a big slice of the set is almost always a mistake and stops here.
#
# Adding new skins is not capped: a new name has no signature to destroy, and the repo is
# still being filled in batches of a hundred or more.
MAX_REPLACEMENTS = 50

# Exit code meaning "this went fine, there is just more to do". The workflow publishes
# what was produced and lets the next scheduled run continue, rather than going red.
PARTIAL = 75


def load_manifest(path):
    """The previous manifest's skins, or {} when there is none yet (the very first run)."""
    if path is None or not Path(path).exists():
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8")).get("skins", {})


def texture_url(texture):
    payload = json.loads(base64.b64decode(texture))
    return payload["textures"]["SKIN"]["url"].replace("http://", "https://", 1)


def git_commit():
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(ROOT), text=True).strip()
    except Exception:
        return None


def current_skins():
    """name -> SkinFile for every PNG under skins/. Validation has already rejected duplicates."""
    return {f.name: f for f in iter_skins(SKINS) if f.path.suffix == ".png"}


def adopt(changed, files):
    """
    Pre-signed textures from pending/ for the skins that changed, checked against Mojang.

    A contributor who already had these signed by Mojang gets them copied into the manifest
    as they are - no MineSkin upload, no quota, and the texture they already tested is the
    texture the server serves. Anything that fails a check is simply left out and uploaded
    the normal way, so a stale or mistyped entry slows a release down but cannot corrupt it.
    """
    entries, errors = pending_textures.load()
    entries = {name: e for name, e in entries.items() if name in changed}
    if not entries and not errors:
        return {}

    try:
        accepted, verify_errors = pending_textures.verify(entries, files)
    except pending_textures.PendingError as e:
        # Mojang unreachable is not a reason to fail a release - it just means these skins
        # go through MineSkin like any other.
        print("could not check pending textures against Mojang (" + str(e) + ") - uploading instead")
        return {}

    for source, message in errors + verify_errors:
        print("  pending rejected: " + source + ": " + message)
    if accepted:
        print("adopting " + str(len(accepted)) + " Mojang-signed texture(s) from pending/ - no upload needed")
    return accepted


def plan(files, previous, force_all):
    """Returns (changed, removed). A region move or a slim flip counts as changed only if it changes the image or the model."""
    changed = []
    for name, f in sorted(files.items()):
        if force_all:
            changed.append(name)
            continue
        entry = previous.get(name)
        if not entry:
            changed.append(name)
        elif entry.get("image_sha256") != hashlib.sha256(f.read()).hexdigest():
            changed.append(name)
        elif bool(entry.get("slim")) != f.slim:
            # The model is baked into the signed texture, so switching Steve/Alex needs a
            # fresh upload even though the image bytes are identical.
            changed.append(name)
    # Posed entries are planned by plan_posed - they have no file of their own.
    removed = sorted(n for n in set(previous) - set(files) if not posed_skins.is_posed(n))
    return changed, removed


class PosedPlan:
    """What happens to each posed pair this run."""

    def __init__(self):
        self.pairs = {}        # name -> Pair, every well-formed listed pair
        self.wanted = {}       # name -> the "posed" record its manifest entry should carry
        self.changed = []      # names to stamp and upload
        self.kept = []         # names whose previous entry is kept although it may be stale
        self.removed = []      # names in the previous manifest no longer listed
        self.carry = []        # previous entries copied through untouched (posed.json unreadable)
        self.errors = []       # (where, message) - reported, and fail the run
        self.notes = []        # messages that explain a skip
        self.poses = None
        self.problem = None    # why poses.json is unavailable, if it is


def posed_record(pair, pose_id, base_sha):
    return {
        "base": pair.base,
        "pose": pair.pose,
        "id": pose_id,
        "kind": posed_skins.KINDS[pair.kind_name],
        "marker": posed_skins.MARKER_VERSION,
        "base_sha256": base_sha,
    }


def plan_posed(files, previous, force_all, poses_source=None, list_path=None, allow_id_change=False):
    """
    Which posed pairs to upload, keep or drop.

    A pair is uploaded when it is new, or its base image, its model (kind) or the marker it
    would carry changed. A pose whose id differs from the one recorded is reported, never
    silently re-stamped: ids are append-only in the pack, so it means the pack broke that,
    and the published skin is kept until someone decides (--allow-pose-id-change).
    """
    p = PosedPlan()
    raw, list_errors = posed_skins.load_list(list_path or POSED_LIST)
    p.errors += list_errors
    listed, errors, _ = posed_skins.check(raw, files, None)
    p.errors += errors
    p.pairs = {pair.name: pair for pair in listed}

    previous_posed = {n for n in previous if posed_skins.is_posed(n)}
    if list_errors and not raw:
        # posed.json exists but cannot be read at all: a broken file must not read as "no
        # posed skins" and wipe every published one. Keep them all, as they are.
        p.carry = sorted(previous_posed)
        p.notes.append("posed.json could not be read - every published posed skin is kept as it is")
        return p
    p.removed = sorted(previous_posed - set(p.pairs))

    if p.pairs:
        try:
            p.poses = posed_skins.load_poses(poses_source)
        except posed_skins.PosesUnavailable as e:
            p.problem = str(e)

    for name, pair in sorted(p.pairs.items()):
        prev = previous.get(name)
        if p.poses is None:
            if prev:
                p.kept.append(name)
            p.notes.append(name + ": waiting for the pack's poses.json"
                           + (" - the published one is kept" if prev else " - not published yet"))
            continue
        if pair.pose not in p.poses:
            p.errors.append((POSED_LIST.name, "'" + pair.base + "': the pack has no pose '" + pair.pose + "'"
                             + (" - the published " + name + " is kept" if prev else "")))
            if prev:
                p.kept.append(name)
            continue

        pose_id = p.poses.ids[pair.pose]
        base_sha = hashlib.sha256(pair.skin.read()).hexdigest()
        want = posed_record(pair, pose_id, base_sha)
        p.wanted[name] = want
        recorded = (prev or {}).get("posed") or {}

        if prev and recorded.get("pose") == pair.pose and "id" in recorded and recorded["id"] != pose_id:
            message = ("'" + name + "' was stamped with pose id " + str(recorded["id"]) + " but the pack now gives '"
                       + pair.pose + "' id " + str(pose_id) + " - pose ids are meant to be append-only")
            if allow_id_change:
                p.notes.append(message + "; re-stamping (--allow-pose-id-change)")
                p.changed.append(name)
            else:
                p.errors.append((POSED_LIST.name, message + "; the published skin is kept. Fix the pack, or "
                                 "re-run with --allow-pose-id-change"))
                p.kept.append(name)
            continue

        if force_all or not prev or any(recorded.get(k) != want[k] for k in ("base_sha256", "id", "kind", "marker")):
            p.changed.append(name)
    return p


def main(argv=None):
    ap = argparse.ArgumentParser()
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="report changes, upload nothing")
    group.add_argument("--verify", action="store_true", help="like --check, but fail if anything is out of sync")
    group.add_argument("--upload", action="store_true", help="upload changed skins and rewrite the manifest")
    ap.add_argument("--force-all", action="store_true", help="re-upload every skin (rarely correct)")
    ap.add_argument("--allow-replacements", action="store_true",
                    help="lift the replacement cap for a batch that really does redraw that many skins")
    ap.add_argument("--baseline", type=Path, help="previous manifest to diff against (the release asset)")
    ap.add_argument("--output", type=Path, help="where to write the new manifest (--upload only)")
    ap.add_argument("--max-uploads", type=int, help="stop after this many uploads, leaving the rest for the next run")
    ap.add_argument("--retry-file", type=Path, help="write the seconds to wait here when the quota stops the run")
    ap.add_argument("--poses", help="the pack's poses.json, a path or URL (default $" + posed_skins.POSES_ENV
                                    + ", else the pack's release)")
    ap.add_argument("--allow-pose-id-change", action="store_true",
                    help="re-stamp posed skins whose pose id changed in the pack (ids should never change)")
    args = ap.parse_args(argv)

    errors = validator.validate(SKINS)
    if errors:
        for relpath, message in errors:
            print("ERROR " + relpath + ": " + message, file=sys.stderr)
        return 1

    files = current_skins()
    previous = load_manifest(args.baseline)
    if args.baseline and not Path(args.baseline).exists():
        print("no baseline manifest at " + str(args.baseline) + " - treating every skin as new")
    changed, removed = plan(files, previous, args.force_all)
    posed = plan_posed(files, previous, args.force_all, args.poses, POSED_LIST, args.allow_pose_id_change)

    added = [n for n in changed if n not in previous]
    replaced = [n for n in changed if n in previous]

    # Named only, not verified: --check runs on pull requests, where tools/pending.py has
    # already checked these against Mojang and reported them. This is just so the preview
    # says what merging would actually spend quota on.
    supplied = {n for n in pending_textures.load()[0] if n in changed}

    real_previous = sum(1 for n in previous if not posed_skins.is_posed(n))
    print(str(len(files)) + " skins on disk, " + str(real_previous) + " in the manifest")
    print(str(len(added)) + " new, " + str(len(replaced)) + " replaced, " + str(len(removed)) + " removed")
    if supplied:
        print(str(len(supplied)) + " of those come pre-signed in pending/ and cost no upload")
    for name in changed:
        print("  + " + name + "  (" + files[name].relpath + ")"
              + ("  [pending texture]" if name in supplied else ""))
    for name in removed:
        print("  - " + name + "  (REMOVED - any NPC still using this name falls back to the default skin)")

    posed_added = [n for n in posed.changed if n not in previous]
    posed_replaced = [n for n in posed.changed if n in previous]
    if posed.pairs or posed.removed or posed.errors:
        print("")
        print(str(len(posed.pairs)) + " posed skins listed, "
              + str(sum(1 for n in previous if posed_skins.is_posed(n))) + " in the manifest")
        print(str(len(posed_added)) + " new, " + str(len(posed_replaced)) + " replaced, "
              + str(len(posed.removed)) + " removed")
        for name in posed.changed:
            pair = posed.pairs[name]
            print("  + " + name + "  (" + pair.skin.relpath + " stamped " + pair.pose + " id "
                  + str(posed.wanted[name]["id"]) + ", " + pair.kind_name + ")")
        for name in posed.removed:
            print("  - " + name + "  (REMOVED - no longer listed in posed.json, or its base is gone)")
        if posed.problem:
            print("  poses.json unavailable: " + posed.problem)
            print("  no posed skin is uploaded until it is; published ones are kept as they are")
        for note in posed.notes:
            print("  note: " + note)
        for where, message in posed.errors:
            print("ERROR " + where + ": " + message, file=sys.stderr)

    print("")
    print("merging would upload " + str(len(changed) - len(supplied) + len(posed.changed)) + " image(s) ("
          + str(len(changed) - len(supplied)) + " skins, " + str(len(posed.changed)) + " posed)")

    if args.check:
        return 0

    if args.verify:
        if changed or removed or posed.changed or posed.removed or posed.errors:
            print("")
            print("the published manifest does not match skins/ and posed.json - merge to main to rebuild it.",
                  file=sys.stderr)
            return 1
        if posed.problem and posed.pairs:
            print("")
            print("posed skins could not be checked: " + posed.problem, file=sys.stderr)
            return 1
        print("")
        print("the published manifest matches skins/")
        return 0

    adopted = adopt(changed, files) if changed else {}
    uploads = [n for n in changed if n not in adopted]

    # The cap exists because a mistaken bulk push throws away textures and signatures that
    # were working. A pending entry is not that: Mojang has already signed it against the
    # exact PNG in this repo, one deliberate entry per skin, so those are not counted.
    replaced_uploads = [n for n in uploads if n in previous] + posed_replaced
    if len(replaced_uploads) > MAX_REPLACEMENTS and not (args.force_all or args.allow_replacements):
        print("")
        print("refusing to replace " + str(len(replaced_uploads)) + " existing skins in one run (limit "
              + str(MAX_REPLACEMENTS) + ").", file=sys.stderr)
        print("each one discards a working texture and signature. If this really is intended, re-run "
              "the release with allow_replacements (--allow-replacements), or supply the textures in "
              "pending/.", file=sys.stderr)
        return 1

    total_uploads = len(uploads) + len(posed.changed)
    client = mineskin.Client() if total_uploads else None
    budget = 0
    if client:
        print("key limits: " + str(client.grants))
        # 100 uploads an hour means a large batch cannot finish in one run. Do what the
        # quota allows, publish that, and let the next run continue from it - the
        # manifest we publish is the baseline it will diff against.
        budget = args.max_uploads if args.max_uploads is not None else client.per_hour
        print("uploading at most " + str(budget) + " skin(s) this run")

    skins = {}
    state = {"done": 0, "stopped": None}
    failures = []
    deferred = []

    def upload_one(name, path, variant):
        """(texture, signature) or None when it was deferred or failed; records which."""
        if state["stopped"] is not None or state["done"] >= budget:
            deferred.append(name)
            return None
        try:
            print("uploading " + name + " (" + variant + ")... ["
                  + str(state["done"] + 1) + "/" + str(min(total_uploads, budget)) + "]")
            # MineSkin's name is only a label; keep it to plain characters.
            label = re.sub(r"[^A-Za-z0-9_-]", "-", name)[:20]
            result = client.upload(path, label, variant)
            state["done"] += 1
            return result
        except mineskin.QuotaExhausted as e:
            # Everything uploaded so far is still good; stop here and keep it.
            state["stopped"] = e
            print("  " + str(e))
            deferred.append(name)
            if args.retry_file:
                # Lets the caller wait exactly as long as the API asked, rather than
                # guessing at an hour.
                args.retry_file.write_text(str(int(e.retry_after)), encoding="utf-8")
        except mineskin.UploadError as e:
            failures.append((name, str(e)))
            print("  FAILED " + name + ": " + str(e))
        return None

    for name, f in sorted(files.items()):
        digest = hashlib.sha256(f.read()).hexdigest()
        entry = None

        if name in adopted:
            entry = {
                "texture": adopted[name]["texture"],
                "signature": adopted[name]["signature"],
                "image_sha256": digest,
                "texture_url": adopted[name]["texture_url"],
            }
            if previous.get(name, {}).get("display"):
                entry["display"] = previous[name]["display"]
        elif name in changed:
            result = upload_one(name, f.path, f.variant)
            if result:
                value, signature = result
                entry = {
                    "texture": value,
                    "signature": signature,
                    "image_sha256": digest,
                    "texture_url": texture_url(value),
                }
                # A display override is content, not upload output - never lose it.
                if previous.get(name, {}).get("display"):
                    entry["display"] = previous[name]["display"]

        if entry is None:
            if name not in previous:
                # Never uploaded, so there is nothing to publish for it yet. It stays out
                # of the manifest and the next run picks it up.
                continue
            # Keep the previous texture rather than dropping the skin entirely.
            entry = dict(previous[name])

        entry["region"] = f.region
        if f.slim:
            entry["slim"] = True
        else:
            entry.pop("slim", None)
        skins[name] = entry

    # Posed skins after the plain ones, so a quota window spends itself on skins NPCs stand
    # in before the poses of those skins.
    with tempfile.TemporaryDirectory(prefix="posed-") as scratch:
        for name, pair in sorted(posed.pairs.items()):
            entry = None
            if name in posed.changed:
                want = posed.wanted[name]
                try:
                    data = posed_skins.stamp_file(pair.skin.path, want["id"], want["kind"], posed.poses.tag)
                except posed_skins.StampError as e:
                    failures.append((name, str(e)))
                    print("  FAILED " + name + ": " + str(e))
                    data = None
                if data is not None:
                    path = Path(scratch) / (re.sub(r"[^A-Za-z0-9_]", "_", name) + ".png")
                    path.write_bytes(data)
                    result = upload_one(name, path, pair.variant)
                    if result:
                        value, signature = result
                        entry = {
                            "texture": value,
                            "signature": signature,
                            "image_sha256": hashlib.sha256(data).hexdigest(),
                            "texture_url": texture_url(value),
                            "posed": want,
                        }
                        if pair.slim:
                            entry["slim"] = True
            if entry is None:
                if name not in previous:
                    continue
                entry = dict(previous[name])
            # The region follows the base for free; the model is the texture's, so it only
            # changes with an upload.
            entry["region"] = pair.skin.region
            skins[name] = entry
    for name in posed.carry:
        skins[name] = previous[name]

    skins = dict(sorted(skins.items()))

    outstanding = sorted(set(deferred) | {n for n, _ in failures})
    failed = bool(failures) or bool(posed.errors)

    print("")
    print("uploaded " + str(state["done"]) + " skin(s) this run"
          + (", adopted " + str(len(adopted)) + " pre-signed" if adopted else ""))
    if outstanding:
        print(str(len(outstanding)) + " still to do: " + ", ".join(outstanding[:10])
              + (" ..." if len(outstanding) > 10 else ""))
    if posed.problem and posed.pairs:
        print("posed skins skipped: " + posed.problem)

    # Writing an identical manifest with a fresh `generated` stamp would change its
    # SHA-256, which defeats the server's "same digest, nothing to download" shortcut.
    if skins == previous:
        print("nothing changed - no new manifest written")
        return 1 if failed else (PARTIAL if outstanding else 0)

    doc = {
        "version": 1,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "commit": git_commit(),
        "count": len(skins),
        "skins": skins,
    }
    out = args.output or (ROOT / "manifest.json")
    out.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("wrote " + str(out) + " with " + str(len(skins)) + " skins")

    return 1 if failed else (PARTIAL if outstanding else 0)


if __name__ == "__main__":
    sys.exit(main())
