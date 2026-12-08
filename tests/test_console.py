import unittest

from rich.markup import render

from git_dumper import BANNER


EXPECTED_BANNER = r""" ____  __ _____    _____ __ __ ___  __  _____ _____ _____
(( ___ ||  ||   _  ||  ) || || || \/ || ||_// ||==  ||_//
 \\_|| ||  ||      ||_// \\_// ||    || ||    ||___ || \\"""


class BannerTests(unittest.TestCase):
    def test_banner_matches_the_expected_art(self):
        self.assertEqual(BANNER, EXPECTED_BANNER)

    def test_rich_markup_preserves_backslashes(self):
        self.assertEqual(render(BANNER).plain, EXPECTED_BANNER)


if __name__ == "__main__":
    unittest.main()
