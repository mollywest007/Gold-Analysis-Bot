import os
import sys
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.readiness import start_readiness_server


class ReadinessServerTests(unittest.TestCase):
    def test_root_returns_200_ok_and_other_paths_are_not_ready(self):
        server = start_readiness_server(0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with urlopen(
            f"http://127.0.0.1:{server.server_address[1]}/", timeout=2
        ) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), b"ok\n")

        with self.assertRaises(HTTPError) as error:
            urlopen(
                f"http://127.0.0.1:{server.server_address[1]}/health", timeout=2
            )
        self.assertEqual(error.exception.code, 404)

    def test_server_uses_port_environment_variable(self):
        with patch.dict(os.environ, {"PORT": "0"}):
            configured_server = start_readiness_server()
        self.addCleanup(configured_server.server_close)
        self.addCleanup(configured_server.shutdown)
        self.assertGreater(configured_server.server_address[1], 0)

    def test_server_is_skipped_without_port(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(start_readiness_server())


if __name__ == "__main__":
    unittest.main()
