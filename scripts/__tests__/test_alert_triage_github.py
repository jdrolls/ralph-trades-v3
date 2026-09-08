"""Exercise the real CLI serialization boundary without a network or credential."""
import json
import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import alert_triage_github as api
import critical_alert_promoter as cap
import repeat_alert_killer as rak


class ScopedWriteTests(unittest.TestCase):
    def test_private_payload_file_and_cleanup_for_both_routines(self):
        title, body = "--hostile title", "private details\n$(not-a-command) `literal` ☃"
        seen = []

        def check(args):
            self.assertEqual(["api", "--method", "POST"], args[:3])
            self.assertNotIn(title, args)
            self.assertNotIn(body, args)
            self.assertEqual("--input", args[4])
            path = Path(args[5])
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            payload = json.loads(path.read_text())
            self.assertEqual(body, payload["body"])
            seen.append((args[3], payload, path))
            return '{"number":42}'

        with mock.patch.object(rak, "_run_gh", side_effect=lambda args: (0, check(args), "")):
            self.assertEqual(("created", 42), rak.create_issue(title, body, ["P1"], repo="owner/repo"))
        client = cap.GitHubClient("owner/repo")
        with mock.patch.object(client, "_run", side_effect=check):
            self.assertEqual(42, client.create_issue(title, body, ["P1"]))
            client.add_comment(42, body)
        self.assertEqual(["repos/owner/repo/issues", "repos/owner/repo/issues",
                          "repos/owner/repo/issues/42/comments"], [e for e, _, _ in seen])
        for _, payload, path in seen:
            self.assertFalse(path.exists())
            if "title" in payload:
                self.assertEqual(title, payload["title"])
                self.assertEqual(["P1"], payload["labels"])

    def test_file_removed_when_transport_raises(self):
        paths = []

        def fail(args):
            paths.append(Path(args[-1]))
            raise RuntimeError("transport failed")

        with self.assertRaises(RuntimeError):
            api.post_json(fail, "repos/owner/repo/issues", {"body": "private"})
        self.assertFalse(paths[0].exists())

    def test_malformed_success_is_not_reported_as_a_filing(self):
        for raw in ["not JSON", "{}", "[]", '{"number":true}', '{"number":0}']:
            with self.subTest(raw=raw), mock.patch.object(rak, "_run_gh", return_value=(0, raw, "")):
                self.assertEqual(("error", None), rak.create_issue("t", "b", [], repo="owner/repo"))
            client = cap.GitHubClient("owner/repo")
            with mock.patch.object(client, "_run", return_value=raw), self.assertRaises(cap.GitHubError):
                client.create_issue("t", "b", [])
