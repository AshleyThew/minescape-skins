"""
End to end: build_manifest --check / --upload over a small skin tree, against a fake MineSkin
on localhost. The real API is never contacted: upload.BASE_URL is pointed at the stub and the
key is a dummy string.

    python -m unittest discover tests
"""

import contextlib
import io
import json
import os
import unittest
from unittest import mock

from PIL import Image

from helpers import POSES, FakeMineSkin, SkinTree, skin_png  # noqa: E402
import build_manifest
import pending
import upload


class ReleaseTest(unittest.TestCase):

    def setUp(self):
        self.fake = FakeMineSkin(quota=100)
        self.tree = SkinTree()
        self.tree.add("misthalin/BOB.png", seed="bob")
        self.tree.add("kandarin/ALICE.slim.png", seed="alice")
        self.tree.add("multi/MAN.png", seed="man")
        self.tree.posed({"BOB": ["seated", "kneeling"], "ALICE": ["seated"]})
        self.manifest = self.tree.root / "manifest.json"
        self.baseline = self.tree.root / "baseline.json"
        self.retry = self.tree.root / "retry_after.txt"
        self.poses = POSES

        self.assertTrue(self.fake.url.startswith("http://127.0.0.1:"))
        patches = [
            mock.patch.object(upload, "BASE_URL", self.fake.url),
            # Pacing is upload.py's own business; the stub does not need it.
            mock.patch.object(upload.Client, "_wait_turn", lambda self: None),
            mock.patch.object(upload.time, "sleep", lambda s: None),
            mock.patch.object(build_manifest, "SKINS", self.tree.skins),
            mock.patch.object(build_manifest, "POSED_LIST", self.tree.list),
            mock.patch.object(build_manifest, "ROOT", self.tree.root),
            mock.patch.object(build_manifest, "git_commit", lambda: "test"),
            mock.patch.object(pending, "load", lambda *a, **k: ({}, [])),
            mock.patch.dict(os.environ, {"MINESKIN_API_KEY": "stub-not-a-real-key", "API_KEY": "",
                                         "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.fake.stop)
        self.addCleanup(self.tree.cleanup)

    # ------------------------------------------------------------------ helpers

    def run_manifest(self, *extra, baseline=True, poses=None):
        """Runs one pass. Returns (exit code, stdout+stderr, names uploaded this pass)."""
        before = len(self.fake.uploads)
        if self.manifest.exists():
            self.manifest.replace(self.baseline)
        if self.retry.exists():
            self.retry.unlink()
        args = list(extra)
        if baseline and self.baseline.exists():
            args += ["--baseline", str(self.baseline)]
        args += ["--poses", str(poses or self.poses), "--output", str(self.manifest), "--retry-file", str(self.retry)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = build_manifest.main(args)
        if not self.manifest.exists() and self.baseline.exists():
            # Nothing written: the baseline stays the published manifest.
            self.baseline.replace(self.manifest)
        return code, out.getvalue(), [u["name"] for u in self.fake.uploads[before:]]

    def skins(self):
        return json.loads(self.manifest.read_text(encoding="utf-8"))["skins"]

    def release(self):
        code, out, names = self.run_manifest("--upload")
        self.assertEqual(code, 0, out)
        return names, out

    # ------------------------------------------------------------------ cases

    def test_first_release_and_manifest_shape(self):
        names, _ = self.release()
        self.assertEqual(sorted(names), ["ALICE", "ALICE-SEATED", "BOB", "BOB-KNEELING", "BOB-SEATED", "MAN"])
        skins = self.skins()
        self.assertEqual(sorted(skins), ["ALICE", "ALICE@SEATED", "BOB", "BOB@KNEELING", "BOB@SEATED", "MAN"])

        alice = skins["ALICE@SEATED"]
        self.assertEqual(alice["posed"], {"base": "ALICE", "pose": "seated", "id": 0, "kind": 1, "marker": 2,
                                          "base_sha256": skins["ALICE"]["image_sha256"]})
        self.assertTrue(alice["slim"])
        self.assertEqual(alice["region"], "kandarin")
        self.assertTrue(alice["texture"] and alice["signature"] and alice["texture_url"].startswith("https://"))
        self.assertNotIn("slim", skins["BOB@SEATED"])
        self.assertEqual(skins["BOB@KNEELING"]["posed"]["id"], 1)

        # What MineSkin received: the slim model for the slim base, the marker in the corner.
        sent = {u["name"]: u for u in self.fake.uploads}
        self.assertEqual(sent["ALICE-SEATED"]["variant"], "slim")
        self.assertEqual(sent["BOB-KNEELING"]["variant"], "classic")
        img = Image.open(io.BytesIO(sent["ALICE-SEATED"]["image"])).convert("RGBA")
        self.assertEqual((img.getpixel((0, 0)), img.getpixel((1, 0))), ((80, 79, 83, 255), (2, 1, 0, 255)))
        img = Image.open(io.BytesIO(sent["BOB-KNEELING"]["image"])).convert("RGBA")
        self.assertEqual(img.getpixel((1, 0)), (2, 0, 1, 255))
        import hashlib
        self.assertEqual(skins["BOB@KNEELING"]["image_sha256"], hashlib.sha256(sent["BOB-KNEELING"]["image"]).hexdigest())

    def test_unchanged_uploads_nothing(self):
        self.release()
        code, out, names = self.run_manifest("--upload")
        self.assertEqual((code, names), (0, []), out)
        self.assertIn("nothing changed", out)

    def test_changed_base_reuploads_its_poses_only(self):
        self.release()
        self.tree.add("misthalin/BOB.png", seed="bob-v2")
        names, _ = self.release()
        self.assertEqual(sorted(names), ["BOB", "BOB-KNEELING", "BOB-SEATED"])
        self.assertEqual(self.skins()["BOB@SEATED"]["posed"]["base_sha256"], self.skins()["BOB"]["image_sha256"])

    def test_added_pose_uploads_only_the_new_pair(self):
        self.release()
        self.tree.posed({"BOB": ["seated", "kneeling"], "ALICE": ["seated"], "MAN": ["lying"]})
        names, _ = self.release()
        self.assertEqual(names, ["MAN-LYING"])
        self.assertEqual(self.skins()["MAN@LYING"]["posed"]["id"], 2)

    def test_removed_pair_drops_its_entry(self):
        self.release()
        before = self.skins()
        self.tree.posed({"BOB": ["seated"], "ALICE": ["seated"]})
        names, out = self.release()
        self.assertEqual(names, [])
        self.assertNotIn("BOB@KNEELING", self.skins())
        self.assertIn("- BOB@KNEELING", out)
        # Everything else copied through byte-for-byte.
        for name in ("BOB@SEATED", "ALICE@SEATED", "BOB"):
            self.assertEqual(self.skins()[name], before[name])

    def test_deleted_base_drops_its_pairs(self):
        self.release()
        self.tree.remove("misthalin/BOB.png")
        self.tree.posed({"ALICE": ["seated"]})
        names, _ = self.release()
        self.assertEqual(names, [])
        self.assertEqual(sorted(self.skins()), ["ALICE", "ALICE@SEATED", "MAN"])

    def test_region_move_is_free(self):
        self.release()
        self.tree.move("misthalin/BOB.png", "asgarnia/BOB.png")
        names, _ = self.release()
        self.assertEqual(names, [])
        self.assertEqual(self.skins()["BOB@SEATED"]["region"], "asgarnia")

    def test_slim_flip_reuploads_poses_with_the_new_model(self):
        self.release()
        self.tree.move("misthalin/BOB.png", "misthalin/BOB.slim.png")
        names, _ = self.release()
        self.assertEqual(sorted(names), ["BOB", "BOB-KNEELING", "BOB-SEATED"])
        self.assertEqual(self.fake.uploads[-1]["variant"], "slim")
        self.assertEqual(self.skins()["BOB@SEATED"]["posed"]["kind"], 1)
        self.assertTrue(self.skins()["BOB@SEATED"]["slim"])

    def test_pose_id_change_is_reported_not_restamped(self):
        self.release()
        before = self.skins()
        moved = json.loads(POSES.read_text(encoding="utf-8"))
        moved["poses"] = [{"id": 7, "name": "seated"}, {"id": 1, "name": "kneeling"}, {"id": 2, "name": "lying"}]
        moved_path = self.tree.root / "moved-poses.json"
        moved_path.write_text(json.dumps(moved), encoding="utf-8")

        code, out, names = self.run_manifest("--upload", poses=moved_path)
        self.assertEqual((code, names), (1, []), out)
        self.assertIn("pose ids are meant to be append-only", out)
        self.assertEqual(self.skins()["BOB@SEATED"], before["BOB@SEATED"])

        code, out, names = self.run_manifest("--upload", "--allow-pose-id-change", poses=moved_path)
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(names), ["ALICE-SEATED", "BOB-SEATED"])
        self.assertEqual(self.skins()["BOB@SEATED"]["posed"]["id"], 7)

    def test_no_poses_json_keeps_published_and_skips_new(self):
        self.release()
        before = self.skins()
        missing = self.tree.root / "nope" / "poses.json"
        self.tree.add("misthalin/BOB.png", seed="bob-v3")
        self.tree.add("multi/NEW.png", seed="new")
        self.tree.posed({"BOB": ["seated", "kneeling"], "ALICE": ["seated"], "NEW": ["seated"]})
        code, out, names = self.run_manifest("--upload", poses=missing)
        self.assertEqual(code, 0, out)
        # Plain skins still go out; no posed skin is stamped without the pack's ids.
        self.assertEqual(sorted(names), ["BOB", "NEW"])
        skins = self.skins()
        self.assertNotIn("NEW@SEATED", skins)
        self.assertEqual(skins["BOB@SEATED"], before["BOB@SEATED"])
        self.assertIn("poses.json unavailable", out)
        # Once the pack publishes it, the next run catches up.
        names, _ = self.release()
        self.assertEqual(sorted(names), ["BOB-KNEELING", "BOB-SEATED", "NEW-SEATED"])

    def test_unknown_pose_keeps_published_entry(self):
        self.release()
        fewer = json.loads(POSES.read_text(encoding="utf-8"))
        fewer["poses"] = [{"id": 0, "name": "seated"}, {"id": 2, "name": "lying"}]
        path = self.tree.root / "fewer.json"
        path.write_text(json.dumps(fewer), encoding="utf-8")
        code, out, names = self.run_manifest("--upload", poses=path)
        self.assertEqual((code, names), (1, []), out)
        self.assertIn("BOB@KNEELING", self.skins())
        self.assertIn("the pack has no pose 'kneeling'", out)

    def test_unreadable_list_keeps_every_posed_entry(self):
        self.release()
        before = self.skins()
        self.tree.posed(None, raw="{ broken")
        code, out, names = self.run_manifest("--upload")
        self.assertEqual((code, names), (1, []), out)
        self.assertEqual(self.skins(), before)

    def test_quota_spans_windows(self):
        self.fake.quota = 4
        for i in range(6):
            self.tree.add("multi/EXTRA_" + str(i) + ".png", seed="extra" + str(i))
        self.tree.posed({"BOB": ["seated", "kneeling", "lying"], "ALICE": ["seated", "kneeling"],
                         "MAN": ["seated"]})
        # 9 plain + 6 posed = 15 uploads against 4 an hour: four release runs, one per quota
        # window, each publishing the baseline the next one diffs against.
        passes, seen = [], []
        for _ in range(6):
            code, out, names = self.run_manifest("--upload")
            passes.append((code, len(names)))
            seen += names
            if code != build_manifest.PARTIAL:
                break
            self.assertEqual(self.retry.read_text(), "3600")
            self.fake.reset_window()
        self.assertEqual(passes, [(75, 4), (75, 4), (75, 4), (0, 3)])
        self.assertEqual(len(seen), 15)
        self.assertEqual(len(set(seen)), 15, "something was uploaded twice")
        # Plain skins first, posed after.
        self.assertFalse(any("-" in n for n in seen[:9]))
        self.assertEqual(len(self.skins()), 15)

    def test_max_uploads_budget(self):
        code, out, names = self.run_manifest("--upload", "--max-uploads", "2")
        self.assertEqual((code, len(names)), (75, 2), out)
        code, out, names = self.run_manifest("--upload")
        self.assertEqual((code, len(names)), (0, 4), out)

    def test_check_previews_without_uploading(self):
        self.release()
        self.tree.add("misthalin/BOB.png", seed="bob-v4")
        self.tree.posed({"BOB": ["seated", "kneeling"], "ALICE": ["seated"], "MAN": ["seated"]})
        code, out, names = self.run_manifest("--check")
        self.assertEqual((code, names), (0, []), out)
        self.assertIn("merging would upload 4 image(s) (1 skins, 3 posed)", out)
        self.assertIn("+ MAN@SEATED", out)

        code, out, _ = self.run_manifest("--verify")
        self.assertEqual(code, 1)

    def test_verify_in_sync(self):
        self.release()
        code, out, _ = self.run_manifest("--verify")
        self.assertEqual(code, 0, out)

    def test_replacement_cap_counts_posed(self):
        self.release()
        with mock.patch.object(build_manifest, "MAX_REPLACEMENTS", 2):
            self.tree.add("misthalin/BOB.png", seed="bob-v5")
            code, out, names = self.run_manifest("--upload")
        self.assertEqual((code, names), (1, []), out)
        self.assertIn("refusing to replace 3", out)

    def test_allow_replacements_lifts_the_cap_for_posed_too(self):
        self.release()
        with mock.patch.object(build_manifest, "MAX_REPLACEMENTS", 2):
            self.tree.add("misthalin/BOB.png", seed="bob-v6")
            code, out, names = self.run_manifest("--upload", "--allow-replacements")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(names), 3, out)
        self.assertEqual(len([n for n in names if "-" in n]), 2, names)


if __name__ == "__main__":
    unittest.main()
