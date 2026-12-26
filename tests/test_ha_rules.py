#!/usr/bin/env python3
"""Tests for the cluster HA overview and HA rules."""

import unittest
from unittest.mock import MagicMock, patch

import app


class TestHaRules(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()
        self.proxmox = MagicMock()
        for patcher in (
            patch("app._any_live_connection", return_value=self.proxmox),
            patch("app.config_file_exists", True),
            patch("app.all_clusters", {"c": {}}),
            patch("app.cluster_nodes", [{"name": "a"}, {"name": "b"}]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ha = self.proxmox.cluster.ha
        self.ha.status.current.get.return_value = [
            {"type": "quorum", "id": "quorum", "status": "OK"},
            {"type": "service", "sid": "vm:100", "node": "a", "state": "started"},
        ]
        self.ha.resources.get.return_value = [{"sid": "vm:100"}]
        self.proxmox.cluster.resources.get.return_value = [
            {"type": "qemu", "vmid": 100, "name": "web", "node": "a"}
        ]
        self.ha.rules.get.return_value = [
            {
                "rule": "r1",
                "type": "node-affinity",
                "resources": "vm:100,ct:101",
                "nodes": "a:2,b",
                "strict": 1,
            }
        ]

    def test_overview(self):
        data = self.client.get("/api/cluster/ha").get_json()
        self.assertEqual(data["status"], [{"id": "quorum", "status": "OK"}])
        self.assertEqual(data["resources"][0]["name"], "web")
        self.assertEqual(data["resources"][0]["state"], "started")
        rule = data["rules"][0]
        self.assertEqual(rule["resources"], ["vm:100", "ct:101"])
        self.assertEqual(
            rule["nodes"],
            [{"name": "a", "priority": "2"}, {"name": "b", "priority": ""}],
        )
        self.assertTrue(rule["strict"])

    def test_overview_without_rules_support(self):
        self.ha.rules.get.side_effect = Exception("501 Not Implemented")
        data = self.client.get("/api/cluster/ha").get_json()
        self.assertFalse(data["rulesSupported"])
        self.assertEqual(len(data["resources"]), 1)

    def test_create_node_rule(self):
        body = {
            "rule": "web-nodes",
            "type": "node-affinity",
            "affinity": "positive",
            "resources": ["vm:100"],
            "nodes": [{"name": "a", "priority": "2"}, {"name": "b"}],
        }
        response = self.client.post("/api/cluster/ha/rules", json=body)
        self.assertEqual(response.status_code, 200)
        self.ha.rules.post.assert_called_once_with(
            rule="web-nodes",
            type="node-affinity",
            resources="vm:100",
            nodes="a:2,b",
            strict=0,
        )

    def test_rejects_incomplete_rules(self):
        base = {"rule": "r2", "type": "resource-affinity", "affinity": "negative"}
        node_rule = {"rule": "r2", "type": "node-affinity", "affinity": "positive"}
        for body in (
            {**base, "resources": ["vm:100"]},
            {**base, "resources": ["vm:100", "vm:101,ct:5"]},
            {**base, "rule": "../x", "resources": ["vm:100", "vm:101"]},
            {**node_rule, "resources": ["vm:100"]},
            {**node_rule, "resources": ["vm:100"], "nodes": [{"name": "zz"}]},
        ):
            response = self.client.post("/api/cluster/ha/rules", json=body)
            self.assertEqual(response.status_code, 400, body)
        self.ha.rules.post.assert_not_called()

    def test_edit_clears_comment(self):
        endpoint = self.ha.rules.return_value
        endpoint.get.return_value = {"comment": "old"}
        self.client.put(
            "/api/cluster/ha/rules/r1",
            json={
                "type": "resource-affinity",
                "affinity": "negative",
                "resources": ["vm:100", "vm:101"],
                "comment": "",
                "digest": "d",
            },
        )
        endpoint.put.assert_called_once_with(
            type="resource-affinity",
            affinity="negative",
            resources="vm:100,vm:101",
            delete="comment",
            digest="d",
        )

    def test_toggle_sends_only_the_flag(self):
        self.client.put(
            "/api/cluster/ha/rules/r1", json={"type": "node-affinity", "disable": True}
        )
        self.ha.rules.return_value.put.assert_called_once_with(
            type="node-affinity", disable=1
        )


if __name__ == "__main__":
    unittest.main()
