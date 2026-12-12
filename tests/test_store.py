"""Session-store tests: concurrency, atomic refusal, history tracking."""

from __future__ import annotations

import unittest

from helpers import CLUSTER, fat12, fatimg, make_files
from app.store import STALE_BASE, TARGET_CHANGED, SessionStore


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = SessionStore()
        self.image = bytes(fatimg.build_image(make_files()))
        self.listing = self.store.create(self.image)
        self.session = self.listing["session_id"]
        self.base = self.listing["digest"]

    def test_create_lists_files(self):
        self.assertEqual(len(self.listing["files"]), 6)
        self.assertEqual(self.listing["image_size"], 1474560)

    def test_new_session_digest_matches_image(self):
        image, digest = self.store.image(self.session)
        self.assertEqual(image, self.image)
        self.assertEqual(digest, self.base)

    def test_apply_one_then_other_from_shared_base(self):
        # Two programmers open the same base.  The first replaces ROSE, the
        # second replaces MAPLE; MAPLE was untouched, so the second batch is
        # allowed and applies on top of the current disk.
        _image, first = self.store.apply(
            self.session, self.base, [("ROSE.PAT", b"rose-v2")])
        _image, second = self.store.apply(
            self.session, self.base, [("MAPLE.PAT", b"maple-v2")])
        listing = self.store.listing(self.session)
        sizes = {f["name"]: f["size"] for f in listing["files"]}
        self.assertEqual(sizes["ROSE.PAT"], len(b"rose-v2"))
        self.assertEqual(sizes["MAPLE.PAT"], len(b"maple-v2"))
        self.assertNotEqual(first["digest"], second["digest"])

    def test_conflicting_target_rejected(self):
        self.store.apply(self.session, self.base, [("ROSE.PAT", b"rose-v2")])
        with self.assertRaises(fat12.ImageError) as caught:
            self.store.apply(self.session, self.base, [("ROSE.PAT", b"rose-v3")])
        self.assertEqual(caught.exception.code, TARGET_CHANGED)

    def test_target_changed_even_with_identical_signature(self):
        # Same-length content lands on the same clusters and (with the DOS
        # timestamp pinned) produces a byte-identical directory signature.
        # The file was still replaced, so a batch based on the old view
        # must be refused.
        from unittest import mock

        original = fat12.parse_image(self.image).read_entry_data(
            fat12.parse_image(self.image).entry_by_name("ROSE.PAT"))
        with mock.patch("app.fat12._dos_datetime", return_value=(0x21, 0)):
            _image, result = self.store.apply(
                self.session, self.base, [("ROSE.PAT", b"q" * len(original))])
        current = self.store.listing(self.session)
        rose = [f for f in current["files"] if f["name"] == "ROSE.PAT"][0]
        self.assertEqual(rose["size"], len(original))
        self.assertEqual(rose["clusters"], [2, 3])  # same chain as before
        with self.assertRaises(fat12.ImageError) as caught:
            self.store.apply(self.session, self.base, [("ROSE.PAT", b"z")])
        self.assertEqual(caught.exception.code, TARGET_CHANGED)

    def test_target_changed_even_if_restored(self):
        _image, first = self.store.apply(
            self.session, self.base, [("ROSE.PAT", b"rose-v2")])
        self.store.apply(self.session, first["digest"],
                         [("ROSE.PAT", b"rose-v3")])
        previous = self.store.listing(self.session)["digest"]
        # Restore the original bytes: content is back, but the base view is
        # still stale, so the batch must be refused.
        original = fat12.parse_image(self.image).read_entry_data(
            fat12.parse_image(self.image).entry_by_name("ROSE.PAT"))
        self.store.apply(self.session, previous, [("ROSE.PAT", original)])
        self.store.apply(self.session, self.store.listing(self.session)["digest"],
                         [("ROSE.PAT", b"rose-v4")])
        with self.assertRaises(fat12.ImageError) as caught:
            self.store.apply(self.session, self.base, [("ROSE.PAT", b"rose-v5")])
        self.assertEqual(caught.exception.code, TARGET_CHANGED)

    def test_batch_fits_reports_success_and_preserves_others(self):
        before = fat12.parse_image(self.image)
        untouched = {e.name: (tuple(e.chain), before.read_entry_data(e))
                     for e in before.entries
                     if e.name not in ("PLUM.PAT", "LOTUS.PAT")}
        image, result = self.store.apply(
            self.session, self.base,
            [("PLUM.PAT", b"p" * 1200), ("LOTUS.PAT", b"l" * 800)])
        parsed = fat12.parse_image(image)
        after = {e.name: (tuple(e.chain), parsed.read_entry_data(e))
                 for e in parsed.entries if e.name in untouched}
        self.assertEqual(untouched, after)
        self.assertEqual(sorted(result["replaced"]), ["LOTUS.PAT", "PLUM.PAT"])

    def test_failed_batch_does_not_change_disk(self):
        image_before, digest_before = self.store.image(self.session)
        with self.assertRaises(fat12.ImageError):
            self.store.apply(self.session, self.base, [
                ("ROSE.PAT", b"ok"),
                ("ROSE.PAT", b"duplicate"),
            ])
        image_after, digest_after = self.store.image(self.session)
        self.assertEqual(image_before, image_after)
        self.assertEqual(digest_before, digest_after)

    def test_stale_digest_rejected(self):
        with self.assertRaises(fat12.ImageError) as caught:
            self.store.apply(self.session, "0" * 64, [("ROSE.PAT", b"x")])
        self.assertEqual(caught.exception.code, STALE_BASE)
        with self.assertRaises(fat12.ImageError) as caught:
            self.store.apply(self.session, None, [("ROSE.PAT", b"x")])
        self.assertEqual(caught.exception.code, STALE_BASE)

    def test_unknown_session(self):
        from app.store import SessionNotFound

        with self.assertRaises(SessionNotFound):
            self.store.listing("missing")
        with self.assertRaises(SessionNotFound):
            self.store.image("missing")

    def test_sessions_are_independent(self):
        other = self.store.create(bytes(fatimg.build_image(make_files())))
        self.store.apply(self.session, self.base, [("ROSE.PAT", b"a")])
        image_other, _ = self.store.image(other["session_id"])
        self.assertEqual(image_other, self.image)

    def test_many_batches_keep_disk_valid(self):
        digest = self.base
        for index in range(20):
            name = make_files()[index % 6]["name"]
            _image, result = self.store.apply(
                self.session, digest, [(name, b"v%d" % index * 200)])
            digest = result["digest"]
            fat12.parse_image(self.store.image(self.session)[0])
        self.assertEqual(self.store.listing(self.session)["digest"], digest)


class ConcurrencyTests(unittest.TestCase):
    def test_parallel_disjoint_batches(self):
        import threading

        store = SessionStore()
        image = bytes(fatimg.build_image(make_files()))
        listing = store.create(image)
        session, base = listing["session_id"], listing["digest"]
        errors = []

        def worker(name: str):
            try:
                store.apply(session, base, [(name, b"payload-" + name.encode())])
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(name,))
                   for name in ("ROSE.PAT", "PEONY.PAT", "PLUM.PAT",
                                "ORCHID.PAT", "LOTUS.PAT", "MAPLE.PAT")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        parsed = fat12.parse_image(store.image(session)[0])
        for entry in parsed.entries:
            self.assertTrue(parsed.read_entry_data(entry).startswith(b"payload-"))


if __name__ == "__main__":
    unittest.main()
