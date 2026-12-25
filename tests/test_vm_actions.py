#!/usr/bin/env python3
"""Tests for the /vm/<node>/<vmid>/<action> route."""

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


class TestVmActions(unittest.TestCase):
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

    def test_reboot_container(self):
        proxmox, guest = proxmox_with_guest("lxc")
        flashes = self.post(proxmox, "reboot")
        guest.status.reboot.post.assert_called_once_with()
        self.assertEqual(flashes[0][0], "info")

    def test_reset_is_refused_for_container(self):
        proxmox, guest = proxmox_with_guest("lxc")
        flashes = self.post(proxmox, "reset")
        guest.status.reset.post.assert_not_called()
        self.assertEqual(flashes[0][0], "error")

    def test_reboot_vm(self):
        proxmox, guest = proxmox_with_guest("qemu")
        self.post(proxmox, "reboot")
        guest.status.reboot.post.assert_called_once_with()
        guest.status.reset.post.assert_not_called()

    def test_reset_vm(self):
        proxmox, guest = proxmox_with_guest("qemu")
        self.post(proxmox, "reset")
        guest.status.reset.post.assert_called_once_with()

    def test_suspend_hibernate_resume(self):
        proxmox, guest = proxmox_with_guest("qemu")
        self.post(proxmox, "suspend")
        self.post(proxmox, "hibernate")
        self.post(proxmox, "resume")
        self.assertEqual(
            [c.kwargs for c in guest.status.suspend.post.call_args_list],
            [{}, {"todisk": 1}],
        )
        guest.status.resume.post.assert_called_once_with()

    def test_paused_vm_is_not_reported_as_running(self):
        proxmox, guest = proxmox_with_guest("qemu")
        guest.status.current.get.return_value = {
            "status": "running",
            "qmpstatus": "paused",
        }
        with patch("app.get_proxmox_connection", return_value=proxmox):
            response = self.client.get("/api/vm/node1/100/status")
        self.assertEqual(response.get_json()["status"], "paused")

    def test_convert_to_template(self):
        for vm_type in ("qemu", "lxc"):
            proxmox, guest = proxmox_with_guest(vm_type)
            self.post(proxmox, "template")
            guest.template.post.assert_called_once_with()

    def test_task_is_handed_to_the_browser(self):
        proxmox, guest = proxmox_with_guest("qemu")
        upid = "UPID:node1:0000AAAA:00BBBBBB:6700CCCC:qmstart:100:root@pam:"
        guest.status.start.post.return_value = upid
        flashes = self.post(proxmox, "start")
        self.assertEqual(flashes[0], ("info", "VM 100: start requested"))
        self.assertEqual(flashes[1][0], "watch")
        self.assertIn(upid, flashes[1][1])

    def test_task_status_reports_failure(self):
        proxmox, _ = proxmox_with_guest("qemu")
        proxmox.nodes.return_value.tasks.return_value.status.get.return_value = {
            "status": "stopped",
            "exitstatus": "start failed",
        }
        upid = "UPID:node1:0000AAAA:00BBBBBB:6700CCCC:qmstart:100:root@pam:"
        with patch("app.get_proxmox_connection", return_value=proxmox):
            response = self.client.get(f"/api/task-status/{upid}")
        self.assertEqual(
            response.get_json(), {"running": False, "exitstatus": "start failed"}
        )

    def post_json(self, proxmox, action):
        with patch("app.get_proxmox_connection", return_value=proxmox):
            return self.client.post(
                f"/vm/node1/100/{action}", headers={"Accept": "application/json"}
            )

    def test_in_page_action_returns_the_task(self):
        proxmox, guest = proxmox_with_guest("qemu")
        upid = "UPID:node1:0000AAAA:00BBBBBB:6700CCCC:qmstart:100:root@pam:"
        guest.status.start.post.return_value = upid
        body = self.post_json(proxmox, "start").get_json()
        self.assertEqual(body["message"], "VM 100: start requested")
        self.assertEqual(body["task"]["upid"], upid)

    def test_in_page_action_returns_errors(self):
        proxmox, guest = proxmox_with_guest("qemu")
        guest.status.start.post.side_effect = Exception("no quorum")
        response = self.post_json(proxmox, "start")
        self.assertEqual(response.status_code, 400)
        self.assertIn("no quorum", response.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
