#!/usr/bin/env python3
"""Tests for notes, tags, startup order and protection."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app


class TestGuestOptions(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        self.proxmox = MagicMock()
        for target, value in (
            ("app.config_file_exists", True),
            ("app.all_clusters", {"c": {}}),
            ("app.get_proxmox_connection", MagicMock(return_value=self.proxmox)),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def put(self, data):
        response = self.client.put("/api/vm/node1/100/config", json=data)
        self.assertEqual(response.status_code, 200)
        return self.proxmox.nodes.return_value.qemu.return_value.config.put

    def test_set_options(self):
        data = {"description": "db", "tags": "a;b", "startup": "order=1"}
        self.put({**data, "protection": 1}).assert_called_once_with(
            protection=1, **data
        )

    def test_empty_values_are_deleted(self):
        self.put({"description": "", "tags": ""}).assert_called_once_with(
            delete="description,tags"
        )


if __name__ == "__main__":
    unittest.main()
