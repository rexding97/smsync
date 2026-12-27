"""MCPHub v1.4.2 management contract, exercised through the public client and CLI."""

import json
import sys
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from smsync.hub import Credentials, Hub, HubError


class HubTests(unittest.TestCase):
    def setUp(self):
        transport = patch("urllib.request.urlopen")
        self.request = transport.start()
        self.addCleanup(transport.stop)
        self.response = self.request.return_value.__enter__.return_value
        self.response.status = 200
        self.hub = Hub("https://example.invalid/prefix", Credentials(api_key="test"))

    def respond(self, data):
        self.response.read.return_value = json.dumps({"success": True, "data": data}).encode()

    def test_existing_upload_sends_version_and_never_retries_conflict(self):
        self.response.status = 409
        self.response.read.return_value = b'{"success":false,"code":"SKILL_VERSION_CONFLICT"}'
        with self.assertRaisesRegex(HubError, "changed") as err:
            self.hub.upload_skill("a", {"SKILL.md": b"text"}, expected_version="a" * 64)
        self.assertEqual(err.exception.status, 409)
        self.request.assert_called_once()
        req = self.request.call_args.args[0]
        header = f"Content-Type: {req.get_header('Content-type')}\r\n\r\n".encode()
        parts = BytesParser(policy=policy.default).parsebytes(header + req.data)
        form = {
            p.get_param("name", header="content-disposition"): p.get_payload(decode=True) for p in parts.iter_parts()
        }
        self.assertEqual(form["expectedVersion"], b"a" * 64)
        self.assertTrue(form["archive"].startswith(b"PK"))

    def test_image_and_too_large_previews(self):
        from smsync.hub import BinaryFile

        self.respond({"kind": "image", "mimeType": "image/png", "base64": "iVBORw=="})
        self.assertEqual(self.hub.get_file("s", "logo.png"), b"\x89PNG")
        self.respond({"kind": "too-large"})
        with self.assertRaises(BinaryFile):
            self.hub.get_file("s", "large.txt")

    def test_null_catalog_is_not_an_empty_catalog(self):
        for fetch in (self.hub.list_skills, self.hub.list_groups):
            self.respond([])
            self.assertEqual(fetch(), [])
            for malformed in (None, {}, {"items": []}, [None], [{"name": "missing-id"}]):
                self.respond(malformed)
                with self.assertRaises(HubError):
                    fetch()

    def test_history_hub_is_read_only_and_respects_limit(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from smsync.cli import main

        self.response.read.side_effect = [
            json.dumps({"data": [{"id": "s1", "name": "alpha", "groupIds": [], "files": []}]}).encode(),
            json.dumps(
                {
                    "data": [
                        {"revision": 8, "current": True, "version": "a" * 64, "actor": {"username": "alice"}},
                        {"revision": 7, "current": False, "version": "b" * 64},
                    ]
                }
            ).encode(),
        ]
        with (
            patch("smsync.cli.load_user_config", return_value=unittest.mock.Mock(local=False)),
            patch("smsync.cli.Hub", return_value=self.hub),
            redirect_stdout(StringIO()) as out,
        ):
            self.assertEqual(main(["history", "alpha", "--hub", "-n", "1"]), 0)
        self.assertIn("r8", out.getvalue())
        self.assertIn("alice", out.getvalue())
        self.assertNotIn("r7", out.getvalue())
        requests = [call.args[0] for call in self.request.call_args_list]
        self.assertEqual([r.get_method() for r in requests], ["GET", "GET"])
        self.assertEqual(requests[-1].full_url, "https://example.invalid/prefix/api/skills/s1/revisions")
