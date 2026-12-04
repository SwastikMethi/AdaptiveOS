"""Jev transport and qualification for native Linux CPU pressure."""
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import tempfile
import time
import uuid

from .cpu_rule import CpuDecision
from .decision_controller import DEADLINE_SECONDS, ModelProposal, PolicyController
from .model_providers import JEV_MODEL, JevProvider, ProviderError
from .model_readiness import readiness_matches, readiness_report
from .model_runtime import HelperProcess

FEATURE = 'native-cpu-pressure-v1'
MEMORY_FEATURE = 'native-memory-reclaim-v1'
QUALIFICATION_WINDOWS = 100
QUALIFICATION_CONTENDED_WINDOWS = 10
INSTRUCTIONS = (
    'Use foreground CPU stall (Linux cgroup CPU pressure, percent of the window) '
    'and background CPU use (percent of total machine capacity). Choose only from available_actions. '
    'Protect the foreground without starving other workloads. The local controller chooses '
    'the target and enforces all limits. Missing measurements are unknown.'
)
CRITERIA = {
    'hold': 'Keep the current CPU weights.',
    'lower': 'Lower the CPU weight of one eligible background workload under contention.',
    'restore': 'Restore the original CPU weight of one changed background workload after recovery.',
}
MEMORY_INSTRUCTIONS = (
    'Choose only from available_actions. Local memory reclaim is measured at the workload slice. '
    'Foreground pressure and file refaults indicate that reclaim is impairing the foreground. '
    'Prefer favor when pressure or refaults persist under reclaim and a transfer is offered. '
    'Prefer restore after recovery if offered. Otherwise hold. '
    'The controller enforces the protection budget and background floors. Protection is best effort.'
)
MEMORY_CRITERIA = {
    'hold': 'Keep the current memory protection.',
    'favor': 'Transfer one eligible step of reclaim protection to the foreground.',
    'restore': 'Return the workloads to the starting protection split after recovery.',
}


def validate_key(key):
    if not isinstance(key, str) or not 1 <= len(key) <= 4096 or any(
            not 33 <= ord(char) <= 126 for char in key):
        raise ValueError('Enter a Jev API key with 1–4096 printable characters and no spaces.')
    return key


def read_key():
    key = os.environ.get('JEV_API_KEY')
    if key is None:
        if not sys.stdin.isatty():
            raise ValueError('Set JEV_API_KEY or run this command in an interactive terminal.')
        key = getpass('Jev API key: ').strip()
    return validate_key(key)


class NativeJevProvider(JevProvider):
    def questions(self, context):
        available = context.get('available_actions', [])
        if context.get('resource', 'cpu') == 'memory':
            feature, instructions, criteria = MEMORY_FEATURE, MEMORY_INSTRUCTIONS, MEMORY_CRITERIA
        elif context.get('resource', 'cpu') == 'cpu':
            feature, instructions, criteria = FEATURE, INSTRUCTIONS, CRITERIA
        else:
            raise ProviderError('invalid_proposal')
        if (context.get('feature_version') != feature or 'hold' not in available
                or any(action not in criteria for action in available)):
            raise ProviderError('invalid_proposal')
        # Keep a choice question multi-option even when the native guard only allows hold.
        return {'action': {'type': 'choice', 'instructions': instructions,
                           'criteria': {action: criteria[action] if action in available else 'Unavailable in this window.'
                                        for action in (available if len(available) > 1 else criteria)}}}

    def predict(self, context):
        proposal = super().predict(context)
        if proposal['action'] not in context['available_actions']:
            raise ProviderError('invalid_proposal')
        return proposal


class NativeJevPolicy(PolicyController):
    def guarded(self, action, tasks, foreground, valid=True):
        decision = super().guarded(action, tasks, foreground, valid)
        if decision.action == 'lower' and (
                self.window.miss_rate is None or self.window.miss_rate <= self.thresholds[0]):
            return CpuDecision('hold', reason='foreground CPU stall below guard')
        return decision


def context_payload(context):
    base = context.public_payload()
    window = base['window']
    return {'feature_version': FEATURE, 'resource': 'cpu',
            'window': {'seconds': window['seconds'], 'valid': window['valid'],
                       'foreground_cpu_stall_pct': (None if window['miss_rate'] is None
                                                    else 100 * window['miss_rate']),
                       'background_cpu_pct': window['background_cpu_pct']},
            'trend': base['trend'], 'available_actions': base['available_actions'],
            'backgrounds': [{'label': row['label'], 'importance': row['importance'],
                             'cpu_pct': row['cpu_pct'], 'weight_lowered': row['current_nice'] != row['original_nice']}
                            for row in base['backgrounds']]}


def connection_sample():
    return {'feature_version': FEATURE, 'resource': 'cpu', 'trend': [],
            'window': {'seconds': 5, 'valid': True, 'foreground_cpu_stall_pct': 24, 'background_cpu_pct': 32},
            'available_actions': ['hold', 'lower'],
            'backgrounds': [{'label': 'b1', 'importance': 'Low', 'cpu_pct': 32, 'weight_lowered': False}]}


def make_helper(key):
    return HelperProcess([sys.executable, '-m', 'adaptive_os.model_helper'],
                         {'provider': 'jev', 'backend': 'native-linux', 'key': validate_key(key)})


def connection_check(key, stop=None, helper_factory=make_helper, *, sample=None):
    sample = connection_sample() if sample is None else sample
    helper = helper_factory(key)
    try:
        startup = time.monotonic() + 5
        while not helper.ready:
            helper.poll()
            if helper.metadata.get('kind') == 'startup_error':
                raise ProviderError(helper.metadata.get('error', 'unavailable'))
            if time.monotonic() >= startup or (stop and stop.is_set()):
                raise ProviderError('startup_failed')
            time.sleep(.02)
        request_id, started = uuid.uuid4().hex, time.monotonic()
        helper.submit(request_id, sample)
        while time.monotonic() - started < DEADLINE_SECONDS and not (stop and stop.is_set()):
            response = helper.poll()
            if response is None:
                time.sleep(.02)
                continue
            if 'error' in response:
                raise ProviderError(response['error'])
            try:
                proposal = ModelProposal.parse(response['proposal'], resource=sample['resource'])
                if (response['request_id'] != request_id or proposal.model != JEV_MODEL
                        or proposal.action not in sample['available_actions']):
                    raise ValueError('unexpected response')
            except (KeyError, ValueError) as exc:
                raise ProviderError('invalid_proposal') from exc
            elapsed = time.monotonic() - started
            if elapsed < DEADLINE_SECONDS:
                return {'model': proposal.model, 'action': proposal.action, 'latency_ms': round(elapsed * 1000)}
        raise ProviderError('deadline')
    except (OSError, RuntimeError) as exc:
        raise ProviderError('unavailable') from exc
    finally:
        helper.close()


def fingerprint(thresholds, systemd_version):
    digest = hashlib.sha256()
    for name in ('native_linux.py', 'native_jev.py', 'decision_controller.py', 'cpu_rule.py',
                 'model_providers.py', 'model_runtime.py', 'model_helper.py'):
        digest.update(Path(__file__).with_name(name).read_bytes())
    digest.update(json.dumps([JEV_MODEL, thresholds, platform.release(), platform.machine(),
                              systemd_version, sys.version_info[:3]]).encode())
    return digest.hexdigest()


def readiness_path(resource='cpu'):
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
    suffix = '-memory' if resource == 'memory' else ''
    return state / 'adaptive-os' / f'native-jev{suffix}-readiness.json'


def qualified(identity, resource='cpu'):
    try:
        path = readiness_path() if resource == 'cpu' else readiness_path(resource)
        report = json.loads(path.read_text())
        rows = report['rows']
        return (readiness_matches(report, identity) and qualified_windows(rows, resource)
                and contention_count(rows, resource) >= QUALIFICATION_CONTENDED_WINDOWS)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def contention_count(rows, resource='cpu'):
    if resource == 'memory':
        return sum(row.get('telemetry_valid') is True and row.get('intervention_available') is True for row in rows)
    return sum(row.get('valid') is True and row.get('lower_available') is True for row in rows)


def qualified_windows(rows, resource):
    return resource == 'cpu' or (len(rows) == QUALIFICATION_WINDOWS and all(row.get('writes') == 0 for row in rows))


def save_qualification(rows, identity, resource='cpu'):
    report = readiness_report(rows, identity)
    report['contended_windows'] = contention_count(rows, resource)
    report['ready'] = (report['ready'] and qualified_windows(rows, resource)
                       and report['contended_windows'] >= QUALIFICATION_CONTENDED_WINDOWS)
    path = readiness_path() if resource == 'cpu' else readiness_path(resource)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(report, file, allow_nan=False)
            file.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return report
