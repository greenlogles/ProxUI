#!/usr/bin/env python3
"""Tests for cloning VMs and containers."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app


class TestClone(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        self.proxmox = MagicMock()
        for target, value in (
            ("app.config_file_exists", True),
            ("app.all_clusters", {"c": {}}),
            ("app.get_proxmox_connection", MagicMock(return_value=self.proxmox)),
            ("app.update_cluster_next_id", MagicMock()),
            ("app.threading.Thread", MagicMock()),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def clone(self, vm_type, **data):
        nodes = self.proxmox.nodes.return_value
        if vm_type == "lxc":
            nodes.qemu.return_value.status.current.get.side_effect = Exception("no")
        post = getattr(nodes, vm_type).return_value.clone.post
        post.return_value = "UPID:x"
        response = self.client.post(
            "/api/vm/node1/100/clone", json={"name": "copy", "vmid": 200, **data}
        )
        self.assertEqual(response.status_code, 200)
        return post.call_args.kwargs

    def test_clone_container_uses_hostname(self):
        params = self.clone("lxc", target_storage="tank")
        self.assertEqual(
            params, {"newid": 200, "hostname": "copy", "full": 1, "storage": "tank"}
        )

    def test_linked_clone_ignores_target_storage(self):
        params = self.clone("qemu", clone_type="linked", target_storage="tank")
        self.assertEqual(params, {"newid": 200, "name": "copy", "full": 0})


if __name__ == "__main__":
    unittest.main()
