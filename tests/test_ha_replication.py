#!/usr/bin/env python3
"""Tests for per-guest HA and replication."""

import unittest
from unittest.mock import MagicMock, patch

import app


class TestHaReplication(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()
        self.proxmox = MagicMock()
        for patcher in (
            patch("app.get_proxmox_connection", return_value=self.proxmox),
            patch("app.config_file_exists", True),
            patch("app.all_clusters", {"c": {}}),
            patch("app.cluster_nodes", [{"name": "a"}, {"name": "b"}]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        node = self.proxmox.nodes.return_value
        node.qemu.return_value.status.current.get.return_value = {"status": "running"}
        self.resources = self.proxmox.cluster.ha.resources
        self.resources.get.return_value = []
        self.replication = self.proxmox.cluster.replication
        self.replication.get.return_value = [
            {"id": "100-0", "guest": 100, "target": "b"},
            {"id": "101-0", "guest": 101, "target": "b"},
        ]

    def test_get_shows_only_this_guest(self):
        status = self.proxmox.nodes.return_value.replication.return_value.status
        status.get.return_value = {"last_sync": 5}
        data = self.client.get("/api/vm/a/100/ha").get_json()
        self.assertIsNone(data["resource"])
        self.assertEqual([j["id"] for j in data["jobs"]], ["100-0"])
        self.assertEqual(data["targets"], ["b"])

    def test_add_then_update_ha(self):
        url = "/api/vm/a/100/ha"
        self.client.put(url, json={"state": "started", "max_restart": "2"})
        self.resources.post.assert_called_once_with(
            sid="vm:100", state="started", max_restart=2
        )
        self.resources.get.return_value = [{"sid": "vm:100"}]
        self.client.put(url, json={"state": "stopped"})
        self.resources.return_value.put.assert_called_once_with(state="stopped")
        self.assertEqual(self.client.put(url, json={"state": "gone"}).status_code, 400)

    def test_container_uses_ct_sid(self):
        node = self.proxmox.nodes.return_value
        node.qemu.return_value.status.current.get.side_effect = Exception("no")
        node.lxc.return_value.status.current.get.return_value = {}
        self.client.delete("/api/vm/a/101/ha")
        self.resources.assert_called_once_with("ct:101")

    def test_new_job_takes_a_free_id(self):
        response = self.client.post("/api/vm/a/100/replication", json={"target": "b"})
        self.assertEqual(response.status_code, 200)
        self.replication.post.assert_called_once_with(
            id="100-1", target="b", type="local", schedule="*/15"
        )
        for target in ("a", "nowhere"):
            response = self.client.post(
                "/api/vm/a/100/replication", json={"target": target}
            )
            self.assertEqual(response.status_code, 400)

    def test_job_actions_stay_within_the_guest(self):
        base = "/api/vm/a/100/replication"
        self.assertEqual(self.client.delete(f"{base}/101-0").status_code, 400)
        self.replication.assert_not_called()
        self.client.put(f"{base}/100-0", json={"disable": True})
        self.replication.return_value.put.assert_called_once_with(disable=1)
        self.assertEqual(self.client.post(f"{base}/100-0/run").status_code, 200)
        job = self.proxmox.nodes.return_value.replication.return_value
        job.schedule_now.post.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
