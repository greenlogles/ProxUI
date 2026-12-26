#!/usr/bin/env python3
"""Tests for PCI and USB passthrough."""

import unittest
from unittest.mock import MagicMock, patch

import app


class TestPassthrough(unittest.TestCase):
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
        self.qemu = self.proxmox.nodes.return_value.qemu.return_value

    def add(self, config, **body):
        self.qemu.config.get.return_value = config
        return self.client.post("/api/vm/n/100/passthrough", json=body)

    def test_add_uses_the_first_free_slot(self):
        config = {"hostpci0": "host=01:00.0", "machine": "pc-q35-9.0"}
        response = self.add(
            config, kind="pci", source="device", id="0000:02:00.0", pcie=True
        )
        self.assertEqual(response.status_code, 200)
        self.qemu.config.put.assert_called_once_with(
            hostpci1="host=0000:02:00.0,pcie=1"
        )

    def test_add_mapping(self):
        self.add({}, kind="usb", source="mapping", id="dongle")
        self.qemu.config.put.assert_called_once_with(usb0="mapping=dongle")

    def test_rejects_injected_options_and_pcie_without_q35(self):
        for body in (
            {"kind": "pci", "source": "device", "id": "01:00.0,x-vga=1"},
            {"kind": "usb", "source": "device", "id": "spice"},
            {"kind": "pci", "source": "device", "id": "01:00.0", "pcie": True},
        ):
            self.assertEqual(self.add({}, **body).status_code, 400, body)
        self.qemu.config.put.assert_not_called()

    def test_listing_survives_a_denied_list(self):
        self.qemu.config.get.return_value = {"usb0": "host=1:2", "cores": 1}
        hardware = self.proxmox.nodes.return_value.hardware
        hardware.pci.get.side_effect = Exception("403 Forbidden")
        hardware.usb.get.return_value = [
            {"vendid": "046d", "prodid": "c52b", "product": "Receiver", "class": 0},
            {"vendid": "1d6b", "prodid": "0002", "class": 9},
        ]
        self.proxmox.cluster.mapping.pci.get.return_value = [{"id": "gpu"}]
        self.proxmox.cluster.mapping.usb.get.return_value = []
        data = self.client.get("/api/vm/n/100/passthrough").get_json()
        self.assertEqual([d["key"] for d in data["current"]], ["usb0"])
        self.assertEqual([d["id"] for d in data["usb"]], ["046d:c52b"])
        self.assertEqual(data["mappings"]["pci"], [{"id": "gpu"}])
        self.assertIn("PCI", data["warnings"][0])

    def test_remove_only_passthrough_keys(self):
        self.assertEqual(
            self.client.delete("/api/vm/n/100/passthrough/scsi0").status_code, 400
        )
        self.client.delete("/api/vm/n/100/passthrough/hostpci0")
        self.qemu.config.put.assert_called_once_with(delete="hostpci0")


if __name__ == "__main__":
    unittest.main()
