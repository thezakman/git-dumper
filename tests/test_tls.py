import unittest
from unittest.mock import patch

import urllib3

from git_dumper import create_session


class CreateSessionTlsTests(unittest.TestCase):
    def test_verifies_certificates_by_default(self):
        session = create_session("https://example.test", 1, {}, None, None)

        self.assertTrue(session.verify)

    @patch("git_dumper.urllib3.disable_warnings")
    def test_insecure_disables_verification_and_expected_warning(self, disable_warnings):
        session = create_session(
            "https://example.test",
            1,
            {},
            None,
            None,
            insecure=True,
        )

        self.assertFalse(session.verify)
        disable_warnings.assert_called_once_with(
            urllib3.exceptions.InsecureRequestWarning
        )


if __name__ == "__main__":
    unittest.main()
