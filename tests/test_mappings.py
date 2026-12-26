#!/usr/bin/env python3
"""Tests for PCI/USB resource mappings."""

import unittest
from unittest.mock import MagicMock, patch

import app

GPU_A = "id=10de:1c82,iommugroup=1,node=a,path=0000:01:00.0,subsystem-id=1043:8613"
GPU_B = "id=10de:1c82,node=b,path=0000:01:00.0"


class TestMappings(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()
        self.proxmox = MagicMock()
        nodes = [{"name": "a", "status": "online"}, {"name": "b", "status": "offline"}]
        for patcher in (
            patch("app._any_live_connection", return_value=self.proxmox),
            patch("app.get_proxmox_connection", return_value=self.proxmox),
            patch("app.config_file_exists", True),
            patch("app.all_clusters", {"c": {}}),
            patch("app.cluster_nodes", nodes),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        hardware = self.proxmox.nodes.return_value.hardware
        hardware.pci.get.return_value = [
            {
                "id": "0000:01:00.0",
                "vendor": "0x10de",
                "device": "0x1c82",
                "subsystem_vendor": "0x1043",
                "subsystem_device": "0x8613",
                "iommugroup": 1,
            }
        ]
        hardware.usb.get.return_value = [
            {"vendid": "1d6b", "prodid": "0002", "class": 9},
            {"vendid": "1a86", "prodid": "7523", "class": 0},
        ]
        self.pci = self.proxmox.cluster.mapping.pci
        self.usb = self.proxmox.cluster.mapping.usb
        self.pci.get.return_value = []
        self.usb.get.return_value = []

    def send(self, method, **body):
        return self.client.open("/api/cluster/mappings", method=method, json=body)

    def test_list(self):
        self.pci.get.return_value = [{"id": "gpu", "map": [GPU_A, GPU_B]}]
        data = self.client.get("/api/cluster/mappings").get_json()
        self.assertEqual([e["node"] for e in data["entries"]], ["a", "b"])
        self.assertEqual(data["entries"][0]["path"], "0000:01:00.0")
        self.assertEqual(data["nodes"], ["a"])

    def test_create_uses_details_reported_by_the_node(self):
        response = self.send(
            "POST", kind="pci", mapping="gpu", node="a", device="0000:01:00.0"
        )
        self.assertEqual(response.status_code, 200)
        self.pci.post.assert_called_once_with(id="gpu", map=[GPU_A])
        self.send("POST", kind="usb", mapping="serial", node="a", device="1a86:7523")
        self.usb.post.assert_called_once_with(id="serial", map=["id=1a86:7523,node=a"])

    def test_add_to_existing_keeps_other_nodes(self):
        self.pci.get.return_value = [{"id": "gpu", "map": [GPU_B], "digest": "d"}]
        self.send("POST", kind="pci", mapping="gpu", node="a", device="0000:01:00.0")
        self.pci.return_value.put.assert_called_once_with(
            map=[GPU_B, GPU_A], digest="d"
        )
        self.pci.post.assert_not_called()

    def test_rejects_unknown_device_duplicate_and_bad_name(self):
        self.pci.get.return_value = [{"id": "gpu", "map": [GPU_A]}]
        body = {"kind": "pci", "mapping": "gpu", "node": "a"}
        self.assertEqual(
            self.send("POST", **body, device="0000:09:00.0").status_code, 404
        )
        self.assertEqual(
            self.send("POST", **body, device="0000:01:00.0").status_code, 400
        )
        self.assertEqual(self.send("POST", kind="pci", mapping="../x").status_code, 400)
        self.pci.return_value.put.assert_not_called()

    def test_remove_entry_then_whole_mapping(self):
        self.pci.get.return_value = [{"id": "gpu", "map": [GPU_A, GPU_B]}]
        self.send("DELETE", kind="pci", mapping="gpu", raw=GPU_A)
        self.pci.return_value.put.assert_called_once_with(map=[GPU_B])
        self.pci.return_value.delete.assert_not_called()

        self.pci.get.return_value = [{"id": "gpu", "map": [GPU_B]}]
        self.send("DELETE", kind="pci", mapping="gpu", raw=GPU_B)
        self.pci.return_value.delete.assert_called_once_with()
        stale = self.send("DELETE", kind="pci", mapping="gpu", raw=GPU_A)
        self.assertEqual(stale.status_code, 404)


if __name__ == "__main__":
    unittest.main()
