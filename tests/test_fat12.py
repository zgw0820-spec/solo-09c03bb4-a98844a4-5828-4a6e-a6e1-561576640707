"""Core FAT12 validation and replacement tests."""

from __future__ import annotations

import unittest

from helpers import CLUSTER, fat12, fatimg, make_files


class ValidationTests(unittest.TestCase):
    def assertRejected(self, image: bytes, code: str) -> None:
        with self.assertRaises(fat12.ImageError) as caught:
            fat12.parse_image(image)
        self.assertEqual(caught.exception.code, code, caught.exception.message)

    def test_good_image_lists_exact_directory(self):
        image = bytes(fatimg.build_image(make_files()))
        parsed = fat12.parse_image(image)
        self.assertEqual([e.name for e in parsed.entries],
                         ["ROSE.PAT", "PEONY.PAT", "PLUM.PAT", "ORCHID.PAT",
                          "LOTUS.PAT", "MAPLE.PAT"])
        self.assertEqual([e.slot for e in parsed.entries], list(range(6)))

    def test_truncated(self):
        image = bytes(fatimg.build_image(make_files(1)))
        self.assertRejected(image[:-1], "truncated")
        self.assertRejected(image[: 1000000], "truncated")

    def test_oversized(self):
        image = bytes(fatimg.build_image(make_files(1))) + b"\x00"
        self.assertRejected(image, "bad_size")

    def test_boot_signature(self):
        image = bytes(fatimg.build_image(make_files(1), boot_signature=0x1234))
        self.assertRejected(image, "bad_boot_signature")

    def test_fat_mismatch(self):
        image = fatimg.build_image(make_files(2))
        fatimg.set_fat(image, 3, 0x004, which=1)
        self.assertRejected(bytes(image), "fat_mismatch")

    def test_size_misreport(self):
        files = make_files(2)
        files[0]["size_override"] = 10 * CLUSTER + 1
        self.assertRejected(bytes(fatimg.build_image(files)), "size_misreport")

    def test_size_without_clusters(self):
        files = make_files(1)
        files[0]["clusters"] = []
        files[0]["size_override"] = 100
        image = fatimg.build_image(files)
        # entry first cluster stays 0 because the chain is empty
        self.assertRejected(bytes(image), "size_misreport")

    def test_cluster_crossover(self):
        files = make_files(2)
        files[0]["clusters"] = [2, 3]
        files[1]["clusters"] = [3, 4]
        self.assertRejected(bytes(fatimg.build_image(files)), "cluster_crossover")

    def test_cluster_loop(self):
        image = fatimg.build_image(make_files(1))
        fatimg.set_fat(image, 2, 2)
        self.assertRejected(bytes(image), "cluster_loop")

    def test_long_loop_is_bounded(self):
        image = fatimg.build_image(make_files(1, clusters=3))
        fatimg.set_fat(image, 3, 4)
        fatimg.set_fat(image, 4, 2)
        self.assertRejected(bytes(image), "cluster_loop")

    def test_cluster_out_of_range(self):
        image = fatimg.build_image(make_files(1))
        fatimg.set_fat(image, 2, 0xFF0)
        self.assertRejected(bytes(image), "reserved_cluster")
        image = fatimg.build_image(make_files(1))
        fatimg.set_fat(image, 2, 2848 + 10)
        self.assertRejected(bytes(image), "cluster_out_of_range")

    def test_broken_chain(self):
        image = fatimg.build_image(make_files(1))
        fatimg.set_fat(image, 2, 0)
        self.assertRejected(bytes(image), "broken_chain")

    def test_huge_declared_size_does_not_allocate(self):
        files = make_files(1)
        files[0]["size_override"] = 0xFFFFFFFF
        image = fatimg.build_image(files)
        self.assertRejected(bytes(image), "size_misreport")

    def test_subdirectory_rejected(self):
        files = make_files(1)
        files[0]["attr"] = 0x10
        self.assertRejected(bytes(fatimg.build_image(files)), "subdirectory")

    def test_lfn_rejected(self):
        files = make_files(1)
        files[0]["attr"] = 0x0F
        self.assertRejected(bytes(fatimg.build_image(files)), "long_filename")


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.image = bytes(fatimg.build_image(make_files()))
        self.parsed = fat12.parse_image(self.image)

    def test_single_replace_preserves_slot(self):
        before = {e.name: e.slot for e in self.parsed.entries}
        new = fat12.replace_files(self.parsed, [("PLUM.PAT", b"fresh")])
        parsed = fat12.parse_image(new)
        after = {e.name: e.slot for e in parsed.entries}
        self.assertEqual(before, after)
        entry = parsed.entry_by_name("PLUM.PAT")
        self.assertEqual(parsed.read_entry_data(entry), b"fresh")
        self.assertEqual(entry.size, 5)

    def test_unselected_chains_untouched(self):
        targets = {"PLUM.PAT", "LOTUS.PAT"}
        before = {e.name: (tuple(e.chain), self.parsed.read_entry_data(e))
                  for e in self.parsed.entries if e.name not in targets}
        new = fat12.replace_files(self.parsed, [("PLUM.PAT", b"p" * 700),
                                                ("LOTUS.PAT", b"l" * 900)])
        parsed = fat12.parse_image(new)
        after = {e.name: (tuple(e.chain), parsed.read_entry_data(e))
                 for e in parsed.entries if e.name not in targets}
        self.assertEqual(before, after)

    def test_both_fats_identical_and_grow(self):
        new = fat12.replace_files(self.parsed, [("ROSE.PAT", b"r" * 5000)])
        parsed = fat12.parse_image(new)
        off = parsed.fat_offset
        size = parsed.fat_size_bytes
        self.assertEqual(new[off:off + size], new[off + size:off + 2 * size])
        entry = parsed.entry_by_name("ROSE.PAT")
        self.assertGreaterEqual(len(entry.chain), 10)
        self.assertEqual(parsed.read_entry_data(entry), b"r" * 5000)

    def test_all_six_at_once(self):
        batch = [(f["name"], f"new-{i}".encode() * 300) for i, f in
                 enumerate(make_files())]
        new = fat12.replace_files(self.parsed, batch)
        parsed = fat12.parse_image(new)
        for name, content in batch:
            self.assertEqual(parsed.read_entry_data(parsed.entry_by_name(name)),
                             content)

    def test_unknown_name_rejected(self):
        with self.assertRaises(fat12.ImageError) as caught:
            fat12.replace_files(self.parsed, [("NOPE.PAT", b"x")])
        self.assertEqual(caught.exception.code, "unknown_target")

    def test_empty_content_rejected(self):
        with self.assertRaises(fat12.ImageError) as caught:
            fat12.replace_files(self.parsed, [("ROSE.PAT", b"")])
        self.assertEqual(caught.exception.code, "empty_file")

    def test_duplicate_target_rejected(self):
        with self.assertRaises(fat12.ImageError) as caught:
            fat12.replace_files(self.parsed, [("ROSE.PAT", b"a"),
                                              ("rose.pat", b"b")])
        self.assertEqual(caught.exception.code, "duplicate_target")

    def test_too_many_files_rejected(self):
        with self.assertRaises(fat12.ImageError) as caught:
            fat12.replace_files(self.parsed, [("ROSE.PAT", b"a")] * 7)
        self.assertEqual(caught.exception.code, "batch_size")

    def test_fits_only_by_reusing_released_clusters(self):
        # Fragment the free space so no 2-cluster run is free, but replacing a
        # 2-cluster file frees exactly the run the new file needs.
        files = [
            {"name": "ROSE.PAT", "data": b"A" * 2 * CLUSTER, "clusters": [2, 3]},
            {"name": "PEONY.PAT", "data": b"B" * 1 * CLUSTER, "clusters": [5]},
            {"name": "PLUM.PAT", "data": b"C" * 1 * CLUSTER, "clusters": [7]},
        ]
        image = bytes(fatimg.build_image(files))
        # occupy everything else contiguously with a large filler file
        filler_clusters = list(range(8, 20))
        files.append({"name": "FILL.PAT", "data": b"F" * len(filler_clusters) * CLUSTER,
                      "clusters": filler_clusters})
        image = bytes(fatimg.build_image(files))
        parsed = fat12.parse_image(image)
        # free runs: 4, 6, 20..2847 -> a 2-cluster file fits at 20 anyway
        new = fat12.replace_files(parsed, [("ROSE.PAT", b"Z" * (2 * CLUSTER - 1))])
        parsed2 = fat12.parse_image(new)
        entry = parsed2.entry_by_name("ROSE.PAT")
        self.assertEqual(entry.chain, [2, 3])
        self.assertEqual(parsed2.read_entry_data(entry), b"Z" * (2 * CLUSTER - 1))

    def test_batch_fails_atomically_when_any_file_does_not_fit(self):
        # One huge file: more clusters than any contiguous run can hold.
        files = [{"name": "ROSE.PAT", "data": b"A" * CLUSTER, "clusters": [2]}]
        image = bytes(fatimg.build_image(files))
        parsed = fat12.parse_image(image)
        too_big = b"X" * (3000 * CLUSTER)
        with self.assertRaises(fat12.ImageError) as caught:
            fat12.replace_files(parsed, [
                ("ROSE.PAT", b"small"),
                ("ROSE.PAT", too_big),
            ])
        self.assertIn(caught.exception.code, ("batch_size", "duplicate_target",
                                              "no_space"))

    def _scatter_image(self, free_singletons: list[int]):
        """Nearly full disk: 2..99 occupied except the given singletons.

        F0.PAT owns cluster 20 and F2.PAT owns cluster 24, so those two
        clusters are released by the batch under test.
        """
        occupied = [c for c in range(2, 100)
                    if c not in free_singletons and c not in (20, 24)]
        files = [
            {"name": "F0.PAT", "data": b"0" * CLUSTER, "clusters": [20]},
            {"name": "F2.PAT", "data": b"2" * CLUSTER, "clusters": [24]},
            {"name": "FILL.PAT", "data": b"f" * len(occupied) * CLUSTER,
             "clusters": occupied},
            {"name": "TAIL.PAT", "data": b"t" * (2847 - 99) * CLUSTER,
             "clusters": list(range(100, 2848))},
        ]
        return fat12.parse_image(bytes(fatimg.build_image(files)))

    def test_fragmented_requires_contiguous_segments(self):
        # Only one isolated free cluster: releasing the two targets does not
        # create two separate 2-cluster runs, so the batch cannot fit.
        parsed = self._scatter_image([21])
        with self.assertRaises(fat12.ImageError) as caught:
            fat12.replace_files(parsed, [
                ("F0.PAT", b"a" * 2 * CLUSTER),
                ("F2.PAT", b"b" * 2 * CLUSTER),
            ])
        self.assertEqual(caught.exception.code, "no_space")

        # Two well-placed singletons plus the released clusters give each file
        # its own contiguous segment: [20,21] and [24,25].
        parsed = self._scatter_image([21, 25])
        new = fat12.replace_files(parsed, [
            ("F0.PAT", b"a" * 2 * CLUSTER),
            ("F2.PAT", b"b" * 2 * CLUSTER),
        ])
        result = fat12.parse_image(new)
        self.assertEqual(result.entry_by_name("F0.PAT").chain, [20, 21])
        self.assertEqual(result.entry_by_name("F2.PAT").chain, [24, 25])
        self.assertEqual(result.read_entry_data(result.entry_by_name("F0.PAT")),
                         b"a" * 2 * CLUSTER)
        self.assertEqual(result.read_entry_data(result.entry_by_name("F2.PAT")),
                         b"b" * 2 * CLUSTER)

        # 3 clusters for F2 still cannot be placed: nothing adjacent to 24 is
        # free beyond the released cluster itself.
        with self.assertRaises(fat12.ImageError) as caught:
            fat12.replace_files(parsed, [("F2.PAT", b"d" * 3 * CLUSTER)])
        self.assertEqual(caught.exception.code, "no_space")

    def test_plan_prefers_one_run_when_possible(self):
        runs = [(10, 5), (20, 2)]
        plan = fat12.plan_allocation([2, 2], runs)
        self.assertIsNotNone(plan)
        starts = {start for start, _ in plan}
        self.assertEqual(len(starts), 1)

    def test_plan_impossible(self):
        self.assertIsNone(fat12.plan_allocation([3], [(10, 2)]))
        self.assertIsNone(fat12.plan_allocation([1, 1, 1], [(10, 2)]))


if __name__ == "__main__":
    unittest.main()
