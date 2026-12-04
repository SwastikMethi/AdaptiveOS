import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from adaptive_os import native_linux
from adaptive_os.model_providers import JEV_MODEL
from adaptive_os.native_jev import NativeJevProvider, connection_sample, qualified, save_qualification
from tests import test_native_linux as fixtures


class FakeHelper:
    ready = True

    def __init__(self, action='lower', error=None, before_reply=None):
        self.action, self.error, self.before_reply = action, error, before_reply
        self.requests = []

    def submit(self, request, payload):
        self.requests.append((request, payload))

    def poll(self):
        if self.before_reply:
            self.before_reply()
        request, payload = self.requests[-1]
        action = self.action if self.action in payload['available_actions'] else 'hold'
        return {'request_id': request, **({'error': self.error} if self.error else {
            'proposal': {'action': action, 'probabilities': {item: float(item == action)
                for item in ('hold', 'lower', 'restore')}, 'confidence': 1, 'model': JEV_MODEL,
                'inference_ms': 10}})}

    def cancel(self):
        pass


class NativeJevTest(fixtures.NativeCase):
    stalled = fixtures.ControlTest.stalled

    def run_model(self, helper, *, shadow, ticks=None):
        front, backgrounds = self.host.resolve('front.scope', ['low.scope:Low'])
        ticks = ticks or fixtures.Ticks([self.stalled] * 4)
        self.events = []
        native_linux.control(self.host, front, backgrounds, (.05, .01), shadow, ticks,
                             ticks.clock, fixtures.CPUS, lambda row: None, helper=helper,
                             audit=lambda **event: self.events.append(event))

    def test_shadow_collects_real_shaped_proposals_and_never_writes(self):
        helper = FakeHelper()
        self.run_model(helper, shadow=True)
        self.assertTrue(any(event.get('proposal', {}).get('action') == 'lower' for event in self.events))
        self.assertEqual(self.systemd.set_properties(), [])
        payload = helper.requests[0][1]
        self.assertEqual(payload['window']['foreground_cpu_stall_pct'], 20)
        self.assertNotIn('miss_rate', payload['window'])
        self.assertNotIn('front.scope', repr(payload))
        self.assertNotIn('low.scope', repr(payload))

    def test_live_proposal_writes_and_recovery_reads_back(self):
        self.run_model(FakeHelper(), shadow=False)
        self.assertEqual(self.systemd.weight('low.scope'), 25)
        self.assertEqual(self.host.restore(), [])
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25', 'CPUWeight='])

    def test_restarted_target_cannot_receive_a_pending_action(self):
        self.run_model(FakeHelper(before_reply=lambda: self.systemd.units['low.scope'].update(
            identity='replacement')), shadow=False)
        self.assertEqual(self.systemd.set_properties(), [])

    def test_shadow_authentication_failure_latches_without_writing(self):
        self.run_model(FakeHelper(error='authentication'), shadow=True)
        self.assertTrue(any(event.get('latched') for event in self.events))
        self.assertEqual(self.systemd.set_properties(), [])

    def test_stop_during_model_reply_prevents_a_new_write(self):
        ticks = fixtures.Ticks([self.stalled] * 4)
        helper = FakeHelper()

        def stop_on_lower():
            if 'lower' in helper.requests[-1][1]['available_actions']:
                ticks.stopped = True

        helper.before_reply = stop_on_lower
        self.run_model(helper, shadow=False, ticks=ticks)
        self.assertEqual(self.systemd.set_properties(), [])

    def test_slow_identity_validation_drops_an_expired_proposal(self):
        ticks = fixtures.Ticks([self.stalled] * 4)
        helper = FakeHelper()
        original = self.host.show

        def slow_show(*args):
            if helper.requests and 'lower' in helper.requests[-1][1]['available_actions']:
                ticks.now += 1.1
            return original(*args)

        self.host.show = slow_show
        self.run_model(helper, shadow=False, ticks=ticks)
        self.assertEqual(self.systemd.set_properties(), [])

    def test_provider_only_offers_locally_allowed_actions(self):
        context = connection_sample()
        questions = NativeJevProvider('example').questions(context)
        self.assertEqual(set(questions['action']['criteria']), {'hold', 'lower'})
        self.assertIn('CPU stall', questions['action']['instructions'])

    def test_memory_context_and_resource_receipt(self):
        from adaptive_os.native_memory import connection_sample as memory_sample
        payload = memory_sample()
        self.assertEqual(payload['resource'], 'memory')
        self.assertEqual(set(NativeJevProvider('example').questions(payload)['action']['criteria']), {'hold', 'favor'})
        self.assertEqual([task['label'] for task in payload['backgrounds']], ['b1'])
        self.assertIn('protection_bytes', payload['foreground'])
        def transport(request, key):
            self.assertEqual(set(request['questions']['action']['criteria']), {'hold', 'favor'})
            self.assertEqual(request['state'], payload)
            return {'model': JEV_MODEL, 'usage': {'input_tokens': 120}, 'answers': {'action': {
                'type': 'choice', 'choice': 'favor', 'confidence': .85, 'probabilities': {'hold': .15, 'favor': .85}}}}

        proposal = NativeJevProvider('example', transport=transport).predict(payload)
        self.assertEqual(proposal['action'], 'favor')
        self.assertEqual(proposal['probabilities'], {'hold': .15, 'favor': .85, 'restore': 0})
        row = {'valid': True, 'audited': True, 'latency_ms': 158, 'telemetry_valid': True,
               'intervention_available': True, 'writes': 0}
        with TemporaryDirectory() as directory, patch.dict('os.environ', {'XDG_STATE_HOME': directory}):
            self.assertTrue(save_qualification([row] * 100, 'configuration', 'memory')['ready'])
            self.assertTrue(qualified('configuration', 'memory'))
            self.assertFalse(qualified('configuration'))
            self.assertFalse(save_qualification([row] * 99 + [dict(row, writes=1)], 'configuration', 'memory')['ready'])

    def test_qualifying_receipt_needs_real_contention_and_matching_configuration(self):
        row = {'valid': True, 'audited': True, 'unauthorized_actions': 0, 'latency_ms': 158,
               'lower_available': False}
        with TemporaryDirectory() as directory, patch('adaptive_os.native_jev.readiness_path',
                                                        return_value=Path(directory) / 'readiness.json'):
            self.assertFalse(save_qualification([row] * 100, 'configuration')['ready'])
            self.assertTrue(save_qualification([row] * 90 + [dict(row, lower_available=True)] * 10,
                                               'configuration')['ready'])
            self.assertFalse(qualified('changed-configuration'))
            self.assertTrue(qualified('configuration'))

    def test_unqualified_live_start_does_not_recover_weights(self):
        _, backgrounds = self.host.resolve('front.scope', ['low.scope'])
        self.host.lower(backgrounds[0])
        options = native_linux.RunOptions('front.scope', ['low.scope'], shadow=False, provider='jev')
        with patch('adaptive_os.native_jev.qualified', return_value=False):
            with self.assertRaisesRegex(ValueError, 'requires a passing'):
                native_linux.run(options, fixtures.Ticks([self.stalled]), self.host, key='example')
        self.assertEqual(self.systemd.set_properties(), ['CPUWeight=25'])
