#!/usr/bin/env python3
"""Tests for stopping a running Proxmox task."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app

UPID = "UPID:node1:0000AAAA:00BBBBBB:6700CCCC:qmclone:100:root@pam:"


class TestStopTask(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        self.proxmox = MagicMock()
        self.connect = MagicMock(return_value=self.proxmox)
        for target, value in (
            ("app.config_file_exists", True),
            ("app.all_clusters", {"c": {}}),
            ("app.get_proxmox_connection", self.connect),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def test_stop_task_on_its_node(self):
        response = self.client.delete(f"/api/activity/{UPID}")
        self.assertEqual(response.status_code, 200)
        self.connect.assert_called_with("node1", auto_renew=True)
        self.proxmox.nodes.return_value.tasks.assert_called_with(UPID)
        self.proxmox.nodes.return_value.tasks.return_value.delete.assert_called_once()

    def test_job_ids_are_refused(self):
        response = self.client.delete("/api/activity/abc123")
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
