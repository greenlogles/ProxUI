#!/usr/bin/env python3
"""Tests for the login page."""

import os
import unittest
from unittest.mock import patch

from app import app as flask_app

HTML = {"Accept": "text/html"}
AUTH = {"PROXUI_AUTH_USERNAME": "admin", "PROXUI_AUTH_PASSWORD": "pässword"}


class TestLogin(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        for patcher in (
            patch.dict(os.environ, AUTH),
            patch("app.config_file_exists", True),
            patch("app.all_clusters", {"c": {}}),
            patch("app.time.sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def login(self, password="pässword", next="/tasks"):
        data = {"username": "admin", "password": password, "next": next}
        return self.client.post("/login", data=data)

    def test_pages_redirect_to_login(self):
        response = self.client.get("/tasks", headers=HTML)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login?next=/tasks", response.headers["Location"])
        self.assertEqual(self.client.get("/login").status_code, 200)

    def test_browser_requests_get_no_basic_challenge(self):
        response = self.client.get("/api/clusters", headers={"Sec-Fetch-Mode": "cors"})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("WWW-Authenticate", response.headers)

    def test_login_then_logout(self):
        response = self.login()
        self.assertEqual(response.headers["Location"], "/tasks")
        self.assertEqual(self.client.get("/api/clusters").status_code, 200)
        self.client.post("/logout")
        self.assertEqual(self.client.get("/api/clusters").status_code, 401)

    def test_wrong_password(self):
        self.assertEqual(self.login("nope").status_code, 401)
        self.assertEqual(self.client.get("/api/clusters").status_code, 401)

    def test_changed_password_ends_the_session(self):
        self.login()
        with patch.dict(os.environ, {"PROXUI_AUTH_PASSWORD": "other"}):
            self.assertEqual(self.client.get("/api/clusters").status_code, 401)

    def test_no_open_redirect(self):
        for target in ("https://evil.example", "//evil.example", "/\\evil.example"):
            self.assertEqual(self.login(next=target).headers["Location"], "/")
            self.client.post("/logout")


if __name__ == "__main__":
    unittest.main()
