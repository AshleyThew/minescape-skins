"""Stamping, poses.json parsing and posed.json validation. Run: python -m unittest discover tests"""

import io
import json
import unittest

from PIL import Image

from helpers import POSES, SkinTree, skin_png  # noqa: E402  (helpers puts tools/ on the path)
import posed
import validate
from skinfile import iter_skins


def files_of(tree):
    return {f.name: f for f in iter_skins(tree.skins) if f.path.suffix == ".png"}


class StampTest(unittest.TestCase):

    def setUp(self):
        self.tree = SkinTree()

    def tearDown(self):
        self.tree.cleanup()

    def test_pixel_exact(self):
        src = self.tree.add("misthalin/BOB.png", seed=1)
        data = posed.stamp_file(src, 5, posed.KINDS["slim"])
        base = Image.open(src).convert("RGBA")
        out = Image.open(io.BytesIO(data)).convert("RGBA")
        self.assertEqual(out.size, (64, 64))
        self.assertEqual(out.getpixel((0, 0)), (80, 79, 83, 255))
        self.assertEqual(out.getpixel((1, 0)), (2, 1, 5, 255))
        changed = [(x, y) for y in range(64) for x in range(64) if base.getpixel((x, y)) != out.getpixel((x, y))]
        self.assertTrue(set(changed) <= {(0, 0), (1, 0)})

    def test_wide_kind_and_bounds(self):
        src = self.tree.add("misthalin/BOB.png", seed=2)
        out = Image.open(io.BytesIO(posed.stamp_file(src, 63, posed.kind_of("wide")))).convert("RGBA")
        self.assertEqual(out.getpixel((1, 0)), (2, 0, 63, 255))
        with self.assertRaises(posed.StampError):
            posed.stamp_file(src, 64, 0)
        with self.assertRaises(posed.StampError):
            posed.kind_of(2)
        self.assertEqual(posed.kind_of("slim"), 1)
        self.assertEqual(posed.kind_of("0"), 0)

    def test_deterministic(self):
        src = self.tree.add("misthalin/BOB.png", seed=3)
        self.assertEqual(posed.stamp_file(src, 1, 0), posed.stamp_file(src, 1, 0))

    def test_refuses_already_tagged(self):
        src = self.tree.add("misthalin/BOB.png", seed=4)
        stamped = self.tree.add("misthalin/BOBX.png", data=posed.stamp_file(src, 0, 0))
        with self.assertRaises(posed.StampError) as e:
            posed.stamp_file(stamped, 1, 0)
        self.assertIn("already carries", str(e.exception))
        # Alpha 254 still reads as opaque to the shader, so it counts as tagged...
        tagged = self.tree.add("misthalin/T.png", data=skin_png(5, corner=(80, 79, 83, 254)))
        with self.assertRaises(posed.StampError):
            posed.stamp_file(tagged, 0, 0)
        # ...253 does not, and is simply overwritten.
        almost = self.tree.add("misthalin/U.png", data=skin_png(5, corner=(80, 79, 83, 253)))
        posed.stamp_file(almost, 0, 0)

    def test_overwrites_art_in_the_corner(self):
        # 12 current skins have something in (0,0)/(1,0); no model samples it, so it is replaced.
        src = self.tree.add("multi/MAN.png", data=skin_png(6, corner=(82, 103, 82, 255)))
        out = Image.open(io.BytesIO(posed.stamp_file(src, 0, 0))).convert("RGBA")
        self.assertEqual(out.getpixel((0, 0)), (80, 79, 83, 255))

    def test_refuses_64x32(self):
        src = self.tree.add("misthalin/OLD.png", data=skin_png(7, size=(64, 32)))
        with self.assertRaises(posed.StampError):
            posed.stamp_file(src, 0, 0)

    def test_palette_base_keeps_its_pixels(self):
        im = Image.open(io.BytesIO(skin_png(8))).convert("RGB").convert("P", palette=Image.ADAPTIVE)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        src = self.tree.add("misthalin/PAL.png", data=buf.getvalue())
        out = Image.open(io.BytesIO(posed.stamp_file(src, 2, 0))).convert("RGBA")
        base = Image.open(src).convert("RGBA")
        self.assertEqual(out.tobytes()[8:], base.tobytes()[8:])

    def test_cli_stamp(self):
        src = self.tree.add("misthalin/BOB.png", seed=9)
        dst = self.tree.root / "out.png"
        self.assertEqual(posed.main(["--stamp", str(src), str(dst), "--pose", "kneeling", "--poses", str(POSES),
                                     "--kind", "slim"]), 0)
        self.assertEqual(Image.open(dst).convert("RGBA").getpixel((1, 0)), (2, 1, 1, 255))
        self.assertEqual(posed.main(["--stamp", str(dst), str(dst), "--id", "0"]), 1)


class PosesJsonTest(unittest.TestCase):

    def doc(self, **over):
        d = json.loads(POSES.read_text(encoding="utf-8"))
        d.update(over)
        return json.dumps(d)

    def test_fixture(self):
        p = posed.load_poses(POSES)
        self.assertEqual(p.ids, {"seated": 0, "kneeling": 1, "lying": 2})
        self.assertEqual(p.tag, (80, 79, 83))

    def test_rejects(self):
        bad = [
            self.doc(format=1),
            self.doc(marker={"version": 1, "tag": [80, 79, 83], "kinds": {"wide": 0, "slim": 1}}),
            self.doc(marker={"version": 2, "tag": [80, 79], "kinds": {"wide": 0, "slim": 1}}),
            self.doc(marker={"version": 2, "tag": [80, 79, 83], "kinds": {"wide": 0}}),
            self.doc(poses=[{"id": 0, "name": "a"}, {"id": 0, "name": "b"}]),
            self.doc(poses=[{"id": 0, "name": "a"}, {"id": 1, "name": "A"}]),
            self.doc(poses=[{"id": 64, "name": "a"}]),
            self.doc(poses=[]),
            "not json",
        ]
        for text in bad:
            with self.assertRaises(posed.PosesUnavailable, msg=text[:80]):
                posed.parse_poses(text)

    def test_missing_path(self):
        with self.assertRaises(posed.PosesUnavailable):
            posed.load_poses("does/not/exist/poses.json")


class ListTest(unittest.TestCase):

    def setUp(self):
        self.tree = SkinTree()
        self.tree.add("misthalin/BOB.png", seed=10)
        self.tree.add("kandarin/ALICE.slim.png", seed=11)
        self.tree.add("multi/OLD.png", data=skin_png(12, size=(64, 32)))
        self.tree.add("multi/BOB_SEATED.png", seed=13)
        self.poses = posed.load_poses(POSES)

    def tearDown(self):
        self.tree.cleanup()

    def run_check(self, mapping=None, raw=None, poses="default"):
        self.tree.posed(mapping, raw)
        doc, errors = posed.load_list(self.tree.list)
        pairs, more, warnings = posed.check(doc, files_of(self.tree), self.poses if poses == "default" else poses)
        return pairs, errors + more, warnings

    def messages(self, errors):
        return " | ".join(m for _, m in errors)

    def test_good(self):
        pairs, errors, warnings = self.run_check({"BOB": ["seated", "Kneeling"], "ALICE": ["seated"]})
        self.assertEqual(errors, [])
        self.assertEqual(sorted(p.name for p in pairs), ["ALICE@SEATED", "BOB@KNEELING", "BOB@SEATED"])
        alice = next(p for p in pairs if p.base == "ALICE")
        self.assertEqual((alice.kind_name, alice.variant), ("slim", "slim"))
        # BOB@SEATED slugs to bob_seated, which the real BOB_SEATED also does.
        self.assertTrue(any("BOB_SEATED" in m for _, m in warnings))

    def test_errors(self):
        cases = {
            "has no PNG": {"NOBODY": ["seated"]},
            "contains '@'": {"BOB@SEATED": ["seated"]},
            "not a skin name": {"bob": ["seated"]},
            "non-empty list": {"BOB": []},
            "lists pose 'seated' twice": {"BOB": ["seated", "SEATED"]},
            "not a pose name": {"BOB": ["sit-down"]},
            "needs a 64x64 base": {"OLD": ["seated"]},
            "has no pose 'dancing'": {"BOB": ["dancing"]},
        }
        for expected, mapping in cases.items():
            pairs, errors, _ = self.run_check(mapping)
            self.assertIn(expected, self.messages(errors), mapping)
            # A repeated pose is reported; its first listing still stands.
            self.assertEqual([p.name for p in pairs], ["BOB@SEATED"] if "twice" in expected else [], mapping)

    def test_duplicate_keys(self):
        _, errors, _ = self.run_check(raw='{"skins": {"BOB": ["seated"], "BOB": ["kneeling"]}}')
        self.assertIn("listed more than once", self.messages(errors))

    def test_broken_json_and_shape(self):
        _, errors, _ = self.run_check(raw="{")
        self.assertIn("not valid JSON", self.messages(errors))
        _, errors, _ = self.run_check(raw='["BOB"]')
        self.assertIn("must be an object", self.messages(errors))

    def test_flat_form_and_missing_file(self):
        pairs, errors, _ = self.run_check(raw='{"BOB": ["seated"]}')
        self.assertEqual((errors, [p.name for p in pairs]), ([], ["BOB@SEATED"]))
        self.tree.list.unlink()
        self.assertEqual(posed.load_list(self.tree.list), ({}, []))

    def test_tagged_base(self):
        stamped = posed.stamp_file(self.tree.skins / "misthalin/BOB.png", 0, 0)
        self.tree.add("misthalin/BOB.png", data=stamped)
        _, errors, _ = self.run_check({"BOB": ["seated"]})
        self.assertIn("already carries a pose marker", self.messages(errors))

    def test_without_poses_checks_structure_only(self):
        pairs, errors, _ = self.run_check({"BOB": ["dancing"]}, poses=None)
        self.assertEqual(errors, [])
        self.assertEqual([p.name for p in pairs], ["BOB@DANCING"])

    def test_clash_with_real_name(self):
        files = files_of(self.tree)
        # A real file cannot be named with '@' (validate.py refuses it), so fake one in.
        files["BOB@SEATED"] = files["BOB"]
        _, errors, _ = posed.check({"BOB": ["seated"]}, files, self.poses)
        self.assertIn("already a skin name", self.messages(errors))

    def test_validate_refuses_at_in_filenames(self):
        self.tree.add("misthalin/BOB@SEATED.png", seed=14)
        errors = validate.validate(self.tree.skins)
        self.assertTrue(any("reserved for posed skins" in m for _, m in errors))


class MarkdownTest(unittest.TestCase):

    def test_report(self):
        text = posed.markdown_report([], [("posed.json", "'X' has no PNG under skins/")], [], "no poses.json")
        self.assertIn("posed.json has problems", text)
        self.assertIn("could not be checked", text)


if __name__ == "__main__":
    unittest.main()
