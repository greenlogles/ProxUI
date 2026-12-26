#!/usr/bin/env python3
"""Tests for job history surviving restarts."""

import os
import stat
import tempfile
import unittest

from app import JobQueue


class TestJobHistory(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "jobs.json")

    def restart(self):
        queue = JobQueue()
        queue.load(self.path)
        return queue

    def test_jobs_survive_a_restart_without_their_params(self):
        queue = self.restart()
        done = queue.create_job("clone", "Clone", {"ci_password": "hunter2"})
        queue.add_step(done, "copying")
        queue.set_completed(done, {"vmid": 1})

        with open(self.path) as f:
            self.assertNotIn("hunter2", f.read())
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        job = self.restart().get_job(done)
        self.assertEqual((job["status"], job["result"]), ("completed", {"vmid": 1}))

    def test_unfinished_job_is_marked_failed(self):
        queue = self.restart()
        job_id = queue.create_job("clone", "Clone", {})
        queue.set_running(job_id)
        job = self.restart().get_job(job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("restart", job["error"])

    def test_deleted_jobs_stay_deleted(self):
        queue = self.restart()
        job_id = queue.create_job("clone", "Clone", {})
        queue.delete_job(job_id)
        self.assertEqual(self.restart().get_all_jobs(), [])

    def test_damaged_file_is_ignored(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(self.restart().get_all_jobs(), [])


if __name__ == "__main__":
    unittest.main()
