#!/usr/bin/env python3
"""Tests for the /vm/<node>/<vmid>/<action> route: migration."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app


def proxmox_with_guest(vm_type):
    proxmox = MagicMock()
    guest = getattr(proxmox.nodes.return_value, vm_type).return_value
    if vm_type == "lxc":
        proxmox.nodes.return_value.qemu.return_value.config.get.side_effect = Exception(
            "Configuration file does not exist"
        )
    return proxmox, guest


class TestVmMigrate(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        for target, value in (
            ("app.config_file_exists", True),
            ("app.all_clusters", {"c": {}}),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def post(self, proxmox, action, data=None):
        with patch("app.get_proxmox_connection", return_value=proxmox):
            response = self.client.post(f"/vm/node1/100/{action}", data=data or {})
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session:
            return session.pop("_flashes", [])

    def migrate(self, vm_type, storage):
        proxmox, guest = proxmox_with_guest(vm_type)
        proxmox.nodes.return_value.tasks.get.return_value = []
        data = {"target_node": "node2", "target_storage": storage}
        self.post(proxmox, "migrate", data)
        return guest.migrate.post

    def test_migrate_vm_to_storage(self):
        self.migrate("qemu", "tank").assert_called_once_with(
            **{
                "target": "node2",
                "online": 1,
                "with-local-disks": 1,
                "targetstorage": "tank",
            }
        )

    def test_migrate_container_to_storage(self):
        self.migrate("lxc", "tank").assert_called_once_with(
            **{"target": "node2", "restart": 1, "target-storage": "tank"}
        )

    def test_migrate_keeping_storage(self):
        self.migrate("lxc", "").assert_called_once_with(target="node2", restart=1)

    def test_migrate_error_is_not_retried_without_storage(self):
        proxmox, guest = proxmox_with_guest("qemu")
        proxmox.nodes.return_value.tasks.get.return_value = []
        guest.migrate.post.side_effect = Exception("storage not available")
        data = {"target_node": "node2", "target_storage": "tank"}
        flashes = self.post(proxmox, "migrate", data)
        guest.migrate.post.assert_called_once()
        self.assertEqual(flashes[0][0], "error")


if __name__ == "__main__":
    unittest.main()
