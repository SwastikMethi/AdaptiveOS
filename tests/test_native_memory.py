import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(sys.platform == 'linux', 'needs native Linux')
class NativeMemoryTest(unittest.TestCase):
    def test_budget_and_donor(self):
        from adaptive_os.native_memory import MiB, allocations, favor
        floors = [0, 32 * MiB]
        ceilings = [256 * MiB] * 2
        start = allocations(floors, ceilings, 192 * MiB, 4096)
        self.assertEqual(start, [96 * MiB] * 2)
        self.assertEqual(favor(start, floors, ceilings, 192 * MiB, ['High', 'Low']), [160 * MiB, 32 * MiB])
        self.assertIsNone(favor(start, [0, 40 * MiB], ceilings, 192 * MiB, ['High', 'Low']))

    def test_ceiling_and_original_floor(self):
        from adaptive_os.native_memory import MiB, allocations
        self.assertEqual(allocations([0, 112 * MiB], [48 * MiB, 256 * MiB], 192 * MiB, 4096),
                         [48 * MiB, 144 * MiB])
        with self.assertRaises(ValueError):
            allocations([112 * MiB] * 2, [256 * MiB] * 2, 192 * MiB, 4096)

    def exercise_transfer(self, folder, change):
        from adaptive_os.native_memory import MemoryHost, MiB
        units = [{'original': 0, 'row': {'Id': name, 'InvocationID': 'id', 'ControlGroup': '/' + name}}
                 for name in ('front.service', 'back.service')]
        host = MemoryHost(SimpleNamespace(runtime=Path(folder)))
        values = dict.fromkeys(('front.service', 'back.service'), (0, 0))
        calls = []

        def write(name, entry, allowed, target, *, authorize=lambda: None):
            self.assertLessEqual(set(values[name]), allowed)
            self.assertEqual(host.recorded()[name]['pending'], target)
            authorize()
            calls.append((name, target))
            change(name, target, values)

        return host, units, values, calls, write, MiB

    def test_deadline_fence_before_first_write_discards_proposed_journal(self):
        from adaptive_os.native_memory import DecisionExpired

        def expired(first):
            self.assertTrue(first)
            raise DecisionExpired

        with TemporaryDirectory() as directory:
            host, units, values, calls, write, unit = self.exercise_transfer(
                directory, lambda name, target, values: self.fail('Unexpected write'))
            with patch.object(host, 'write', side_effect=write):
                with self.assertRaises(DecisionExpired):
                    host.transfer(units, [0, 0], [96 * unit] * 2, authorize=expired)
            self.assertEqual(host.recorded(), {})
            self.assertEqual(calls, [])

    def test_donor_first_and_recovery_after_mixed_readback(self):
        def change(name, target, values):
            if target == 160 * unit:
                values[name] = (target, values[name][1])
                raise RuntimeError('read-back mismatch')
            values[name] = (target, target)

        with TemporaryDirectory() as directory:
            host, units, values, calls, write, unit = self.exercise_transfer(directory, change)
            with patch.object(host, 'write', side_effect=write), patch.object(host, 'matching', side_effect=lambda n, e: n), \
                    patch.object(host, 'pair', side_effect=values.__getitem__):
                host.transfer(units, [0, 0], [96 * unit] * 2)
                with self.assertRaisesRegex(RuntimeError, 'read-back'):
                    host.transfer(units, [96 * unit] * 2, [160 * unit, 32 * unit])
                self.assertEqual(calls[-2:], [('back.service', 32 * unit), ('front.service', 160 * unit)])
                self.assertEqual(host.restore(), [])
                self.assertEqual(values, dict.fromkeys(values, (0, 0)))
                self.assertEqual(host.recorded(), {})

    def test_external_weight_and_restarted_unit_keep_recovery_entries(self):
        with TemporaryDirectory() as directory:
            def change(name, target, values):
                values[name] = (target, target)

            host, units, values, calls, write, unit = self.exercise_transfer(directory, change)
            with patch.object(host, 'write', side_effect=write):
                host.transfer(units, [0, 0], [96 * unit] * 2)
                values['back.service'] = (64 * unit, 64 * unit)
                with patch.object(host, 'show', return_value={row['row']['Id']: row['row'] for row in units
                                                               if row['row']['Id'] == 'back.service'}), \
                        patch.object(host, 'pair', side_effect=lambda row: values[row['Id']]):
                    self.assertCountEqual(host.restore(), values)
                self.assertCountEqual(host.recorded(), values)
                self.assertEqual(len(calls), 2)
