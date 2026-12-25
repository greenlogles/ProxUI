#!/usr/bin/env python3
"""Tests for moving disks between storages."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app


class TestMoveDisk(unittest.TestCase):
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

    def move(self, key, **data):
        url = f"/api/vm/node1/100/disks/{key}/move"
        return self.client.post(url, json=data)

    def test_move_vm_disk(self):
        self.move("scsi0", storage="tank", delete_source=True)
        post = self.proxmox.nodes.return_value.qemu.return_value.move_disk.post
        post.assert_called_once_with(disk="scsi0", storage="tank", delete=1)

    def test_move_container_volume(self):
        nodes = self.proxmox.nodes.return_value
        nodes.qemu.return_value.status.current.get.side_effect = Exception("no")
        self.move("rootfs", storage="tank")
        post = nodes.lxc.return_value.move_volume.post
        post.assert_called_once_with(volume="rootfs", storage="tank")

    def test_storage_is_required(self):
        self.assertEqual(self.move("scsi0").status_code, 400)


if __name__ == "__main__":
    unittest.main()
