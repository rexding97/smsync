"""MCPHub v1.4.3 management contract, exercised through the public client and CLI."""

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from email import policy
from email.parser import BytesParser
from io import StringIO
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
        self.assertIn("version " + "a" * 12, out.getvalue())
        self.assertIn("alice", out.getvalue())
        self.assertNotIn("r7", out.getvalue())
        requests = [call.args[0] for call in self.request.call_args_list]
        self.assertEqual([r.get_method() for r in requests], ["GET", "GET"])
        self.assertEqual(requests[-1].full_url, "https://example.invalid/prefix/api/skills/s1/revisions")

    def test_restore_checks_live_version_and_does_not_retry_a_conflict(self):
        from smsync.cli import main

        version = "b" * 64
        skill = {"id": "s1", "name": "alpha", "groupIds": [], "files": [], "version": version}
        args = ["restore", "alpha", "6", "--hub"]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"SMSYNC_DATA_DIR": tmp}),
            patch("smsync.cli.load_user_config", return_value=unittest.mock.Mock(local=False)),
            patch("smsync.cli.Hub", return_value=self.hub),
            redirect_stderr(StringIO()) as err,
        ):
            self.respond([skill])
            self.assertEqual(main(args), 0)
            req = self.request.call_args.args[0]
            self.assertEqual(req.get_method(), "POST")
            self.assertTrue(req.full_url.endswith("/skills/s1/revisions/6/restore"))
            self.assertEqual(json.loads(req.data), {"expectedVersion": version})
            self.request.reset_mock()
            self.assertEqual(main(args + ["--expected-version", "a" * 12]), 1)
            self.request.assert_called_once()
            self.assertEqual(self.request.call_args.args[0].get_method(), "GET")
            self.request.reset_mock()
            self.response.read.side_effect = [
                json.dumps({"data": [skill]}).encode(),
                b'{"success":false,"code":"SKILL_VERSION_CONFLICT"}',
            ]
            type(self.response).status = unittest.mock.PropertyMock(side_effect=[200, 409])
            self.assertEqual(main(args + ["--expected-version", version[:12]]), 1)
            self.assertIn("changed during restore", err.getvalue())
            self.assertEqual(self.request.call_count, 2)
