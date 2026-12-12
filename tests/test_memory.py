"""Memory-safety test: a lying size field must not drive allocation."""

from __future__ import annotations

import tracemalloc
import unittest

from helpers import CLUSTER, fat12, fatimg, make_files


class MemoryTests(unittest.TestCase):
    def test_lying_size_does_not_allocate(self):
        peak = 0
        for _ in range(10):
            files = make_files(1)
            files[0]["size_override"] = 0xFFFFFFFF
            image = bytes(fatimg.build_image(files))
            tracemalloc.start()
            with self.assertRaises(fat12.ImageError) as caught:
                fat12.parse_image(image)
            _current, measured = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self.assertEqual(caught.exception.code, "size_misreport")
            peak = max(peak, measured)
        # Parsing one 1.44 MB image should stay well under a few MB even when
        # the directory entry claims 4 GiB.
        self.assertLess(peak, 8 * 1024 * 1024)

    def test_cluster_loop_scan_is_bounded(self):
        # A long chain that loops back must be detected without allocating a
        # structure proportional to the declared length.
        files = make_files(1)
        files[0]["size_override"] = 0xFFFFFFFF
        image = fatimg.build_image(files)
        fatimg.set_fat(image, 2, 2)
        tracemalloc.start()
        with self.assertRaises(fat12.ImageError):
            fat12.parse_image(bytes(image))
        _current, measured = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertLess(measured, 8 * 1024 * 1024)

    def test_repeated_valid_parses_stay_flat(self):
        image = bytes(fatimg.build_image(make_files()))
        parse_and_release = []
        tracemalloc.start()
        for _ in range(50):
            parsed = fat12.parse_image(image)
            del parsed
        _current, measured = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertLess(measured, 32 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
