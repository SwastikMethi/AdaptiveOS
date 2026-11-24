"""Unprivileged Linux backend: user-session systemd units, kernel CPU pressure in, CPU weights out.

PolicyController and the five-second rule are reused as they are. Here CpuWindow.miss_rate carries
the protected unit's CPU stall fraction (cgroup cpu.pressure "some"), cpu_pct is a share of
whole-machine capacity, and nice level 10 means "lowered weight".
"""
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
from .decision_controller import PolicyController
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


def systemctl(arguments):
    try:
        # Its own session: a Ctrl-C aimed at the controller must not kill a write in flight.
        result = subprocess.run(['systemctl', '--user', *arguments], text=True, capture_output=True, timeout=8,
                                env={**os.environ, 'LC_ALL': 'C'}, start_new_session=True)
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

    def resolve(self, protect, backgrounds):
        """The protected unit and its 1-7 backgrounds, or ValueError saying exactly what to change."""
        rows = [row for row in map(self.unit, self.show().values()) if row]
        matched = [row for row in rows if fnmatchcase(row['unit'], protect)]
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
                if row is front or row['unit'] in chosen or not fnmatchcase(row['unit'], name):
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

    def lower(self, row):
        """Record, write, read back. False means the unit changed under us; the record says what to undo."""
        current = self.unit(self.show([row['unit']]).get(row['unit'], {}))
        if not current or current['identity'] != row['identity']:
            return False
        self.record({**self.recorded(), row['unit']: {'setting': row['setting'], 'lowered': row['lowered']}})
        try:
            self.run(['set-property', '--runtime', '--', row['unit'], f'CPUWeight={row["lowered"]}'])
        except RuntimeError:
            return False
        if not self.settled(row['cgroup'], row['lowered']):
            raise RuntimeError(f'{row["unit"]}: the kernel CPU weight did not follow the request')
        return True

    def restore(self, only=None):
        """Give back recorded units still at the weight we wrote; return those that could not be confirmed."""
        entries, failed = self.recorded(), []
        names = [name for name in entries if only in (None, name)]
        rows = self.show(names) if names else {}
        for name in names:
            entry, row = entries[name], rows.get(name, {})
            cgroup = row.get('ControlGroup')
            # A unit that is gone, or that someone else has re-weighted since, is no longer ours to touch.
            if row.get('LoadState') == 'loaded' and (row.get('CPUWeight') == str(entry['lowered'])
                                                     or cgroup and self.weight(cgroup) == entry['lowered']):
                try:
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


def control(host, front, backgrounds, thresholds, shadow, stop, clock, cpus, emit):
    """One activation: a decision every five seconds until told to stop or until everything must go back."""
    policy = PolicyController(thresholds=thresholds)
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

    policy.activate(uuid.uuid4().hex, 'native', (front['unit'], front['identity']), tasks(captured, {}), 'rule',
                    shadow=shadow)
    emit(encode({'protecting': front['unit'], 'shadow': shadow,
                 'backgrounds': {row['unit']: row['importance'] for row in backgrounds}}))
    before, at, index = sample(), clock(), 0
    while not stop.wait(max(0., at + WINDOW - clock())):
        elapsed, at = clock() - at, clock()
        try:
            shown = host.show(list(captured))
            current = {name: unit['identity'] for name, unit in ((name, host.unit(row)) for name, row in shown.items())
                       if unit}
            after = sample()
        except (OSError, RuntimeError):
            current, after = captured, None
        used, waited = {}, -1
        if before and after:
            used = {name: after[name][0] - before[name][0] for name in captured}
            waited = after[front['unit']][1] - before[front['unit']][1]
        # A unit whose kernel weight is not what we left it at has been changed behind our back.
        valid = (abs(elapsed - WINDOW) <= TOLERANCE and waited >= 0 and all(value >= 0 for value in used.values())
                 and all(host.weight(row['cgroup']) == (row['lowered'] if levels[row['unit']] else row['weight'])
                         for row in backgrounds))
        before, span = after, elapsed * 1e6
        stalled = min(1., waited / span) if valid else None
        cpu = {row['unit']: min(100., 100 * used[row['unit']] / (span * cpus)) for row in backgrounds} if valid else {}
        # Logical windows: the controller insists on exactly five seconds, real time only paces and scales.
        window = CpuWindow(WINDOW * index, WINDOW * (index + 1), stalled, sum(cpu.values()) if valid else None, valid)
        index += 1
        decision = policy.observe(window, tasks(current, cpu), (front['unit'], current.get(front['unit'])))
        action, target, reason = decision.action, decision.target, decision.reason
        if action == 'restore' and used[front['unit']] >= QUIET_USEC:
            # Relief looks like recovery: giving the weight back now would bring the stall straight back.
            action, target, reason = 'hold', None, 'restore deferred: protected unit still busy'
        elif action in ('lower', 'restore'):
            row = next(row for row in backgrounds if row['unit'] == target)
            request = uuid.uuid4().hex
            policy.command_sent(request, decision)
            if action == 'lower' and not host.lower(row):
                action, reason = 'restore_all', 'unit changed before the write took effect'
            elif (action == 'restore' and host.restore(target)) or not policy.acknowledge(
                    request, target, row['identity'], decision.nice, window.end):
                raise RuntimeError(f'{target}: the CPU weight change could not be confirmed')
            else:
                interventions += action == 'lower'
                levels[target], order[target] = decision.nice, interventions if action == 'lower' else None
        emit(encode({'window': index, 'valid': valid, 'action': action, 'target': target, 'reason': reason,
                     'stall_pct': round(100 * stalled, 2) if valid else None,
                     'background_cpu_pct': round(sum(cpu.values()), 1) if valid else None}))
        if action == 'restore_all':
            return


def run(args, stop, host=None, clock=time.monotonic, cpus=None, emit=partial(print, flush=True)):
    if not 0 <= args.recovery_pct < args.overload_pct <= 100:
        raise ValueError('--overload-pct must be above --recovery-pct, both between 0 and 100')
    host = host or Host()
    problems = host.check()
    if problems:
        print('\n'.join(problems), file=sys.stderr)
        return 2
    lock, waiting = host.lock(), None
    try:
        while not stop.is_set():
            host.restore()  # a killed run's leftovers, before any weight is captured as "original"
            try:
                front, backgrounds = host.resolve(args.protect, args.background)
            except (ValueError, RuntimeError) as exc:
                if str(exc) != waiting:
                    waiting = str(exc)
                    emit(encode({'waiting': waiting}))
                stop.wait(WINDOW)
                continue
            waiting = None
            control(host, front, backgrounds, (args.overload_pct / 100, args.recovery_pct / 100), args.shadow,
                    stop, clock, cpus or os.cpu_count(), emit)
    finally:
        failed = host.restore()
        lock.close()
    if failed:
        print(f'Could not restore {", ".join(failed)}. Run `adaptive-os native restore` to retry.', file=sys.stderr)
    return 1 if failed else 0


def command(args, stop, host=None):
    host = host or Host()
    if args.action == 'run':
        return run(args, stop, host)
    problems = host.check()
    if problems:
        print('\n'.join(problems), file=sys.stderr)
        return 2
    if args.action == 'check':
        print('Supported: this login session can re-weight its own units.')
        return 0
    lock = host.lock()
    try:
        failed = host.restore()
    finally:
        lock.close()
    if failed:
        print(f'Could not restore {", ".join(failed)}.', file=sys.stderr)
    return 1 if failed else 0
