import io
import os
import signal
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from adaptive_os.cli import build_parser, main, stopping


class CliTest(unittest.TestCase):
    def test_desktop_forwards_jev_env_file(self):
        desktop_main = Mock(return_value=0)
        with patch.dict('sys.modules', {'adaptive_os.desktop': SimpleNamespace(main=desktop_main)}):
            self.assertEqual(main(['desktop', '--data-dir', 'recordings', '--jev-env-file', '.env']), 0)
        desktop_main.assert_called_once_with(['--data-dir', 'recordings', '--jev-env-file', '.env'])

    def test_missing_desktop_extra_names_the_published_package(self):
        with patch.dict('sys.modules', {'adaptive_os.desktop': None}), \
                patch('sys.stderr', new=io.StringIO()) as errors:
            self.assertEqual(main(['desktop']), 1)
        self.assertIn('pip install "adaptive-os[desktop]"', errors.getvalue())

    def test_expected_commands_exist(self):
        for command in ("preflight", "calibrate", "run", "report", "cleanup"):
            with self.subTest(command=command):
                self.assertEqual(build_parser().parse_args([command]).command, command)

    def test_calibration_and_baseline_arguments(self):
        args = build_parser().parse_args(["calibrate", "--cpu", "auto", "--measurement-sec", "15"])
        self.assertEqual(args.measurement_sec, 15)
        args = build_parser().parse_args(["run", "--policy", "default", "--profile", "light",
                                         "--trials", "1", "--duration-sec", "20", "--smoke"])
        self.assertTrue(args.smoke)
        self.assertEqual(args.duration_sec, 20)

    def test_calibration_accepts_explicit_hardware_tuning_budgets(self):
        args = build_parser().parse_args(["calibrate", "--budgets-ms", "1", "2", "4", "8"])
        self.assertEqual(args.budgets_ms, [1, 2, 4, 8])

    def test_native_run_arguments(self):
        args = build_parser().parse_args(['native', 'run', '--protect', 'app-*firefox*', '--shadow',
                                          '--background', 'build.scope:Low', '--background', 'sync.service'])
        self.assertEqual((args.action, args.protect, args.background, args.shadow, args.overload_pct, args.recovery_pct),
                         ('run', 'app-*firefox*', ['build.scope:Low', 'sync.service'], True, 5, 1))

    def test_native_is_refused_off_linux(self):
        with patch('sys.platform', 'darwin'), patch('sys.stderr', new=io.StringIO()) as errors:
            self.assertEqual(main(['native', 'check']), 2)
        self.assertIn('Linux only', errors.getvalue())

    def test_native_hands_over_to_the_backend_on_linux(self):
        command = Mock(return_value=0)
        with patch('sys.platform', 'linux'), \
                patch.dict('sys.modules', {'adaptive_os.native_linux': SimpleNamespace(command=command)}):
            self.assertEqual(main(['native', 'restore']), 0)
        args, stop = command.call_args.args
        self.assertEqual(args.action, 'restore')
        self.assertFalse(stop.is_set())

    def test_native_failure_is_reported_as_exit_1(self):
        command = Mock(side_effect=RuntimeError('An adaptive-os native controller is already running'))
        with patch('sys.platform', 'linux'), patch('sys.stderr', new=io.StringIO()) as errors, \
                patch.dict('sys.modules', {'adaptive_os.native_linux': SimpleNamespace(command=command)}):
            self.assertEqual(main(['native', 'restore']), 1)
        self.assertIn('already running', errors.getvalue())

    def test_closing_the_terminal_requests_a_clean_stop(self):
        before = signal.getsignal(signal.SIGHUP)
        with stopping() as stop:
            self.assertNotEqual(signal.getsignal(signal.SIGHUP), before)  # guards the kill below
            os.kill(os.getpid(), signal.SIGHUP)
            self.assertTrue(stop.wait(1))
        self.assertEqual(signal.getsignal(signal.SIGHUP), before)


if __name__ == "__main__":
    unittest.main()
