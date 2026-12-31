"""Login hardening: the limit on wrong passwords, the client's address, HEAD requests and old sessions."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

from tests.base import RunCoachTestCase
from web.app import create_app
from web.server import run_server
from web.state import add_failure, client_ip

RIGHT = {"username": "runner_b", "password": "runner-b-secret-123"}


class LoginHardeningTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app = create_app(service=self.service)
        self.state = self.app.extensions["runcoach_state"]

    def post(self, data: dict, address: str = "192.0.2.1", client=None) -> str:
        client = client or self.app.test_client()
        return client.post("/login", data=data, headers={"X-Forwarded-For": address}).headers["Location"]

    def wrong(self, username: str = "runner_a", address: str = "192.0.2.1") -> str:
        return self.post({"username": username, "password": "fout"}, address)

    def ip_seen(self, headers: dict, peer: str = "127.0.0.1") -> str:
        with self.app.test_request_context(headers=headers, environ_base={"REMOTE_ADDR": peer}):
            return client_ip()

    def test_own_login_does_not_reset_the_count(self) -> None:
        for _ in range(9):
            self.wrong()
        self.assertIn("athlete=runner_b", self.post(RIGHT))
        self.wrong()
        self.assertIn("Te+veel", self.wrong())

    def test_a_few_typos_do_not_block(self) -> None:
        for _ in range(2):
            for _ in range(4):
                self.wrong("runner_b")
            self.assertIn("athlete=runner_b", self.post(RIGHT))

    def test_the_client_cannot_choose_its_address(self) -> None:
        forged = {"X-Forwarded-For": "198.51.100.1, 192.0.2.7", "CF-Connecting-IP": "198.51.100.2"}
        self.assertEqual(self.ip_seen(forged), "192.0.2.7")
        self.assertEqual(self.ip_seen({"CF-Connecting-IP": "198.51.100.2"}), "127.0.0.1")
        self.assertEqual(self.ip_seen(forged, peer="1.2.3.4"), "1.2.3.4")  # no proxy in between

    def test_header_from_the_settings(self) -> None:
        self.service.settings = replace(self.settings, client_ip_header="CF-Connecting-IP")
        both = {"CF-Connecting-IP": "198.51.100.2", "X-Forwarded-For": "192.0.2.7"}
        self.assertEqual(self.ip_seen(both, peer="1.2.3.4"), "198.51.100.2")
        self.assertEqual(self.ip_seen({"X-Forwarded-For": "192.0.2.7"}), "192.0.2.7")

    def test_production_server_passes_the_proxy_headers_on(self) -> None:
        with patch("web.server.serve") as serve, patch("web.server.configure_logging"), \
                patch("web.server.RunCoachService", return_value=self.service):
            run_server(self.settings)
        self.assertIs(serve.call_args.kwargs["clear_untrusted_proxy_headers"], False)

    def test_username_guessed_from_many_addresses(self) -> None:
        for i in range(30):
            self.wrong("runner_b", f"192.0.2.{i + 10}")
        for _ in range(3):
            self.assertIn("Ongeldige", self.wrong("runner_b", "198.51.100.1"))
        self.assertIn("Te+veel", self.wrong("runner_b", "198.51.100.1"))
        self.assertIn("athlete=runner_b", self.post(RIGHT, "198.51.100.2"))  # the real user still gets in

    def test_flooding_keeps_the_memory_small_and_the_limit(self) -> None:
        for _ in range(10):
            self.wrong()
        for i in range(700):
            add_failure(self.state.failed_logins, f"flood-{i}", self.state.failed_logins["192.0.2.1"][-1])
        self.assertLessEqual(len(self.state.failed_logins), 500)
        self.assertIn("flood-699", self.state.failed_logins)
        self.assertIn("Te+veel", self.wrong())

    def test_head_does_not_log_in(self) -> None:
        self.assertEqual(self.app.test_client().head("/login").status_code, 200)
        self.assertEqual((self.state.failed_logins, self.state.failed_usernames), ({}, {}))

    def test_a_new_login_ends_the_previous_session_of_this_browser(self) -> None:
        c, other = self.app.test_client(), self.app.test_client()
        self.post(RIGHT, client=c)
        self.post(RIGHT, client=other)
        old, elsewhere = c.get_cookie("rc_session").value, other.get_cookie("rc_session").value
        self.post({"username": "runner_b", "password": "fout"}, client=c)
        self.assertTrue(self.db.get_session_user(old))  # a wrong password changes nothing
        self.post({"username": "runner_a", "password": "runner-a-secret-123"}, client=c)
        self.assertIsNone(self.db.get_session_user(old))
        self.assertTrue(self.db.get_session_user(elsewhere))
