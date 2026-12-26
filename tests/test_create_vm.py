#!/usr/bin/env python3
"""Tests for the /create form."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app


class TestCreateForm(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        self.proxmox = MagicMock()
        for target, value in (
            ("app.config_file_exists", True),
            ("app.all_clusters", {"c": {}}),
            ("app.get_proxmox_connection", MagicMock(return_value=self.proxmox)),
            ("app.update_cluster_next_id", MagicMock()),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def submit(self, **fields):
        data = {
            "node": "node1",
            "vmid": "100",
            "name": "guest",
            "storage": "local-lvm",
            "disk_size": "8",
            **fields,
        }
        return self.client.post("/create", data=data)

    def flashes(self):
        with self.client.session_transaction() as session:
            return session.get("_flashes", [])

    def test_container_requires_os_template(self):
        self.submit(type="lxc", creation_method="blank")
        self.proxmox.nodes.return_value.lxc.create.assert_not_called()
        self.assertEqual(self.flashes()[0][0], "error")

    def test_container_is_created_from_os_template(self):
        self.submit(type="lxc", ostemplate="local:vztmpl/debian.tar.zst")
        params = self.proxmox.nodes.return_value.lxc.create.call_args.kwargs
        self.assertEqual(params["ostemplate"], "local:vztmpl/debian.tar.zst")


if __name__ == "__main__":
    unittest.main()
