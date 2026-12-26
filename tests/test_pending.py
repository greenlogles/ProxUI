#!/usr/bin/env python3
"""Tests for pending configuration changes."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app


class TestPending(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        self.proxmox = MagicMock()
        self.vm = self.proxmox.nodes.return_value.qemu.return_value
        for target, value in (
            ("app.config_file_exists", True),
            ("app.all_clusters", {"c": {}}),
            ("app.get_proxmox_connection", MagicMock(return_value=self.proxmox)),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def test_only_changed_settings_are_listed(self):
        self.vm.pending.get.return_value = [
            {"key": "cores", "value": 2, "pending": 4},
            {"key": "net1", "value": "x", "delete": 1},
            {"key": "memory", "value": 2048},
        ]
        items = self.client.get("/api/vm/node1/100/pending").get_json()
        self.assertEqual([i["key"] for i in items], ["cores", "net1"])

    def test_revert(self):
        url = "/api/vm/node1/100/pending"
        self.client.delete(url, json={"keys": ["cores", "net1"]})
        self.vm.config.put.assert_called_once_with(revert="cores,net1")

    def test_revert_refuses_bad_keys(self):
        for keys in ([], ["cores,memory"], [1]):
            response = self.client.delete(
                "/api/vm/node1/100/pending", json={"keys": keys}
            )
            self.assertEqual(response.status_code, 400)
        self.vm.config.put.assert_not_called()

    def test_detail_page_renders_with_the_card(self):
        self.vm.config.get.return_value = {"name": "web"}
        self.vm.status.current.get.return_value = {"status": "stopped"}
        response = self.client.get("/vm/node1/100")
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b"pendingChanges('node1', '100')", response.data.replace(b"&#39;", b"'")
        )


if __name__ == "__main__":
    unittest.main()
