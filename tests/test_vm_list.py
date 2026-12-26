#!/usr/bin/env python3
"""Tests for the VM list and its IP lookup."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app

IFACES = [
    {"name": "lo", "ip-addresses": [{"ip-address": "127.0.0.1"}]},
    {
        "name": "eth0",
        "ip-addresses": [
            {"ip-address": "10.0.0.5", "prefix": 24},
            {"ip-address": "fe80::1"},
        ],
    },
]


class TestVmIps(unittest.TestCase):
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

    def ips(self):
        return self.client.get("/api/vm/node1/100/ips").get_json()

    def test_container_addresses(self):
        nodes = self.proxmox.nodes.return_value
        nodes.qemu.return_value.status.current.get.side_effect = Exception("no")
        nodes.lxc.return_value.interfaces.get.return_value = IFACES
        self.assertEqual(self.ips(), ["10.0.0.5"])

    def test_agent_is_not_asked_when_disabled(self):
        vm = self.proxmox.nodes.return_value.qemu.return_value
        vm.config.get.return_value = {}
        self.assertEqual(self.ips(), [])
        vm.agent.get.assert_not_called()

    def test_backup_storages(self):
        self.proxmox.cluster.status.get.return_value = [
            {"type": "node", "name": "node1"}
        ]
        self.proxmox.nodes.return_value.storage.get.return_value = [
            {"storage": "nas", "content": "backup", "active": 1},
            {"storage": "local-lvm", "content": "images", "active": 1},
        ]
        with patch("app._any_proxmox", return_value=self.proxmox):
            storages = self.client.get("/api/backups/storages").get_json()
        self.assertEqual([s["storage"] for s in storages], ["nas"])


if __name__ == "__main__":
    unittest.main()
