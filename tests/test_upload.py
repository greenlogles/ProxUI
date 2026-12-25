#!/usr/bin/env python3
"""Tests for uploading ISOs and templates."""

import io
import unittest
from unittest.mock import MagicMock, patch

from werkzeug.formparser import parse_form_data

from app import _MultipartStream
from app import app as flask_app


class TestMultipartStream(unittest.TestCase):
    def test_body_parses_and_has_the_declared_length(self):
        data = bytes(range(256)) * 5000
        stream = _MultipartStream("iso", "a.iso", io.BytesIO(data))
        declared = len(stream)
        body = b"".join(iter(lambda: stream.read(8192), b""))
        self.assertEqual(len(body), declared)
        self.assertLess(body.index(b'name="content"'), body.index(b'name="filename"'))

        _, form, files = parse_form_data(
            {
                "REQUEST_METHOD": "POST",
                "CONTENT_TYPE": stream.content_type,
                "CONTENT_LENGTH": str(declared),
                "wsgi.input": io.BytesIO(body),
            }
        )
        self.assertEqual(form["content"], "iso")
        self.assertEqual(files["filename"].filename, "a.iso")
        self.assertEqual(files["filename"].read(), data)


class TestUploadRoute(unittest.TestCase):
    def setUp(self):
        flask_app.config["TESTING"] = True
        self.upload = MagicMock(return_value="UPID:x")
        for target, value in (
            ("app.config_file_exists", True),
            ("app.all_clusters", {"c": {}}),
            ("app.get_proxmox_connection", MagicMock()),
            ("app._upload_to_storage", self.upload),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = flask_app.test_client()

    def post(self, filename, content="iso", storage="local"):
        return self.client.post(
            f"/api/node/node1/storage/{storage}/upload",
            data={"content": content, "file": (io.BytesIO(b"x"), filename)},
        )

    def test_upload(self):
        self.assertEqual(self.post("debian.iso").get_json()["task"], "UPID:x")
        self.assertEqual(self.upload.call_args.args[1:3], ("node1", "local"))

    def test_wrong_type_or_name_is_refused(self):
        for filename, content in (
            ("x.exe", "iso"),
            ('a".iso', "iso"),
            ("a.iso", "vztmpl"),
            ("a.iso", "backup"),
        ):
            self.assertEqual(self.post(filename, content).status_code, 400)
        self.upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
