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
        self.assertEqual(flashes[0][0], "success")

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


if __name__ == "__main__":
    unittest.main()
