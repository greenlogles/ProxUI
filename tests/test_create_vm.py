#!/usr/bin/env python3
"""Tests for the /create form."""

import unittest
from unittest.mock import MagicMock, patch

from app import app as flask_app
from app import run_clone_job


class TestCreateForm(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        self.proxmox = MagicMock()
        for target, value in (
            ("app.config_file_exists", True),
            ("app.all_clusters", {"c": {}}),
            ("app.get_proxmox_connection", MagicMock(return_value=self.proxmox)),
            ("app.update_cluster_next_id", MagicMock()),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def submit(self, **fields):
        data = {
            "node": "node1",
            "vmid": "100",
            "name": "guest",
            "storage": "local-lvm",
            "disk_size": "8",
            **fields,
        }
        return self.client.post("/create", data=data)

    def flashes(self):
        with self.client.session_transaction() as session:
            return session.get("_flashes", [])

    def test_container_requires_os_template(self):
        self.submit(type="lxc", creation_method="blank")
        self.proxmox.nodes.return_value.lxc.create.assert_not_called()
        self.assertEqual(self.flashes()[0][0], "error")

    def test_container_is_created_from_os_template(self):
        self.submit(type="lxc", ostemplate="local:vztmpl/debian.tar.zst")
        params = self.proxmox.nodes.return_value.lxc.create.call_args.kwargs
        self.assertEqual(params["ostemplate"], "local:vztmpl/debian.tar.zst")

    def clone(self, **fields):
        self.proxmox.nodes.return_value.qemu.return_value.clone.post.return_value = "U"
        with patch("app.threading.Thread") as thread:
            self.submit(
                type="qemu", creation_method="template", template="9000", **fields
            )
        post = self.proxmox.nodes.return_value.qemu.return_value.clone.post
        return post.call_args.kwargs, thread.call_args.kwargs["args"][-1]

    def test_clone_keeps_template_values_when_blank(self):
        params, overrides = self.clone(storage="", disk_size="")
        self.assertEqual(params, {"newid": "100", "name": "guest", "full": 1})
        self.assertEqual(overrides, {})

    def test_clone_passes_overrides(self):
        params, overrides = self.clone(cores="4", memory="4096", bridge="vmbr1")
        self.assertEqual(params["storage"], "local-lvm")
        self.assertEqual(
            overrides,
            {"cores": 4, "memory": 4096, "disk_size": 8, "bridge": "vmbr1"},
        )

    def run_job(self, config, overrides):
        guest = self.proxmox.nodes.return_value.qemu.return_value
        guest.config.get.return_value = config
        guest.status.current.get.return_value = {}
        with patch("app.wait_for_task", return_value={"success": True}):
            run_clone_job("job", "node1", "node1", "100", "U", False, overrides)
        return guest

    def test_job_applies_overrides_and_grows_boot_disk(self):
        config = {
            "net0": "virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0,tag=5",
            "boot": "order=scsi0;ide2",
            "scsi0": "local-lvm:vm-100-disk-0,size=2252M",
            "ide2": "local-lvm:vm-100-cloudinit,media=cdrom",
        }
        guest = self.run_job(config, {"cores": 4, "bridge": "vmbr1", "disk_size": 8})
        guest.config.put.assert_called_once_with(
            agent="0",
            cores=4,
            net0="virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr1,tag=5",
        )
        guest.resize.put.assert_called_once_with(disk="scsi0", size="8G")

    def test_job_never_shrinks_a_disk(self):
        guest = self.run_job({"scsi0": "tank:disk,size=32G"}, {"disk_size": 8})
        guest.resize.put.assert_not_called()

    def test_container_gets_credentials_and_options(self):
        self.submit(
            type="lxc",
            ostemplate="local:vztmpl/debian.tar.zst",
            password="secret123",
            ssh_public_keys=" ssh-ed25519 AAAA ",
            unprivileged="1",
            start="1",
        )
        params = self.proxmox.nodes.return_value.lxc.create.call_args.kwargs
        self.assertEqual(params["password"], "secret123")
        self.assertEqual(params["ssh-public-keys"], "ssh-ed25519 AAAA")
        self.assertEqual((params["unprivileged"], params["start"]), (1, 1))

    def test_unchecked_options_are_off(self):
        self.submit(type="lxc", ostemplate="local:vztmpl/debian.tar.zst")
        params = self.proxmox.nodes.return_value.lxc.create.call_args.kwargs
        self.assertEqual((params["unprivileged"], params["start"]), (0, 0))
        self.assertNotIn("password", params)

    def test_new_vm_gets_vlan_cpu_and_start(self):
        self.submit(type="qemu", vlan="30", cpu_type="x86-64-v3", start="1")
        params = self.proxmox.nodes.return_value.qemu.create.call_args.kwargs
        self.assertEqual(params["net0"], "virtio,bridge=vmbr0,tag=30")
        self.assertEqual((params["cpu"], params["start"]), ("x86-64-v3", 1))

    def test_container_vlan(self):
        self.submit(type="lxc", ostemplate="local:vztmpl/d.tar.zst", vlan="5")
        params = self.proxmox.nodes.return_value.lxc.create.call_args.kwargs
        self.assertTrue(params["net0"].endswith(",tag=5"))

    def test_bad_vlan_creates_nothing(self):
        self.submit(type="qemu", vlan="5000")
        self.proxmox.nodes.return_value.qemu.create.assert_not_called()

    def test_clone_replaces_vlan_and_starts(self):
        config = {"net0": "virtio=AA,bridge=vmbr0,tag=5,firewall=1"}
        guest = self.run_job(config, {"vlan": 9, "start": True})
        self.assertEqual(
            guest.config.put.call_args.kwargs["net0"],
            "virtio=AA,bridge=vmbr0,firewall=1,tag=9",
        )
        guest.status.start.post.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
