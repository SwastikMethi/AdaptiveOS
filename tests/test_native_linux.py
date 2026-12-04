"""Native Linux backend against a fake systemd user manager and a temporary cgroup tree."""
from contextlib import redirect_stderr, redirect_stdout
from fnmatch import fnmatchcase
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest

from adaptive_os import native_linux
from adaptive_os.native_linux import Host

MANAGER = '/user.slice/user-1000.slice/user@1000.service'
PRESSURE = 'some avg10=0.00 avg60=0.00 avg300=0.00 total={}\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n'
CPUS = 4
MACHINE = 5_000_000 * CPUS  # CPU microseconds the whole machine offers in one five-second window


class Ticks:
    """Stop event and clock in one: each wait() plays the next scripted window, then time moves on."""
    def __init__(self, steps):
        self.steps, self.now = list(steps), 0.
        self.stopped = not self.steps

    def clock(self):
        return self.now

    def is_set(self):
        return self.stopped

    def wait(self, timeout):
        if not self.steps:
            self.stopped = True
            return True
        self.now += self.steps.pop(0)() or timeout  # a step may return its own elapsed seconds
        return False


class FakeSystemd:
    """`systemctl --user` answered from a cgroup tree that set-property edits, as the kernel would."""
    def __init__(self, root):
        self.root = Path(root)
        self.units, self.calls, self.obey, self.on_write, self.refuse = {}, [], True, None, 0
        self.reset_lag, self.timers = 0, []
        group = self.root / MANAGER.lstrip('/')
        group.mkdir(parents=True)
        (self.root / 'cgroup.controllers').write_text('cpuset cpu io memory pids\n')
        (group / 'cgroup.controllers').write_text('cpu memory pids\n')
        (group / 'cpu.pressure').write_text(PRESSURE.format(0))

    def group(self, name):
        return self.root / self.units[name]['cgroup'].lstrip('/')

    def add(self, name, parent='app.slice', setting=''):
        self.units[name] = {'identity': name + '-1', 'cgroup': f'{MANAGER}/{parent}/{name}', 'setting': setting}
        self.group(name).mkdir(parents=True, exist_ok=True)
        (self.group(name) / 'cpu.stat').write_text('usage_usec 0\nuser_usec 0\nsystem_usec 0\n')
        (self.group(name) / 'cpu.pressure').write_text(PRESSURE.format(0))
        if setting:
            (self.group(name) / 'cpu.weight').write_text(setting + '\n')

    def weight(self, name):
        file = self.group(name) / 'cpu.weight'
        return int(file.read_text()) if file.exists() else None

    def burn(self, name, cpu=0, stalled=0):
        usage = int((self.group(name) / 'cpu.stat').read_text().split()[1]) + cpu
        (self.group(name) / 'cpu.stat').write_text(f'usage_usec {usage}\nuser_usec {usage}\nsystem_usec 0\n')
        total = int((self.group(name) / 'cpu.pressure').read_text().split('total=')[1].split()[0]) + stalled
        (self.group(name) / 'cpu.pressure').write_text(PRESSURE.format(total))

    def set_properties(self):
        return [call[-1] for call in self.calls if call[0] == 'set-property']

    def __call__(self, arguments):
        self.calls.append(list(arguments))
        if arguments[0] == 'show':
            patterns = arguments[arguments.index('--') + 1:] if '--' in arguments else []
            if not patterns:
                return f'ControlGroup={MANAGER}\nVersion=255\n'
            blocks = []
            for pattern in patterns:
                names = [name for name in self.units if fnmatchcase(name, pattern)]
                if not names and not set('*?[') & set(pattern):
                    blocks.append(f'Id={pattern}\nLoadState=not-found\nActiveState=inactive\n'
                                  'InvocationID=\nControlGroup=\nCPUWeight=[not set]')
                for name in names:
                    unit = self.units[name]
                    active = unit.get('active', True)  # a stopped unit-file service stays loaded, without a cgroup
                    blocks.append(f'Id={name}\nLoadState=loaded\nActiveState={"active" if active else "inactive"}\n'
                                  f'InvocationID={unit["identity"]}\nControlGroup={unit["cgroup"] if active else ""}\n'
                                  f'CPUWeight={unit["setting"] or "[not set]"}')
            return '\n\n'.join(blocks) + '\n'
        if arguments[0] == 'set-property':
            name, value = arguments[-2], arguments[-1].partition('=')[2]
            if self.refuse:
                self.refuse -= 1
                raise RuntimeError(f'systemctl --user failed: Unit {name} not loaded.')
            if self.on_write:
                self.on_write()
            self.units[name]['setting'] = value

            def apply():
                if value:
                    (self.group(name) / 'cpu.weight').write_text(value + '\n')
                else:
                    (self.group(name) / 'cpu.weight').unlink(missing_ok=True)
            if self.obey and self.units[name].get('active', True):
                if self.reset_lag and not value:
                    # Real systemd answers first and switches the cpu controller off a moment later.
                    self.timers.append(threading.Timer(self.reset_lag, apply))
                    self.timers[-1].start()
                else:
                    apply()
            return ''
        raise AssertionError(f'unexpected systemctl call: {arguments}')


class NativeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.systemd = FakeSystemd(root / 'cgroup')
        self.addCleanup(lambda: [timer.join() for timer in self.systemd.timers])
        for name in ('front.scope', 'low.scope', 'high.scope'):
            self.systemd.add(name)
        self.host = Host(run=self.systemd, root=root / 'cgroup', runtime=root / 'run', settle=.3)
        self.journal = root / 'run' / 'native.json'


class ResourceCommandTest(NativeCase):
    def test_cli_defaults_to_cpu_and_dispatches_memory(self):
        from unittest.mock import patch
        from adaptive_os.cli import build_parser
        parser = build_parser()
        self.assertEqual(parser.parse_args(['native', 'check']).resource, 'cpu')
        args = parser.parse_args(['native', 'check', '--resource', 'memory', '--memory-slice', 'work.slice'])
        self.assertEqual(args.memory_slice, 'work.slice')
        with patch('adaptive_os.native_memory.command', return_value=0) as command:
            stop = threading.Event()
            self.assertEqual(native_linux.command(args, stop, self.host), 0)
            command.assert_called_once_with(args, stop, self.host, None)


class HostTest(NativeCase):
    def test_supported_session_has_no_unmet_prerequisites(self):
        self.assertEqual(self.host.check(), [])

    def test_missing_cpu_delegation_is_reported_with_its_remedy(self):
        (self.systemd.root / MANAGER.lstrip('/') / 'cgroup.controllers').write_text('memory pids\n')
        problems = self.host.check()
        self.assertEqual(len(problems), 1)
        self.assertIn('Delegate=', problems[0])

    def test_protect_pattern_must_match_exactly_one_unit(self):
        with self.assertRaisesRegex(ValueError, 'matched 3 active units'):
            self.host.resolve('*.scope', ['low.scope'])
        with self.assertRaisesRegex(ValueError, 'matched 0 active units'):
            self.host.resolve('missing.scope', ['low.scope'])

    def test_backgrounds_keep_importance_and_a_quarter_of_their_own_weight(self):
        self.systemd.add('heavy.scope', setting='200')
        front, backgrounds = self.host.resolve('front.scope', ['low.scope:Low', 'heavy.scope'])
        self.assertEqual(front['unit'], 'front.scope')
        self.assertEqual([(row['unit'], row['importance'], row['setting'], row['lowered']) for row in backgrounds],
                         [('low.scope', 'Low', '', 25), ('heavy.scope', 'Normal', '200', 50)])

    def test_background_must_compete_with_the_protected_unit(self):
        self.systemd.add('tab.scope', parent='app.slice/terminal.slice')
        with self.assertRaisesRegex(ValueError, 'terminal.slice'):
            self.host.resolve('front.scope', ['tab.scope'])
        self.systemd.units['app.slice'] = {'identity': 'app-1', 'cgroup': MANAGER + '/app.slice', 'setting': ''}
        with self.assertRaisesRegex(ValueError, 'contains the protected unit'):
            self.host.resolve('front.scope', ['app.slice'])
        # The slice beside the protected unit is the thing to name instead.
        self.systemd.add('terminal.slice')
        _, backgrounds = self.host.resolve('front.scope', ['terminal.slice:Low'])
        self.assertEqual(backgrounds[0]['unit'], 'terminal.slice')

    def test_background_set_is_one_to_seven_units(self):
        with self.assertRaisesRegex(ValueError, 'matched no'):
            self.host.resolve('front.scope', ['nothing*'])
        for index in range(8):
            self.systemd.add(f'batch{index}.scope')
        with self.assertRaisesRegex(ValueError, 'at most 7'):
            self.host.resolve('front.scope', ['batch*.scope'])

    def test_second_controller_is_refused(self):
        first = self.host.lock()
        self.addCleanup(first.close)
        with self.assertRaisesRegex(RuntimeError, 'already running'):
            Host(run=self.systemd, root=self.host.root, runtime=self.host.runtime).lock()

    def test_leftovers_restore_only_units_still_at_our_value(self):
        self.journal.parent.mkdir()
        self.journal.write_text(json.dumps({name: {'setting': '', 'lowered': 25}
                                            for name in ('low.scope', 'high.scope', 'gone.scope')}))
        for name, value in (('low.scope', '25'), ('high.scope', '50')):  # someone else moved high.scope to 50
            self.systemd.units[name]['setting'] = value
            (self.systemd.group(name) / 'cpu.weight').write_text(value + '\n')
        self.assertEqual(self.host.restore(), [])
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight='])
        self.assertIsNone(self.systemd.weight('low.scope'))
        self.assertEqual(self.systemd.weight('high.scope'), 50)
        self.assertFalse(self.journal.exists())

    def test_stopped_service_still_gets_its_setting_back(self):
        # A unit-file service keeps our runtime override after it stops; left alone it would restart lowered.
        self.journal.parent.mkdir()
        self.journal.write_text(json.dumps({'low.scope': {'setting': '', 'lowered': 25}}))
        self.systemd.units['low.scope'].update(setting='25', active=False)
        self.assertEqual(self.host.restore(), [])
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight='])
        self.assertFalse(self.journal.exists())

    def test_failed_restore_stays_recorded_for_the_next_attempt(self):
        self.journal.parent.mkdir()
        self.journal.write_text(json.dumps({'low.scope': {'setting': '', 'lowered': 25}}))
        self.systemd.units['low.scope']['setting'] = '25'
        (self.systemd.group('low.scope') / 'cpu.weight').write_text('25\n')
        self.systemd.obey = False  # systemd accepts the property but the kernel weight does not move
        self.assertEqual(self.host.restore(), ['low.scope'])
        self.assertIn('low.scope', json.loads(self.journal.read_text()))
        self.systemd.obey = True
        self.assertEqual(self.host.restore(), [])
        self.assertIsNone(self.systemd.weight('low.scope'))
        self.assertFalse(self.journal.exists())

    def test_recovery_never_writes_to_replacement_with_same_name_and_weight(self):
        _, backgrounds = self.host.resolve('front.scope', ['low.scope'])
        self.assertTrue(self.host.lower(backgrounds[0]))
        self.systemd.units['low.scope']['identity'] = 'replacement'
        self.assertEqual(self.host.restore(), ['low.scope'])
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25'])
        self.assertIn('low.scope', self.host.recorded())

    def test_ui_selection_rejects_a_restarted_unit(self):
        picked = {row['unit']: row['identity'] for row in self.host.active_units()}
        self.systemd.units['front.scope']['identity'] = 'replacement'
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.host.resolve('front.scope', ['low.scope'], expected={
                name: picked[name] for name in ('front.scope', 'low.scope')})


class ControlTest(NativeCase):
    def control(self, *steps, shadow=False):
        args = SimpleNamespace(protect='front.scope', background=['low.scope:Low', 'high.scope:High'],
                               shadow=shadow, overload_pct=5, recovery_pct=1)
        ticks, self.lines = Ticks(steps), []
        return native_linux.run(args, ticks, host=self.host, clock=ticks.clock, cpus=CPUS,
                                emit=lambda line: self.lines.append(json.loads(line)))

    def stalled(self):  # the protected app waits for a CPU a fifth of the time while both backgrounds burn
        self.systemd.burn('front.scope', cpu=1_000_000, stalled=1_000_000)
        self.systemd.burn('low.scope', cpu=MACHINE // 2)
        self.systemd.burn('high.scope', cpu=MACHINE // 4)

    def relieved(self):  # the protected app still works but no longer waits
        self.systemd.burn('front.scope', cpu=1_000_000)
        self.systemd.burn('low.scope', cpu=MACHINE // 2)
        self.systemd.burn('high.scope', cpu=MACHINE // 4)

    def quiet(self):  # the protected app has gone idle
        self.systemd.burn('low.scope', cpu=MACHINE // 2)
        self.systemd.burn('high.scope', cpu=MACHINE // 4)

    def actions(self):
        return [line['action'] for line in self.lines if 'action' in line]

    def test_stall_lowers_the_low_importance_unit_and_a_quiet_foreground_gets_it_restored(self):
        seen = []
        self.systemd.on_write = lambda: seen.append(json.loads(self.journal.read_text()))
        self.assertEqual(self.control(self.stalled, self.stalled, *[self.quiet] * 6), 0)
        self.assertEqual(self.actions(), ['hold', 'lower'] + ['hold'] * 5 + ['restore'])
        self.assertEqual([call[-2:] for call in self.systemd.calls if call[0] == 'set-property'],
                         [['low.scope', 'CPUWeight=25'], ['low.scope', 'CPUWeight=']])
        self.assertEqual(seen[0], {'low.scope': {'setting': '', 'lowered': 25,
            'identity': self.systemd.units['low.scope']['identity'],
            'cgroup': self.systemd.units['low.scope']['cgroup']}})  # recorded before the write
        self.assertIsNone(self.systemd.weight('low.scope'))
        self.assertFalse(self.journal.exists())

    def test_busy_foreground_keeps_backgrounds_lowered(self):
        self.control(self.stalled, self.stalled, *[self.relieved] * 12)
        self.assertEqual(self.actions(), ['hold', 'lower'] + ['hold'] * 12)
        self.assertIn('deferred', self.lines[-1]['reason'])
        # The only restore is the one made on the way out.
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25', 'CPUWeight='])

    def test_shadow_reports_the_decision_without_writing(self):
        self.control(self.stalled, self.stalled, self.stalled, shadow=True)
        self.assertEqual(self.lines[-1]['reason'], 'shadow: lower')
        self.assertEqual(self.systemd.set_properties(), [])

    def test_stopping_restores_everything_and_clears_the_record(self):
        self.control(self.stalled, self.stalled)
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25', 'CPUWeight='])
        self.assertIsNone(self.systemd.weight('low.scope'))
        self.assertFalse(self.journal.exists())

    def test_restore_waits_for_systemd_to_apply_the_reset(self):
        # Seen on Ubuntu 24.04 / systemd 255: the kernel weight is still 25 for a moment after the reset is accepted.
        self.systemd.reset_lag = .05
        self.assertEqual(self.control(self.stalled, self.stalled, *[self.quiet] * 6), 0)
        self.assertEqual(self.actions(), ['hold', 'lower'] + ['hold'] * 5 + ['restore'])
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25', 'CPUWeight='])
        self.assertFalse(self.journal.exists())

    def test_restarted_unit_starts_over_without_writing_to_replacement(self):
        def restarted():
            self.systemd.units['low.scope']['identity'] = 'low.scope-2'
            self.stalled()
        with self.assertRaisesRegex(RuntimeError, 'recovery failed'):
            self.control(self.stalled, self.stalled, restarted, self.stalled)
        self.assertEqual(self.actions(), ['hold', 'lower', 'restore_all'])
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25'])
        self.assertEqual(sum('protecting' in line for line in self.lines), 1)

    def test_kernel_readback_mismatch_restores_and_fails(self):
        self.systemd.obey = False
        with self.assertRaisesRegex(RuntimeError, 'did not follow'):
            self.control(self.stalled, self.stalled)
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25', 'CPUWeight='])
        self.assertFalse(self.journal.exists())

    def test_refused_write_restores_and_carries_on(self):
        self.systemd.refuse = 1  # as when a unit vanishes between the identity check and the write
        self.assertEqual(self.control(self.stalled, self.stalled, self.stalled), 0)
        self.assertEqual(self.actions(), ['hold', 'restore_all', 'hold'])
        self.assertIsNone(self.systemd.weight('low.scope'))
        self.assertFalse(self.journal.exists())

    def test_exit_reports_units_it_could_not_restore(self):
        def kernel_stops_following():
            self.systemd.obey = False
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.control(self.stalled, self.stalled, kernel_stops_following), 1)
        self.assertIn('adaptive-os native restore', errors.getvalue())
        self.assertIn('low.scope', json.loads(self.journal.read_text()))

    def test_two_invalid_windows_restore_everything(self):
        def backwards():
            (self.systemd.group('low.scope') / 'cpu.stat').write_text('usage_usec 0\nuser_usec 0\nsystem_usec 0\n')

        def late():
            self.stalled()
            return 9.
        self.control(self.stalled, self.stalled, backwards, late)
        self.assertEqual([(line['valid'], line['action']) for line in self.lines if 'action' in line],
                         [(True, 'hold'), (True, 'lower'), (False, 'hold'), (False, 'restore_all')])
        self.assertIsNone(self.systemd.weight('low.scope'))

    def test_weight_changed_by_someone_else_is_left_alone(self):
        def meddled():
            self.systemd.units['low.scope']['setting'] = '60'
            (self.systemd.group('low.scope') / 'cpu.weight').write_text('60\n')
            self.stalled()
        self.control(self.stalled, self.stalled, meddled, self.stalled)
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25'])
        self.assertEqual(self.systemd.weight('low.scope'), 60)
        self.assertFalse(self.journal.exists())

    def test_killed_runs_leftovers_are_restored_before_originals_are_captured(self):
        self.journal.parent.mkdir()
        self.journal.write_text(json.dumps({'low.scope': {'setting': '', 'lowered': 25}}))
        self.systemd.units['low.scope']['setting'] = '25'
        (self.systemd.group('low.scope') / 'cpu.weight').write_text('25\n')
        self.control(self.stalled, self.stalled)
        # Capturing 25 as the original would have lowered it to 6 and "restored" it to 25.
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=', 'CPUWeight=25', 'CPUWeight='])

    def test_waits_for_the_protected_unit_and_says_why_once(self):
        del self.systemd.units['front.scope']
        self.control(lambda: None, lambda: self.systemd.add('front.scope'), self.stalled)
        self.assertIn('matched 0 active units', self.lines[0]['waiting'])
        self.assertEqual(sum('waiting' in line for line in self.lines), 1)
        self.assertEqual(self.lines[1]['protecting'], 'front.scope')

    def test_unsupported_session_exits_2_without_touching_anything(self):
        (self.systemd.root / MANAGER.lstrip('/') / 'cgroup.controllers').write_text('memory pids\n')
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.control(self.stalled), 2)
        self.assertIn('Delegate=', errors.getvalue())
        self.assertEqual(self.lines, [])
        self.assertFalse(self.host.runtime.exists())


class CommandTest(NativeCase):
    def command(self, action):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = native_linux.command(SimpleNamespace(action=action), None, self.host)
        return code, output.getvalue(), errors.getvalue()

    def test_check_confirms_a_supported_session(self):
        code, output, _ = self.command('check')
        self.assertEqual(code, 0)
        self.assertIn('Supported', output)

    def test_check_exits_2_with_the_remedy(self):
        (self.systemd.root / MANAGER.lstrip('/') / 'cgroup.controllers').write_text('memory pids\n')
        code, _, errors = self.command('check')
        self.assertEqual(code, 2)
        self.assertIn('Delegate=', errors)

    def test_restore_puts_back_what_a_killed_run_left_lowered(self):
        self.journal.parent.mkdir()
        self.journal.write_text(json.dumps({'low.scope': {'setting': '', 'lowered': 25}}))
        self.systemd.units['low.scope']['setting'] = '25'
        (self.systemd.group('low.scope') / 'cpu.weight').write_text('25\n')
        self.assertEqual(self.command('restore')[0], 0)
        self.assertIsNone(self.systemd.weight('low.scope'))

    def test_thresholds_must_be_ordered_percentages(self):
        args = SimpleNamespace(action='run', protect='front.scope', background=['low.scope'], shadow=False,
                               overload_pct=1, recovery_pct=5)
        with self.assertRaisesRegex(ValueError, 'overload-pct'):
            native_linux.command(args, Ticks([]), self.host)
        self.assertEqual(self.systemd.calls, [])

    def test_restore_is_refused_while_a_controller_is_running(self):
        running = self.host.lock()
        self.addCleanup(running.close)
        with self.assertRaisesRegex(RuntimeError, 'already running'):
            self.command('restore')


if __name__ == '__main__':
    unittest.main()
