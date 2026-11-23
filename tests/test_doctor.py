#!/usr/bin/env python3
"""Tests for doctor: report formatting and exit-code logic (no network)."""

import os
import sys
import unittest
from unittest import mock

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import doctor  # noqa: E402


class TestDoctor(unittest.TestCase):
    def test_report_formats_all_rows(self):
        rows = [("Python", doctor.OK, "3.13.0"),
                ("Plex", doctor.WARN, "not configured")]
        with mock.patch("builtins.print") as p:
            doctor.print_report(rows)
        out = "\n".join(str(c.args[0]) for c in p.call_args_list)
        self.assertIn("Python", out)
        self.assertIn("not configured", out)

    def test_exit_zero_when_core_passes(self):
        rows = [("Dependencies", doctor.OK, "ok"),
                ("ffmpeg", doctor.OK, "ok"),
                ("Kuwo", doctor.OK, "1"),
                ("Kugou", doctor.OK, "1"),
                ("Plex", doctor.WARN, "not configured")]
        with mock.patch.object(doctor, "run_checks", return_value=rows):
            with mock.patch("builtins.print"):
                doctor.main()  # should not raise

    def test_exit_one_on_core_failure(self):
        rows = [("Dependencies", doctor.FAIL, "missing pysocks"),
                ("Plex", doctor.WARN, "not configured")]
        with mock.patch.object(doctor, "run_checks", return_value=rows):
            with mock.patch("builtins.print"):
                with self.assertRaises(SystemExit) as ctx:
                    doctor.main()
        self.assertEqual(ctx.exception.code, 1)

    def test_plex_unconfigured_is_warn(self):
        with mock.patch.object(doctor, "PLEX_HOST", ""), \
             mock.patch.object(doctor, "PLEX_DIR", ""):
            label, status, _ = doctor.check_plex()
        self.assertEqual((label, status), ("Plex", doctor.WARN))

    def test_soulseek_credentials_presence(self):
        with mock.patch.dict(os.environ, {"SLSK_USERNAME": "u", "SLSK_PASSWORD": "p"}):
            self.assertEqual(doctor.check_soulseek()[1], doctor.OK)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(doctor.check_soulseek()[1], doctor.WARN)

    def test_proxy_credentials_redacted(self):
        red = doctor.redact_proxy("http://user:secret@127.0.0.1:7897")
        self.assertEqual(red, "http://***@127.0.0.1:7897")
        self.assertNotIn("secret", red)


if __name__ == "__main__":
    unittest.main()