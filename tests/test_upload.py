"""Retrying an upload, against the stand-in for MineSkin."""

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from helpers import FakeMineSkin, SkinTree

import upload

LIMITED = {"code": "skin_change_failed",
           "message": "[skin_change_failed] Failed to change skin due to Mojang rate-limiting"}
TIMED_OUT = {"code": "timeout", "message": "Promise timed out after 10000ms (gen-skin-change)"}


class Retries(unittest.TestCase):

    def setUp(self):
        self.fake = FakeMineSkin()
        self.addCleanup(self.fake.stop)
        self.tree = SkinTree()
        self.addCleanup(self.tree.cleanup)
        self.path = self.tree.add("multi/MAN.png")
        self.slept = []
        for patch in (mock.patch.object(upload, "BASE_URL", self.fake.url),
                      mock.patch.object(upload.time, "sleep", self.slept.append)):
            patch.start()
            self.addCleanup(patch.stop)
        self.client = upload.Client("key")
        # Pacing between requests sleeps too; only the long waits are of interest here.
        self.client._wait_turn = lambda: None

    def send(self):
        with redirect_stdout(io.StringIO()):
            return self.client.upload(self.path, "MAN")

    def waits(self):
        return [s for s in self.slept if s >= 30]

    def test_a_mojang_rate_limit_is_waited_out(self):
        self.fake.failures = [LIMITED]
        value, signature = self.send()
        self.assertTrue(value and signature)
        self.assertEqual(len(self.fake.uploads), 2)
        self.assertEqual(self.waits(), [30])

    def test_it_waits_longer_each_time(self):
        self.fake.failures = [LIMITED] * 3
        self.send()
        self.assertEqual(self.waits(), [30, 60, 120])

    def test_a_lasting_rate_limit_fails_the_skin(self):
        self.fake.failures = [LIMITED] * 10
        with self.assertRaisesRegex(upload.UploadError, "rate-limiting.*after 4 attempts"):
            self.send()
        self.assertEqual(len(self.fake.uploads), 4)

    def test_a_run_only_waits_so_long_over_all_its_skins(self):
        self.fake.failures = [LIMITED] * 100
        for _ in range(8):
            with self.assertRaises(upload.UploadError):
                self.send()
        self.assertEqual(sum(self.waits()), upload.RATE_LIMIT_BUDGET)
        self.assertLess(len(self.fake.uploads), 8 * 4)

    def test_a_timeout_is_retried_at_once(self):
        self.fake.failures = [TIMED_OUT, TIMED_OUT]
        self.send()
        self.assertEqual(len(self.fake.uploads), 3)
        self.assertEqual(self.waits(), [])

    def test_the_two_are_counted_apart(self):
        self.fake.failures = [TIMED_OUT, LIMITED, TIMED_OUT, LIMITED]
        self.send()
        self.assertEqual(self.waits(), [30, 60])

    def test_another_failure_is_not_retried(self):
        self.fake.failures = [{"code": "invalid_image", "message": "Invalid image"}]
        with self.assertRaisesRegex(upload.UploadError, "invalid_image"):
            self.send()
        self.assertEqual(len(self.fake.uploads), 1)

    def test_another_skin_change_failure_is_not_taken_for_a_rate_limit(self):
        self.fake.failures = [{"code": "skin_change_failed", "message": "Failed to change skin"}]
        with self.assertRaises(upload.UploadError):
            self.send()
        self.assertEqual(len(self.fake.uploads), 1)


if __name__ == "__main__":
    unittest.main()
