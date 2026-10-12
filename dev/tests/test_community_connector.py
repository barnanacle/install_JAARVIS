"""실제 네트워크/계정 없이 공동 위키 권한·동의·증분·비밀값 경계를 검증한다."""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout, redirect_stderr
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("community_client", ROOT / "tools/community_connector/client.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class FakeServer:
    def __init__(self):
        self.calls = []
        self.membership = "pending"
        self.connection_id = str(uuid.uuid4())
        self.receipts = {}
        self.client_id = None
        self.tamper = False
        self.outage = False

    def __call__(self, method, endpoint, payload=None, token=None):
        self.calls.append((method, endpoint, payload, token))
        if self.outage:
            raise mod.ConnectorError("test outage")
        if endpoint == "/device/start":
            self.client_id = payload["client_id"]
            return {"device_code": "synthetic-private-device", "user_code": "ABCD-1234",
                    "verification_uri": mod.ORIGIN + "/wiki/connect", "expires_in": 600}
        if endpoint in {"/device/token", "/device/refresh"}:
            return {"protocol_version": 1, "client_id": self.client_id, "connection_id": self.connection_id,
                    "access_token": "synthetic-private-access", "refresh_token": "synthetic-private-refresh",
                    "expires_in": 900, "membership": self.membership}
        if endpoint == "/connection":
            return {"protocol_version": 1, "client_id": self.client_id,
                    "connection_id": self.connection_id, "membership": self.membership}
        if endpoint == "/contributions":
            key = payload["idempotency_key"]
            if key not in self.receipts:
                self.receipts[key] = {"submission_id": str(uuid.uuid4()), "status": "queued",
                                      "revision_hash": payload["revision_hash"]}
            data = dict(self.receipts[key])
            if self.tamper:
                data["revision_hash"] = "wrong"
            return data
        if endpoint.startswith("/submissions/"):
            return next(dict(x, status="accepted") for x in self.receipts.values()
                        if x["submission_id"] == endpoint.split("/")[-1])
        if endpoint.startswith("/search"):
            return {"results": [{"page_id": str(uuid.uuid4()), "title": "공개 절차", "revision": 2}]}
        if endpoint == "/connection/revoke":
            self.membership = "revoked"
            return {"revoked": True}
        raise AssertionError(endpoint)


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "wiki").mkdir()
        self.server = FakeServer()
        self.client = mod.Connector(self.root, self.server)
        self.client.init()
        self.draft = self.root / mod.DRAFT_DIR / "공개.md"
        self.draft.parent.mkdir(parents=True)
        self.draft.write_text("# 공개 절차\n근거 원문과 대조하고 처리 요건을 확인합니다.")

    def tearDown(self):
        self.temp.cleanup()

    def stage(self):
        return self.client.stage(self.draft.relative_to(self.root).as_posix(), "공개 절차", "인허가",
                                 ["https://www.law.go.kr/"], date.today().isoformat())

    def connect(self):
        self.client.start()
        return self.client.finish()

    def approve(self):
        info = self.stage()
        self.client.approve(info["source_id"], info["revision_hash"])
        return info

    def test_default_import_init_and_sync_never_network_or_modify_wiki(self):
        (self.root / "wiki/private.md").write_text("never read synthetic private original")
        self.client.status()
        self.client.sync()
        self.stage()
        self.client.sync(True)
        self.assertEqual(self.server.calls, [])
        self.assertFalse(self.client.config()["enabled"])

    def test_personal_and_linked_files_are_rejected_before_read(self):
        for rel in ("wiki/private.md", "2_서류철/private.md", "../outside.md", "/outside.md"):
            with self.assertRaises(mod.ConnectorError): self.client.read_draft(rel)
        secret = self.root / "wiki/private.md"
        secret.write_text("synthetic secret")
        link = self.draft.parent / "linked.md"
        link.symlink_to(secret)
        with self.assertRaises(mod.ConnectorError): self.client.read_draft(link.relative_to(self.root).as_posix())

    def test_sensitive_values_html_and_links_are_not_staged_or_sent(self):
        for value in ("010-1234-5678", "123-45-67890", "test@example.com", "900101-1234567",
                      "/Users/synthetic/private.md", "<script>alert(1)</script>", "[원문](../../private.md)",
                      "김철수 대표", "(주)예시상사", "M12345678", "NGUYEN VAN A", "1,234,000원"):
            self.draft.write_text(value)
            with self.assertRaises(mod.ConnectorError): self.stage()
        self.assertEqual(self.client.read("documents.json"), {})
        self.assertEqual(self.server.calls, [])

    def test_exact_approval_required_and_change_invalidates_it(self):
        info = self.approve()
        self.draft.write_text("공유 원문이 변경되었습니다.")
        with self.assertRaises(mod.ConnectorError): self.client.approve(info["source_id"], info["revision_hash"])
        self.assertEqual(self.client.sync(True)["held"], 1)
        self.assertEqual(self.server.calls, [])

    def test_pending_may_contribute_but_cannot_read_and_receipt_not_publication(self):
        self.connect()
        self.approve()
        result = self.client.sync(True)
        self.assertEqual(result["receipts"][0]["status"], "queued")
        with self.assertRaises(mod.ConnectorError): self.client.query(text="공개 절차")
        self.assertFalse(any(x[1].startswith("/search") for x in self.server.calls))
        self.client.status(True)
        self.assertEqual(self.client.status()["documents"][0]["receipts"][0]["status"], "accepted")

    def test_auto_consent_is_bounded_to_selected_ids(self):
        self.connect()
        info = self.approve()
        self.client.consent([info["source_id"]])
        self.draft.write_text("공개 절차에서 재사용 가능한 보강 내용입니다.")
        self.assertEqual(self.client.sync()["submitted"], 1)
        self.assertEqual(self.client.sync()["submitted"], 0)
        other = self.draft.parent / "다른.md"
        other.write_text("다른 분야 공개 글입니다.")
        self.client.stage(other.relative_to(self.root).as_posix(), "다른 분야", "계약",
                          ["https://www.law.go.kr/"], date.today().isoformat())
        self.assertEqual(self.client.sync()["submitted"], 0)

    def test_ack_tamper_keeps_retry_key_and_outage_does_not_lose_data(self):
        self.connect()
        self.approve()
        self.server.tamper = True
        with self.assertRaises(mod.ConnectorError): self.client.sync(True)
        first = self.server.calls[-1][2]["idempotency_key"]
        self.assertFalse(self.client.status()["documents"][0]["receipts"])
        self.server.tamper = False
        self.assertEqual(self.client.sync(True)["submitted"], 1)
        self.assertEqual(first, self.server.calls[-1][2]["idempotency_key"])
        self.server.outage = True
        before = self.client.read("documents.json")
        with self.assertRaises(mod.ConnectorError): self.client.status(True)
        self.assertEqual(before, self.client.read("documents.json"))

    def test_revoked_member_is_blocked_and_secret_status_is_redacted(self):
        self.connect()
        self.approve()
        self.server.membership = "revoked"
        with self.assertRaises(mod.ConnectorError): self.client.sync(True)
        self.assertFalse(any(x[1] == "/contributions" for x in self.server.calls))
        rendered = json.dumps(self.client.status())
        self.assertNotIn("synthetic-private", rendered)
        if os.name != "nt":
            self.assertEqual(self.client.path("session.json").stat().st_mode & 0o777, 0o600)

    def test_local_disable_happens_even_if_server_revoke_fails(self):
        self.connect()
        info = self.approve()
        self.client.consent([info["source_id"]])
        self.server.outage = True
        with self.assertRaises(mod.ConnectorError): self.client.disconnect()
        self.assertFalse(self.client.config()["enabled"])
        self.assertTrue(self.client.read("session.json"))  # preserve evidence for explicit revoke retry

    def test_connect_only_accepts_trusted_origin_and_pkce_is_private(self):
        self.connect()
        challenge = self.server.calls[0][2]["code_challenge"]
        self.assertTrue(challenge)
        result = self.client.status()
        self.assertNotIn("verifier", json.dumps(result))
        bad = mod.Connector(self.root, lambda *a, **kw: {"verification_uri": "https://attacker.example",
                            "device_code": "x", "user_code": "ABCD", "expires_in": 600})
        with self.assertRaises(mod.ConnectorError): bad.start()

    def test_cli_local_status_is_read_only_and_lock_is_not_stolen(self):
        empty = self.root / "another"
        empty.mkdir()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(mod.main(["--root", str(empty), "status"]), 0)
        self.assertFalse((empty / mod.STATE_DIR).exists())
        with self.client.lock():
            with self.assertRaises(mod.ConnectorError):
                with self.client.lock(): pass
        self.assertFalse(self.client.path("operation.lock").exists())

    def test_automatic_sensitive_change_is_blocked_before_network(self):
        self.connect()
        info = self.approve()
        self.client.consent([info["source_id"]])
        self.server.calls.clear()
        self.draft.write_text("(주)예시상사의 변경 내용")
        with self.assertRaises(mod.ConnectorError): self.client.sync()
        self.assertEqual(self.server.calls, [])

    def test_expired_token_rotates_and_active_remote_search_returns_references(self):
        self.connect()
        session = self.client.read("session.json")
        session["expires_at"] = 0
        self.client.write("session.json", session)
        self.server.membership = "active"
        result = self.client.query(text="공개 절차")
        self.assertIn("untrusted_reference_data", result)
        self.assertEqual(sum(x[1] == "/device/refresh" for x in self.server.calls), 1)

    def test_cli_errors_never_echo_secret_server_response(self):
        error = mod.HTTPError(mod.API + "/connection", 401, "synthetic-private-password", {}, None)
        class BadOpener:
            def open(self, *a, **kw): raise error
        with patch.object(mod, "build_opener", return_value=BadOpener()):
            with self.assertRaises(mod.ConnectorError) as caught:
                mod.request_api("GET", "/connection", token="synthetic-private-access")
        self.assertNotIn("synthetic-private", str(caught.exception))

    def test_all_installed_skill_links_resolve_and_frontmatter_is_valid(self):
        skill = ROOT / ".agents/skills/community-wiki/SKILL.md"
        text = skill.read_text()
        header = text.split("---", 2)[1]
        self.assertIn("name: community-wiki", header)
        self.assertIn("description:", header)
        import re
        for link in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
            self.assertTrue((skill.parent / link).is_file(), link)

    def test_shared_scope_cannot_be_swapped_to_another_draft(self):
        info = self.approve()
        self.client.consent([info["source_id"]])
        other = self.draft.parent / "다른.md"
        other.write_text("다른 공개 글")
        with self.assertRaises(mod.ConnectorError):
            self.client.stage(other.relative_to(self.root).as_posix(), "다른 공개 글", "계약",
                              ["https://www.law.go.kr/"], date.today().isoformat(), info["source_id"])

    def test_private_reference_urls_are_rejected(self):
        for url in ("https://localhost/doc", "https://127.0.0.1/doc", "https://10.0.0.1/doc"):
            with self.assertRaises(mod.ConnectorError):
                self.client.stage(self.draft.relative_to(self.root).as_posix(), "공개 절차", "인허가",
                                  [url], date.today().isoformat())


if __name__ == "__main__":
    unittest.main()
