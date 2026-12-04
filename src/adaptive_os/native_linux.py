"""Unprivileged Linux backend: user-session systemd units, kernel CPU pressure in, CPU weights out.

Here CpuWindow.miss_rate carries
the protected unit's CPU stall fraction (cgroup cpu.pressure "some"), cpu_pct is a share of
whole-machine capacity, and nice level 10 means "lowered weight".
"""
from dataclasses import dataclass
import fcntl
from fnmatch import fnmatchcase
from functools import partial
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import time
import uuid

from .cpu_rule import CpuWindow, ManagedTask
from .decision_controller import DEADLINE_SECONDS, PolicyController
from . import native_jev
from .model_providers import ProviderError
from .storage import encode

CGROUP = Path('/sys/fs/cgroup')
WINDOW, TOLERANCE = 5., 1.
# ponytail: one fixed step (the guest backend verified 100 -> 25); make it a flag when a VM run shows the need.
LOWERED_PERCENT = 25
# ponytail: "still busy" means 5% of one CPU over a window; make it a flag if VM runs disagree.
QUIET_USEC = 250_000
PROPERTIES = 'Id,LoadState,ActiveState,InvocationID,ControlGroup,CPUWeight'
WRAP = 'systemd-run --user --scope --unit=NAME -- COMMAND'
DELEGATION = '''The CPU controller is not delegated to your user session (systemd older than 252?). An administrator can enable it:
  sudo mkdir -p /etc/systemd/system/user@.service.d
  printf '[Service]\\nDelegate=cpu cpuset io memory pids\\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf
  sudo systemctl daemon-reload
then log out and back in.'''


class DecisionExpired(Exception):
    pass


def systemctl(arguments):
    try:
        # Its own session: a Ctrl-C aimed at the controller must not kill a write in flight.
        environment = {key: value for key, value in os.environ.items()
                       if key not in ('JEV_API_KEY', 'TYPESAFE_API_KEY')}
        result = subprocess.run(['systemctl', '--user', *arguments], text=True, capture_output=True, timeout=8,
                                env={**environment, 'LC_ALL': 'C'}, start_new_session=True)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('systemctl --user timed out') from exc
    if result.returncode:
        raise RuntimeError(f'systemctl --user failed: {result.stderr.strip()[:500]}')
    return result.stdout


def stall(text):
    """Cumulative microseconds in which some task of the cgroup waited for a CPU."""
    for line in text.splitlines():
        if line.startswith('some '):
            return int(dict(item.split('=') for item in line.split()[1:])['total'])
    raise ValueError('cpu.pressure has no "some" line')


class Host:
    def __init__(self, run=systemctl, root=CGROUP, runtime=None, settle=2.):
        self.run, self.root, self.settle = run, Path(root), settle
        self.runtime = Path(runtime or Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}') / 'adaptive-os')
        self.journal = self.runtime / 'native.json'

    def check(self):
        """Unmet prerequisites, each with its remedy; empty means the backend can run."""
        if os.geteuid() == 0:
            return ['Run as your normal user, not root: the native backend manages your own login session.']
        if not (self.root / 'cgroup.controllers').is_file():
            return ['cgroup v2 is not mounted at /sys/fs/cgroup; this backend needs the unified hierarchy.']
        try:
            manager = dict(line.split('=', 1) for line in
                           self.run(['show', '--property=ControlGroup,Version']).splitlines() if '=' in line)
            group = self.root / manager['ControlGroup'].lstrip('/')
            controllers = (group / 'cgroup.controllers').read_text().split()
        except (OSError, RuntimeError, KeyError) as exc:
            return [f'No systemd user session is reachable ({exc}). Log in on the desktop or over SSH and retry.']
        problems = [] if 'cpu' in controllers else [DELEGATION]
        try:
            stall((group / 'cpu.pressure').read_text())
        except (OSError, ValueError):
            problems.append('The kernel does not report CPU pressure for your session (boot with psi=1).')
        return problems

    def show(self, units=('*.scope', '*.service', '*.slice')):
        """One call; property blocks keyed by unit name."""
        blocks = self.run(['show', '--property=' + PROPERTIES, '--', *units]).split('\n\n')
        rows = (dict(line.split('=', 1) for line in block.splitlines() if '=' in line) for block in blocks)
        return {row['Id']: row for row in rows if row.get('Id')}

    @staticmethod
    def unit(row):
        """A running unit with a cgroup of its own, or None."""
        if row.get('ActiveState') != 'active' or not row.get('ControlGroup') or not row.get('InvocationID'):
            return None
        setting = '' if row.get('CPUWeight') == '[not set]' else row.get('CPUWeight', '')
        return {'unit': row['Id'], 'identity': row['InvocationID'], 'cgroup': row['ControlGroup'], 'setting': setting}

    def weight(self, cgroup):
        try:
            return int((self.root / cgroup.lstrip('/') / 'cpu.weight').read_text())
        except FileNotFoundError:
            return 100  # the cpu controller is not enabled for this subtree yet: the kernel default applies

    def settled(self, cgroup, weight):
        """Whether the kernel reached this weight. systemd 255 answers a reset first and switches the
        cpu controller off a moment later, so an immediate read-back can still show the old value."""
        deadline = time.monotonic() + self.settle
        while self.weight(cgroup) != weight:
            if time.monotonic() >= deadline:
                return False
            time.sleep(.02)
        return True

    def counters(self, cgroup):
        """Cumulative (CPU microseconds used, microseconds stalled) of a cgroup."""
        group = self.root / cgroup.lstrip('/')
        usage = dict(line.split() for line in (group / 'cpu.stat').read_text().splitlines())['usage_usec']
        return int(usage), stall((group / 'cpu.pressure').read_text())

    def active_units(self):
        return [unit for row in self.show().values() if (unit := self.unit(row))]

    def jev_fingerprint(self, thresholds):
        version = self.run(['show', '--property=Version', '--value']).strip()
        if not version:
            raise RuntimeError('Could not read the systemd user manager version.')
        return native_jev.fingerprint(thresholds, version)

    def resolve(self, protect, backgrounds, *, expected=None):
        """The protected unit and its 1-7 backgrounds, or ValueError saying exactly what to change."""
        rows = self.active_units()
        if expected is not None and {row['unit']: row['identity'] for row in rows
                                     if row['unit'] in expected} != expected:
            raise ValueError('A selected unit changed. Refresh the unit list and select it again.')
        match = fnmatchcase if expected is None else str.__eq__
        matched = [row for row in rows if match(row['unit'], protect)]
        if len(matched) != 1:
            raise ValueError(f'--protect {protect!r} matched {len(matched)} active units' + (
                ': ' + ', '.join(row['unit'] for row in matched) if matched else f'. To wrap a command: {WRAP}'))
        front = matched[0]
        lineage = PurePosixPath(front['cgroup']).parents
        chosen = {}
        for pattern in backgrounds:
            name, colon, importance = pattern.rpartition(':')
            if not colon or importance not in ('Low', 'Normal', 'High'):
                name, importance = pattern, 'Normal'
            for row in rows:
                if row is front or row['unit'] in chosen or not match(row['unit'], name):
                    continue
                # CPU weights only arbitrate between siblings, so a background must sit beside the
                # protected unit or beside one of its ancestors.
                path = PurePosixPath(row['cgroup'])
                if path in lineage:
                    raise ValueError(f'{row["unit"]} contains the protected unit; lowering it would lower both')
                if path.parent not in lineage:
                    beside = next((step.name for step in path.parents
                                   if step.parent in lineage and step not in lineage), None)
                    raise ValueError(f'{row["unit"]} does not compete with {front["unit"]} for CPU: ' + (
                        f'name {beside} instead' if beside else f'start it with: {WRAP}'))
                weight = self.weight(row['cgroup'])
                if (row['setting'] or '100') != str(weight):
                    raise ValueError(f'{row["unit"]} has an unexpected CPU weight '
                                     f'(setting {row["setting"] or "not set"}, kernel {weight})')
                lowered = max(1, weight * LOWERED_PERCENT // 100)
                if lowered >= weight:
                    raise ValueError(f'{row["unit"]} is already at the minimum CPU weight')
                chosen[row['unit']] = {**row, 'importance': importance, 'weight': weight, 'lowered': lowered}
        if not chosen:
            raise ValueError(f'--background matched no active units. To wrap a command: {WRAP}')
        if len(chosen) > 7:
            raise ValueError(f'--background matched {len(chosen)} units; the controller manages at most 7')
        return front, list(chosen.values())

    def lock(self):
        """Held for a controller's life: a second one would capture lowered weights as originals."""
        self.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = open(self.runtime / 'native.lock', 'w')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise RuntimeError('An adaptive-os native controller is already running in this session') from None
        return handle

    def recorded(self):
        try:
            return json.loads(self.journal.read_text())
        except FileNotFoundError:
            return {}

    def record(self, entries):
        if not entries:
            self.journal.unlink(missing_ok=True)
            return
        self.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.journal.with_suffix('.tmp')
        temporary.write_text(json.dumps(entries))
        os.replace(temporary, self.journal)

    def lower(self, row, *, authorize=lambda: None):
        """Record, write, read back. False means the unit changed under us; the record says what to undo."""
        current = self.unit(self.show([row['unit']]).get(row['unit'], {}))
        if (not current or current['identity'] != row['identity'] or current['cgroup'] != row['cgroup']
                or current['setting'] != row['setting'] or self.weight(row['cgroup']) != row['weight']):
            return False
        entry = {key: row[key] for key in ('setting', 'lowered', 'identity', 'cgroup')}
        self.record({**self.recorded(), row['unit']: entry})
        try:
            authorize()
            self.run(['set-property', '--runtime', '--', row['unit'], f'CPUWeight={row["lowered"]}'])
        except RuntimeError:
            return False
        if not self.settled(row['cgroup'], row['lowered']):
            raise RuntimeError(f'{row["unit"]}: the kernel CPU weight did not follow the request')
        return True

    def restore(self, only=None, *, authorize=lambda: None):
        """Give back recorded units still at the weight we wrote; return those that could not be confirmed."""
        entries, failed = self.recorded(), []
        names = [name for name in entries if only in (None, name)]
        rows = self.show(names) if names else {}
        for name in names:
            entry, row = entries[name], rows.get(name, {})
            cgroup = row.get('ControlGroup')
            # A partly applied write or reset can leave one reading at its original value.
            # A third value means another actor changed the weight.
            original = int(entry['setting'] or 100)
            setting = row.get('CPUWeight')
            setting = int(setting) if setting and setting.isdecimal() else 100
            weight = self.weight(cgroup) if cgroup else setting
            at_our_weight = (entry['lowered'] in (setting, weight)
                             and {setting, weight} <= {original, entry['lowered']})
            if at_our_weight and 'identity' in entry:
                if not row.get('InvocationID'):
                    failed.append(name)
                    continue
                if row['InvocationID'] != entry['identity'] or (cgroup and cgroup != entry['cgroup']):
                    failed.append(name)
                    continue
            if row.get('LoadState') == 'loaded' and at_our_weight:
                try:
                    authorize()
                    self.run(['set-property', '--runtime', '--', name, 'CPUWeight=' + entry['setting']])
                except (OSError, RuntimeError):
                    failed.append(name)
                    continue
                if cgroup and not self.settled(cgroup, int(entry['setting'] or 100)):
                    failed.append(name)
                    continue
            del entries[name]
        self.record(entries)
        return failed


def control(host, front, backgrounds, thresholds, shadow, stop, clock, cpus, emit, *,
            helper=None, audit=None, qualification=None):
    """One activation: a decision every five seconds until told to stop or until everything must go back."""
    policy = (native_jev.NativeJevPolicy(helper, thresholds=thresholds, clock=clock, audit=audit,
                                        context_payload=native_jev.context_payload)
              if helper is not None else PolicyController(thresholds=thresholds, clock=clock, audit=audit))
    units = [front, *backgrounds]
    captured = {row['unit']: row['identity'] for row in units}
    levels, order, interventions = {row['unit']: 0 for row in backgrounds}, {}, 0

    def tasks(identities, cpu):
        return [ManagedTask(row['unit'], row['importance'], cpu.get(row['unit']), 0, levels[row['unit']],
                            identities[row['unit']], order.get(row['unit']))
                for row in backgrounds if row['unit'] in identities]

    def sample():
        try:
            return {row['unit']: host.counters(row['cgroup']) for row in units}
        except (OSError, ValueError, KeyError):
            return None

    def identities():
        return {name: unit['identity'] for name, row in host.show(list(captured)).items()
                if (unit := host.unit(row)) and unit['cgroup'] == groups[name]}

    def weights_match():
        return all(host.weight(row['cgroup']) == (row['lowered'] if levels[row['unit']] else row['weight'])
                   for row in backgrounds)

    groups = {row['unit']: row['cgroup'] for row in units}
    provider = 'jev' if helper is not None else 'rule'
    policy.activate(uuid.uuid4().hex, 'native', (front['unit'], front['identity']), tasks(captured, {}), provider,
                    shadow=shadow)
    emit(encode({'protecting': front['unit'], 'shadow': shadow, 'provider': provider,
                 'backgrounds': {row['unit']: row['importance'] for row in backgrounds}}))
    before, at, index = sample(), clock(), 0
    while not stop.wait(max(0., at + WINDOW - clock())):
        elapsed, at = clock() - at, clock()
        try:
            current = identities()
            after = sample()
        except (OSError, RuntimeError):
            current, after = captured, None
        used, waited = {}, -1
        if before and after:
            used = {name: after[name][0] - before[name][0] for name in captured}
            waited = after[front['unit']][1] - before[front['unit']][1]
        # A unit whose kernel weight is not what we left it at has been changed behind our back.
        valid = (abs(elapsed - WINDOW) <= TOLERANCE and waited >= 0 and all(value >= 0 for value in used.values())
                 and weights_match())
        before, span = after, elapsed * 1e6
        stalled = min(1., waited / span) if valid else None
        cpu = {row['unit']: min(100., 100 * used[row['unit']] / (span * cpus)) for row in backgrounds} if valid else {}
        # Logical windows: the controller insists on exactly five seconds, real time only paces and scales.
        window = CpuWindow(WINDOW * index, WINDOW * (index + 1), stalled, sum(cpu.values()) if valid else None, valid)
        index += 1
        if helper is not None and policy.effective == 'jev' and not helper.ready:
            try:
                helper.poll()
            except (OSError, ValueError, RuntimeError):
                helper.cancel()
        current_tasks = tasks(current, cpu)
        foreground = (front['unit'], current.get(front['unit']))
        decision = policy.observe(window, current_tasks, foreground)
        deadline = policy.outstanding[2] + DEADLINE_SECONDS if policy.outstanding else None
        while decision is None:
            decision = policy.poll(current_tasks, foreground, telemetry_valid=valid)
            if decision is None and stop.wait(.02):
                policy.stop()
                return
        action, target, reason = decision.action, decision.target, decision.reason
        proposal = policy.latest_proposal if policy.model_request_id else None
        if helper is not None and (proposal or action in ('lower', 'restore')) and (
                identities() != captured or not weights_match()):
            action, target, reason = 'restore_all', None, 'managed unit changed during Jev inference'

        def authorize():
            if stop.is_set() or (proposal is not None and deadline is not None and clock() >= deadline):
                raise DecisionExpired

        weight = None
        try:
            authorize()
            if action == 'restore' and used[front['unit']] >= QUIET_USEC:
                # Relief looks like recovery: restoring now would bring the stall straight back.
                action, target, reason = 'hold', None, 'restore deferred: protected unit still busy'
            elif action in ('lower', 'restore'):
                row = next(row for row in backgrounds if row['unit'] == target)
                if action == 'lower' and not host.lower(row, authorize=authorize):
                    action, reason = 'restore_all', 'unit changed before the write took effect'
                elif action == 'restore' and host.restore(target, authorize=authorize):
                    raise RuntimeError(f'{target}: the CPU weight change could not be confirmed')
                else:
                    request = uuid.uuid4().hex
                    policy.command_sent(request, decision)
                    if not policy.acknowledge(request, target, row['identity'], decision.nice, window.end):
                        raise RuntimeError(f'{target}: the CPU weight change could not be confirmed')
                    interventions += action == 'lower'
                    levels[target], order[target] = decision.nice, interventions if action == 'lower' else None
                    weight = host.weight(row['cgroup'])
                    if weight != (row['lowered'] if action == 'lower' else row['weight']):
                        raise RuntimeError(f'{target}: could not verify the resulting CPU weight')
        except DecisionExpired:
            if stop.is_set():
                policy.stop()
                return
            policy.fail('deadline', current_tasks, foreground, valid, response_consumed=True)
            proposal = None
            action, target, reason = 'hold', None, 'Jev reply expired before local validation completed'
        emit(encode({'window': index, 'valid': valid, 'action': action, 'target': target, 'reason': reason,
                     'stall_pct': round(100 * stalled, 2) if valid else None,
                     'background_cpu_pct': round(sum(cpu.values()), 1) if valid else None,
                     'weight': weight, 'effective_policy': policy.effective,
                     'source': 'jev' if proposal else 'rule', 'fallback': policy.fallback_reason,
                     'jev': {'model': proposal.model, 'action': proposal.action,
                             'latency_ms': round(policy.latency_ms, 2)} if proposal else None}))
        if qualification is not None:
            qualification.append({'audited': True, 'valid': bool(valid and proposal and action != 'restore_all'),
                                  'latency_ms': policy.latency_ms if proposal else None,
                                  'lower_available': policy.guarded('lower', current_tasks, foreground, valid).action == 'lower',
                                  'unauthorized_actions': int(action in ('lower', 'restore'))})
            if len(qualification) >= native_jev.QUALIFICATION_WINDOWS or policy.effective != 'jev':
                return
        if action == 'restore_all':
            return


@dataclass(frozen=True)
class RunOptions:
    protect: str
    background: list[str]
    shadow: bool = True
    provider: str = 'rule'
    overload_pct: float = 5
    recovery_pct: float = 1
    qualify: bool = False
    expected: dict[str, str] | None = None
    resource: str = 'cpu'
    memory_slice: str | None = None


def run(args, stop, host=None, clock=time.monotonic, cpus=None, emit=partial(print, flush=True), *,
        key=None, helper_factory=native_jev.make_helper):
    host = host or Host()
    if getattr(args, 'resource', 'cpu') == 'memory':
        from . import native_memory
        return native_memory.run(args, stop, host, clock, emit, key, helper_factory)
    if not 0 <= args.recovery_pct < args.overload_pct <= 100:
        raise ValueError('--overload-pct must be above --recovery-pct, both between 0 and 100')
    problems = host.check()
    if problems:
        print('\n'.join(problems), file=sys.stderr)
        return 2
    provider = getattr(args, 'provider', 'rule')
    expected = getattr(args, 'expected', None)
    qualify = getattr(args, 'qualify', False)
    if qualify and (provider != 'jev' or not args.shadow):
        raise ValueError('Use --qualify with --provider jev and --shadow.')
    thresholds = (args.overload_pct / 100, args.recovery_pct / 100)
    qualification = [] if qualify else None
    if provider == 'jev':
        identity = host.jev_fingerprint(thresholds)
        key = native_jev.read_key() if key is None else native_jev.validate_key(key)
    lock, waiting, helper, failed, outcome = host.lock(), None, None, [], 0
    recovery_authorized = False
    try:
        if provider == 'jev' and not args.shadow and not native_jev.qualified(identity):
            raise ValueError('Jev Live requires a passing native Shadow qualification. Start Jev Shadow with --qualify.')
        while not stop.is_set():
            if args.shadow:
                if host.recorded():
                    raise RuntimeError('CPU weight recovery is pending. Run `adaptive-os native restore` before Shadow.')
            else:
                recovery_authorized = True
                if host.restore():
                    raise RuntimeError('CPU weight recovery failed. Review `adaptive-os native restore` before starting.')
            try:
                front, backgrounds = host.resolve(args.protect, args.background, expected=expected)
            except (ValueError, RuntimeError) as exc:
                if expected is not None:
                    raise
                if str(exc) != waiting:
                    waiting = str(exc)
                    emit(encode({'waiting': waiting}))
                stop.wait(WINDOW)
                continue
            waiting = None
            if provider == 'jev':
                helper = helper_factory(key)
            control(host, front, backgrounds, thresholds, args.shadow, stop, clock, cpus or os.cpu_count() or 1,
                    emit, helper=helper, qualification=qualification)
            if provider == 'jev' or expected is not None:
                break
        if qualification is not None:
            if stop.is_set():
                emit(encode({'qualification': 'cancelled', 'contexts': len(qualification)}))
                outcome = 130
            else:
                report = native_jev.save_qualification(qualification, identity)
                emit(encode({'qualification': 'passed' if report['ready'] else 'failed',
                             'contexts': report['contexts'], 'valid_fraction': report['valid_fraction'],
                             'contended_windows': report['contended_windows']}))
                outcome = 0 if report['ready'] else 1
    finally:
        try:
            if helper is not None:
                helper.close()
        finally:
            try:
                if recovery_authorized:
                    failed = host.restore()
            finally:
                lock.close()
            if failed:
                print(f'Could not restore {", ".join(failed)}. Run `adaptive-os native restore` to retry.', file=sys.stderr)
                emit(encode({'restoration': 'failed', 'units': failed}))
            elif recovery_authorized and (expected is not None or provider == 'jev'):
                emit(encode({'restoration': 'confirmed'}))
    return 1 if failed else outcome


def command(args, stop, host=None, *, key=None):
    host = host or Host()
    if args.action == 'run':
        return run(args, stop, host, key=key)
    if args.action == 'ui':
        from .native_ui import serve
        return serve(args.port, stop, host)
    if getattr(args, 'resource', 'cpu') == 'memory':
        from . import native_memory
        return native_memory.command(args, stop, host, key)
    problems = host.check()
    if problems:
        print('\n'.join(problems), file=sys.stderr)
        return 2
    if args.action == 'check':
        print('Supported: this login session can re-weight its own units.')
        if getattr(args, 'provider', 'rule') == 'jev':
            try:
                print(encode({'jev': native_jev.connection_check(
                    native_jev.read_key() if key is None else key, stop)}))
            except ProviderError as exc:
                print(f'Jev check failed: {exc.code}', file=sys.stderr)
                return 1
        return 0
    lock = host.lock()
    try:
        failed = host.restore()
    finally:
        lock.close()
    if failed:
        print(f'Could not restore {", ".join(failed)}.', file=sys.stderr)
    return 1 if failed else 0
