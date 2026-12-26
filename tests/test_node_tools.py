#!/usr/bin/env python3
"""Tests for disk SMART, node services and the system log."""

import unittest
from unittest.mock import MagicMock, patch

import app


class TestNodeTools(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()
        self.proxmox = MagicMock()
        for patcher in (
            patch("app.get_proxmox_connection", return_value=self.proxmox),
            patch("app.config_file_exists", True),
            patch("app.all_clusters", {"c": {}}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_smart_accepts_only_device_paths(self):
        smart = self.proxmox.nodes.return_value.disks.smart.get
        smart.return_value = {"health": "PASSED"}
        ok = self.client.get("/api/node/n/disks/smart?disk=/dev/sda")
        self.assertEqual(ok.get_json(), {"health": "PASSED"})
        smart.assert_called_once_with(disk="/dev/sda")
        for bad in ("", "sda", "/etc/passwd", "/dev/../etc/passwd"):
            response = self.client.get(f"/api/node/n/disks/smart?disk={bad}")
            self.assertEqual(response.status_code, 400, bad)

    def test_essential_services_cannot_be_stopped(self):
        services = self.proxmox.nodes.return_value.services
        services.get.return_value = [{"service": "pveproxy"}, {"service": "cron"}]
        listed = self.client.get("/api/node/n/services").get_json()
        self.assertEqual(
            [(s["service"], s["stoppable"]) for s in listed],
            [("cron", True), ("pveproxy", False)],
        )
        response = self.client.post("/api/node/n/services/pveproxy/stop")
        self.assertEqual(response.status_code, 400)
        services.assert_not_called()

    def test_service_action(self):
        response = self.client.post("/api/node/n/services/cron/restart")
        self.assertEqual(response.status_code, 200)
        services = self.proxmox.nodes.return_value.services
        services.assert_called_once_with("cron")
        services.return_value.restart.post.assert_called_once_with()
        self.assertEqual(
            self.client.post("/api/node/n/services/cron/purge").status_code, 400
        )

    def test_journal_drops_cursors_and_clamps_lines(self):
        journal = self.proxmox.nodes.return_value.journal.get
        journal.return_value = ["s=start", "line one", "line two", "s=end"]
        response = self.client.get("/api/node/n/journal?lines=999999&service=sshd")
        self.assertEqual(response.get_json(), {"lines": ["line one", "line two"]})
        journal.assert_called_once_with(lastentries=2000, service="sshd")
        self.assertEqual(
            self.client.get("/api/node/n/journal?service=a;b").status_code, 400
        )


if __name__ == "__main__":
    unittest.main()
