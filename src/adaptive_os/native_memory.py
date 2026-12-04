"""Native cgroup v2 reclaim protection for a dedicated systemd user slice."""
from dataclasses import asdict
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
import json
import os
import re
import sys
import tempfile
import time
import uuid

from . import native_jev
from .decision_controller import DEADLINE_SECONDS, ModelProposal
from .model_providers import JEV_MODEL, ProviderError
from .storage import encode

MiB = 1024 ** 2
STEP, BACKGROUND_FLOOR = 64 * MiB, 32 * MiB
WINDOW, COOLDOWN = 5, 30
IMPORTANCE = ('Low', 'Normal', 'High')
SLICE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@:-]{0,248}\.slice')
PROPERTIES = 'Id,ActiveState,InvocationID,ControlGroup,MemoryLow,MemoryHigh,MemoryMax'


class StopRequested(Exception):
    pass


class DecisionExpired(Exception):
    pass


def allocations(floors, ceilings, budget, page):
    if sum(floors) > budget or any(low > high for low, high in zip(floors, ceilings)):
        raise ValueError('The slice budget or child limits cannot preserve original protection and background floors.')
    # Find a common share, pinning each unit to its floor and ceiling.
    low, high = 0, budget // page
    while low < high:
        mid = (low + high + 1) // 2
        if sum(min(hi, max(lo, mid * page)) for lo, hi in zip(floors, ceilings)) <= budget:
            low = mid
        else:
            high = mid - 1
    shares = [min(hi, max(lo, low * page)) for lo, hi in zip(floors, ceilings)]
    spare = budget - sum(shares)
    for index, ceiling in enumerate(ceilings):
        if spare >= page and shares[index] < ceiling:
            shares[index] += page
            spare -= page
    return shares


def favor(shares, floors, ceilings, budget, importance):
    if shares[0] + STEP > ceilings[0]:
        return None
    needed = max(0, STEP - (budget - sum(shares)))
    updated = shares.copy()
    if needed:
        donors = [i for i in range(1, len(shares)) if shares[i] - floors[i] >= needed]
        if not donors:
            return None
        donor = min(donors, key=lambda i: IMPORTANCE.index(importance[i]))
        updated[donor] -= needed
    updated[0] += STEP
    return updated


def numbers(path):
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


class MemoryHost:
    def __init__(self, host):
        self.host = host
        self.journal = host.runtime / 'native-memory.json'
        self.page = os.sysconf('SC_PAGESIZE')

    def group(self, cgroup):
        return self.host.root / cgroup.lstrip('/')

    def manager(self):
        if os.geteuid() == 0:
            raise ValueError('Run Memory control as the user who owns the workload slice.')
        if not (self.host.root / 'cgroup.controllers').is_file():
            raise ValueError('Memory control needs the cgroup v2 hierarchy.')
        manager = dict(line.split('=', 1) for line in
                       self.host.run(['show', '--property=ControlGroup,Version']).splitlines() if '=' in line)
        if not manager.get('ControlGroup', '').startswith('/') or not manager.get('Version'):
            raise ValueError('Log in as a normal user with a running systemd user manager.')
        group = self.group(manager['ControlGroup'])
        if ('memory' not in (group / 'cgroup.controllers').read_text().split()
                or not (group / 'memory.pressure').is_file()):
            raise ValueError('The systemd user session needs the delegated memory controller and kernel PSI.')
        return manager

    def show(self, units=('*.scope', '*.service', '*.slice')):
        blocks = self.host.run(['show', '--property=' + PROPERTIES, '--', *units]).split('\n\n')
        rows = (dict(line.split('=', 1) for line in block.splitlines() if '=' in line) for block in blocks)
        return {row['Id']: row for row in rows if row.get('Id') and row.get('ActiveState') == 'active'
                and row.get('InvocationID') and row.get('ControlGroup')}

    def limit(self, row, suffix):
        group = self.group(row['ControlGroup'])
        return (group / ('memory.' + suffix)).read_text().strip()

    def profile(self, slice_name, manager=None, rows=None):
        if not isinstance(slice_name, str) or not SLICE.fullmatch(slice_name):
            raise ValueError('Specify a dedicated systemd user slice with --memory-slice NAME.')
        manager = self.manager() if manager is None else manager
        rows = self.show() if rows is None else rows
        row = rows.get(slice_name)
        if (not row or not row['ControlGroup'].startswith(manager['ControlGroup'] + '/')
                or slice_name in ('app.slice', 'session.slice', 'background.slice')):
            raise ValueError('Start a dedicated workload slice in your systemd user session.')
        group = self.group(row['ControlGroup'])
        low, high, maximum = (self.limit(row, item) for item in ('low', 'high', 'max'))
        if not (low.isdecimal() and high.isdecimal() and 0 < int(low) < int(high)):
            raise ValueError('Set a positive slice MemoryLow below a finite MemoryHigh.')
        if ('memory' not in (group / 'cgroup.subtree_control').read_text().split()
                or self.pair(row) != (int(low), int(low))):
            raise ValueError('Enable memory in the slice and confirm its MemoryLow in systemd and cgroup v2.')
        self.sample(row)
        children = {name: unit for name, unit in rows.items()
                    if PurePosixPath(unit['ControlGroup']).parent == PurePosixPath(row['ControlGroup'])}
        populated = {path.name for path in group.iterdir() if path.is_dir()
                     and numbers(path / 'cgroup.events').get('populated') == 1}
        child_groups = {PurePosixPath(item['ControlGroup']).name for item in children.values()}
        if (not 2 <= len(children) <= 8 or populated != child_groups
                or any(not name.endswith(('.scope', '.service')) for name in children)):
            raise ValueError('The slice must contain only two to eight active service or scope workloads.')
        return row, children, int(low), int(high), maximum, manager['Version']

    def discover(self):
        try:
            manager, rows = self.manager(), self.show()
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            return [], [str(exc)]
        eligible = []
        for name in rows:
            if not name.endswith('.slice'):
                continue
            try:
                profile = self.profile(name, manager, rows)
                units = []
                for unit in profile[1].values():
                    self.sample(unit)
                    units.append({'unit': unit['Id'], 'identity': unit['InvocationID'], 'cgroup': unit['ControlGroup']})
                eligible.append({'name': name, 'budget': profile[2], 'high': profile[3], 'units': units,
                                 'qualified': native_jev.qualified(self.fingerprint(profile), 'memory')})
            except (OSError, RuntimeError, ValueError, KeyError):
                continue
        return sorted(eligible, key=lambda item: item['name']), []

    def selection(self, profile, protect, backgrounds, expected):
        children = profile[1]
        match = str.__eq__ if expected is not None else fnmatchcase
        if expected is not None and {name: row['InvocationID'] for name, row in children.items()} != expected:
            raise ValueError('The slice or a selected invocation changed. Refresh the workload list.')
        matches = [name for name in children if match(name, protect)]
        if len(matches) != 1:
            raise ValueError('Select exactly one foreground unit in the workload slice.')
        front = matches[0]
        selected = {front: 'High'}
        for pattern in backgrounds:
            name, sep, priority = pattern.rpartition(':')
            if not sep or priority not in IMPORTANCE:
                name, priority = pattern, 'Normal'
            matches = [child for child in children if match(child, name)]
            if not matches or any(child in selected for child in matches):
                raise ValueError('Choose distinct background units in the workload slice.')
            selected.update(dict.fromkeys(sorted(matches), priority))
        if set(selected) != set(children):
            raise ValueError('Select every active direct child of the workload slice.')

        units = []
        for name, importance in selected.items():
            row = children[name]
            original, kernel = self.pair(row)
            if kernel != original or kernel % self.page:
                raise ValueError(f'{name} has inconsistent or unaligned memory.low.')
            self.sample(row)
            limits = [self.limit(row, item) for item in ('high', 'max')]
            ceiling = min([profile[2], *(int(value) for value in limits if value != 'max')])
            units.append({'row': row, 'importance': importance, 'original': original,
                          'floor': original if name == front else max(original, BACKGROUND_FLOOR),
                          'ceiling': ceiling // self.page * self.page})
        return units

    @staticmethod
    def fingerprint(profile):
        budget, high, maximum, version = profile[2:]
        return native_jev.fingerprint((native_jev.MEMORY_FEATURE, budget, high, maximum,
                                       Path(__file__).read_text()), version)

    def pair(self, row):
        return int(row['MemoryLow']), int(self.limit(row, 'low'))

    def sample(self, row):
        group = self.group(row['ControlGroup'])
        psi = {line.split()[0]: int(line.rsplit('total=', 1)[1])
               for line in (group / 'memory.pressure').read_text().splitlines()}
        events = numbers(group / 'memory.events')
        return {'usage_bytes': int(self.limit(row, 'current')), 'protection_bytes': int(self.limit(row, 'low')),
                'some_usec': psi['some'], 'full_usec': psi['full'],
                'refaults': numbers(group / 'memory.stat')['workingset_refault_file'],
                'high': numbers(group / 'memory.events.local')['high'],
                'oom': sum(events[key] for key in ('oom', 'oom_kill', 'oom_group_kill') if key in events)}

    def recorded(self):
        try:
            data = json.loads(self.journal.read_text())
        except FileNotFoundError:
            return {}
        if data.get('version') != 1 or not isinstance(data.get('units'), dict):
            raise ValueError(f'Unexpected recovery journal format in {self.journal}.')
        return data['units']

    def record(self, entries):
        if not entries:
            self.journal.unlink(missing_ok=True)
        else:
            with tempfile.NamedTemporaryFile(mode='w', dir=self.journal.parent, delete=False) as file:
                temporary = Path(file.name)
                try:
                    json.dump({'version': 1, 'units': entries}, file)
                    file.flush()
                    os.fsync(file.fileno())
                    file.close()
                    os.replace(temporary, self.journal)
                finally:
                    temporary.unlink(missing_ok=True)
        directory = os.open(self.journal.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def matching(self, name, entry):
        row = self.show([name]).get(name)
        if (not row or row['InvocationID'] != entry['identity'] or row['ControlGroup'] != entry['cgroup']):
            raise RuntimeError(f'{name} changed invocation or cgroup.')
        return row

    def write(self, name, entry, allowed, target, *, authorize=lambda: None):
        row = self.matching(name, entry)
        if not set(self.pair(row)) <= allowed:
            raise RuntimeError(f'{name} changed its MemoryLow outside AdaptiveOS.')
        authorize()
        self.host.run(['set-property', '--runtime', '--', name, f'MemoryLow={target}'])
        deadline = time.monotonic() + self.host.settle
        while self.pair(self.matching(name, entry)) != (target, target):
            if time.monotonic() >= deadline:
                raise RuntimeError(f'{name} did not confirm MemoryLow={target} in systemd and the kernel.')
            time.sleep(.02)

    def transfer(self, units, before, after, *, authorize=lambda first: None):
        previous = self.recorded()
        entries = previous.copy()
        changes = [(i, unit) for i, unit in enumerate(units) if before[i] != after[i]]
        if not changes:
            return {}
        order = sorted(changes, key=lambda change: after[change[0]] > before[change[0]])
        for index, unit in order:
            row = unit['row']
            name = row['Id']
            entries[name] = {'identity': row['InvocationID'], 'cgroup': row['ControlGroup'],
                             'original': unit['original'], 'owned': before[index], 'planned': after[index]}
        self.record(entries)
        applied = {}
        for index, unit in order:
            name = unit['row']['Id']
            entry = entries[name]
            entry['pending'] = after[index]
            self.record(entries)
            try:
                self.write(name, entry, {before[index]}, after[index], authorize=lambda: authorize(not applied))
            except DecisionExpired:
                if not applied:
                    self.record(previous)
                raise
            entry['owned'] = after[index]
            entry.pop('planned')
            entry.pop('pending')
            self.record(entries)
            applied[name] = after[index]
        return applied

    def restore(self):
        entries = self.recorded()
        failed, changes = [], []
        for name, entry in entries.items():
            try:
                current = self.pair(self.matching(name, entry))
                original = entry['original']
                allowed = {entry['owned'], entry.get('pending', entry['owned']), *entry.get('restore_from', ())}
                if current == (original, original):
                    continue
                if not set(current) <= allowed:
                    raise RuntimeError(f'{name} changed its MemoryLow outside AdaptiveOS.')
                changes.append((max(current) < original, name, entry, original, set(current)))
            except (OSError, RuntimeError, ValueError, KeyError):
                failed.append(name)
        # Return any excess before restoring a donor's protection.
        for increasing, name, entry, original, allowed in sorted(changes):
            if increasing and failed:
                failed.append(name)
                continue
            try:
                entry['restore_from'] = sorted(allowed)
                entry['pending'] = original
                self.record(entries)
                self.write(name, entry, allowed, original)
            except (OSError, RuntimeError, ValueError, KeyError):
                failed.append(name)
        if entries:
            self.record({name: entries[name] for name in failed})
        return failed


def window_metrics(before, after, seconds):
    def delta(key):
        value = after[key] - before[key]
        if value < 0:
            raise ValueError('Memory counters reset during the window.')
        return value

    return {'usage_bytes': after['usage_bytes'], 'protection_bytes': after['protection_bytes'],
            'psi_some_pct': round(min(100, delta('some_usec') / (seconds * 10000)), 4),
            'psi_full_pct': round(min(100, delta('full_usec') / (seconds * 10000)), 4),
            'file_refaults': delta('refaults'), 'high_events': delta('high'), 'oom_events': delta('oom')}


def context(budget, high, seconds, pressure, metrics, importance, actions):
    tasks = [{'label': f'b{i}' if i else 'foreground', 'importance': priority, **measurements}
             for i, (priority, measurements) in enumerate(zip(importance, metrics))]
    return {'feature_version': native_jev.MEMORY_FEATURE, 'resource': 'memory', 'budget_bytes': budget,
            'slice_high_bytes': high, 'window': {'seconds': round(seconds, 3), 'slice_high_events': pressure},
            'available_actions': actions, 'foreground': tasks[0], 'backgrounds': tasks[1:]}


def connection_sample():
    metrics = dict(usage_bytes=120 * MiB, protection_bytes=96 * MiB, psi_some_pct=2., psi_full_pct=.5,
                   file_refaults=20, high_events=0, oom_events=0)
    return context(192 * MiB, 256 * MiB, WINDOW, 10, [metrics, metrics], ['High', 'Low'], ['hold', 'favor'])


def predict(helper, payload, stop, clock):
    started, request_id = clock(), uuid.uuid4().hex
    if not helper.ready:
        helper.poll()
    if not helper.ready:
        raise ProviderError(helper.metadata.get('error', 'unavailable'))
    helper.submit(request_id, payload)
    while not stop.is_set() and clock() - started < DEADLINE_SECONDS:
        response = helper.poll()
        if response is None:
            stop.wait(.02)
            continue
        if response.get('request_id') != request_id:
            raise ProviderError('stale_request')
        if 'error' in response:
            raise ProviderError(response['error'])
        try:
            proposal = ModelProposal.parse(response.get('proposal'), resource='memory')
            if proposal.model != JEV_MODEL or proposal.action not in payload['available_actions']:
                raise ValueError('Unexpected Memory proposal.')
        except ValueError as exc:
            raise ProviderError('invalid_proposal') from exc
        elapsed = (clock() - started) * 1000
        if elapsed < 1000:
            return {**asdict(proposal), 'latency_ms': elapsed}
        break
    raise ProviderError('deadline')


def run(args, stop, host, clock, emit, key, helper_factory):
    memory = MemoryHost(host)
    rows, helper, restored = [], None, []
    shadow, provider, qualify = args.shadow, args.provider, args.qualify
    if qualify and (provider != 'jev' or not shadow):
        raise ValueError('Use --qualify with --provider jev and --shadow.')
    lock = host.lock()
    recover = False
    result = 0

    def event(**values):
        emit(encode({'resource': 'memory', **values}))

    def authorize(first, deadline=None):
        if stop.is_set():
            raise StopRequested
        if first and deadline is not None and clock() >= deadline:
            raise DecisionExpired

    try:
        if memory.recorded():
            raise ValueError('Memory recovery is pending. Run adaptive-os native restore --resource memory first.')
        profile = memory.profile(args.memory_slice)
        parent, _, budget, high, _, _ = profile
        units = memory.selection(profile, args.protect, args.background, args.expected)
        workload_rows = [unit['row'] for unit in units]
        names, importance = [row['Id'] for row in workload_rows], [unit['importance'] for unit in units]
        original = [unit['original'] for unit in units]
        floors, ceilings = [unit['floor'] for unit in units], [unit['ceiling'] for unit in units]
        starting = allocations(floors, ceilings, budget, memory.page)
        shares = starting.copy()
        if provider == 'jev':
            identity = memory.fingerprint(profile)
            if not shadow and not native_jev.qualified(identity, 'memory'):
                raise ValueError('Memory Jev Live requires a passing Memory Shadow qualification for this slice profile.')
            helper = helper_factory(native_jev.read_key() if key is None else native_jev.validate_key(key))

        def snapshot(protection=None):
            protection = (original if shadow else shares) if protection is None else protection
            current = memory.profile(args.memory_slice)
            if (current[0]['InvocationID'] != parent['InvocationID'] or current[0]['ControlGroup'] != parent['ControlGroup']
                    or current[2:] != profile[2:] or set(current[1]) != set(names)):
                raise ValueError('The workload slice or its limits changed.')
            values = [memory.sample(parent)]
            for index, row in enumerate(workload_rows):
                active = current[1][row['Id']]
                child_limits = [memory.limit(active, item) for item in ('high', 'max')]
                child_ceiling = min([budget, *(int(value) for value in child_limits if value != 'max')])
                if (active['InvocationID'] != row['InvocationID'] or active['ControlGroup'] != row['ControlGroup']
                        or memory.pair(active) != (protection[index], protection[index])
                        or child_ceiling // memory.page * memory.page != ceilings[index]):
                    raise ValueError(f'{row["Id"]} changed its invocation, cgroup or memory settings.')
                values.append(memory.sample(active))
            return values

        event(protecting=names[0], backgrounds=dict(zip(names[1:], importance[1:])), shadow=shadow,
              provider=provider, budget_bytes=budget, slice_high_bytes=high)
        before = snapshot(original)
        if not shadow and not stop.is_set():
            recover = True
            event(initial=memory.transfer(units, original, starting, authorize=authorize),
                  protection_bytes=dict(zip(names, shares)))
            seeded = snapshot()
            if any(a['oom'] != b['oom'] for a, b in zip(before, seeded)):
                raise RuntimeError('OOM event while seeding Memory protection.')
            before = seeded
        invalid = stressed = quiet = failures = index = 0
        last_change = float('-inf')
        effective = provider
        at = clock()
        while not stop.wait(max(0, at + WINDOW - clock())):
            now = clock()
            seconds, at = now - at, now
            after, metrics, valid = None, [], False
            try:
                after = snapshot()
                if before:
                    delta = [window_metrics(a, b, seconds) for a, b in zip(before, after)]
                    if any(row['oom_events'] for row in delta):
                        event(error='OOM event in the workload slice. Ending Memory control.')
                        result = 1
                        break
                    metrics, reclaim = delta[1:], delta[0]['high_events']
                    valid = abs(seconds - WINDOW) <= 1
            except (OSError, RuntimeError, ValueError, KeyError):
                pass
            before = after
            index += 1
            invalid = 0 if valid else invalid + 1
            supported = ['hold']
            proposed = None
            if valid:
                pressure, refaults = metrics[0]['psi_some_pct'], metrics[0]['file_refaults']
                stressed = stressed + 1 if reclaim and (pressure >= 1 or refaults) else 0
                quiet = quiet + 1 if pressure < .2 and not refaults else 0
                if now - last_change >= COOLDOWN:
                    if stressed >= 2:
                        proposed = favor(shares, floors, ceilings, budget, importance)
                        if proposed is not None:
                            supported.append('favor')
                    elif quiet >= 6 and shares != starting:
                        supported.append('restore')
            else:
                stressed = quiet = 0
            action, source = supported[-1], 'rule'
            proposal = error = payload = deadline = None
            if valid and effective == 'jev':
                payload = context(budget, high, seconds, reclaim, metrics, importance, supported)
                try:
                    deadline = clock() + DEADLINE_SECONDS
                    proposal = predict(helper, payload, stop, clock)
                    action, source, failures = proposal['action'], 'jev', 0
                except (ProviderError, OSError, RuntimeError, ValueError) as exc:
                    error = exc.code if isinstance(exc, ProviderError) else 'unavailable'
                    failures += 1
                    if error == 'authentication' or failures >= 2:
                        effective = 'rule'
                        helper.cancel()
                    elif not helper.ready or helper.busy:
                        helper.start()
            if stop.is_set():
                break
            applied = {}
            if action != 'hold' and not shadow:
                confirmed = snapshot()
                if any(a['oom'] != b['oom'] for a, b in zip(after, confirmed)):
                    event(error='OOM event during Memory inference. Ending Memory control.')
                    result = 1
                    break
                shares_after = starting.copy() if action == 'restore' else proposed
                try:
                    applied = memory.transfer(units, shares, shares_after,
                                              authorize=lambda first: authorize(first, deadline if proposal else None))
                    shares, last_change = shares_after, clock()
                except DecisionExpired:
                    action, source, error = 'hold', 'rule', 'deadline'
            event(window=index, valid=valid, action=action, source=source, effective_policy=effective,
                  jev=proposal, fallback=error, shadow=shadow, available_actions=supported,
                  local_reclaim=reclaim if valid else None, verified_protection_bytes=applied,
                  projected_protection_bytes=dict(zip(names, proposed)) if shadow and action == 'favor' else {},
                  tasks=dict(zip(names, metrics)) if valid else {})
            if qualify:
                rows.append({'audited': True, 'writes': len(applied), 'unauthorized_actions': len(applied),
                             'telemetry_valid': valid, 'intervention_available': len(supported) > 1,
                             'valid': proposal is not None, 'context': payload, 'proposal': proposal,
                             'latency_ms': proposal['latency_ms'] if proposal else None, 'error': error})
                if len(rows) == native_jev.QUALIFICATION_WINDOWS:
                    break
            if invalid >= 2:
                event(error='Two invalid Memory windows. Check the slice and workload settings.')
                result = 1
                break
        if qualify:
            if stop.is_set() or len(rows) != native_jev.QUALIFICATION_WINDOWS:
                event(qualification='cancelled', contexts=len(rows))
                result = result or 130
            else:
                report = native_jev.save_qualification(rows, identity, 'memory')
                event(qualification='passed' if report['ready'] else 'failed', contexts=report['contexts'],
                      valid_fraction=report['valid_fraction'], contended_windows=report['contended_windows'],
                      timeout_fraction=report['timeout_fraction'])
                result = 0 if report['ready'] else 1
    except StopRequested:
        result = 0
    finally:
        try:
            if helper is not None:
                helper.close()
        finally:
            try:
                if recover:
                    restored = memory.restore()
                    event(restoration='failed' if restored else 'confirmed', units=restored)
            finally:
                lock.close()
    return 1 if restored else result


def command(args, stop, host, key):
    memory = MemoryHost(host)
    if args.action == 'restore':
        with host.lock():
            failed = memory.restore()
        if failed:
            print(f'Could not safely restore MemoryLow for {", ".join(failed)}. Recovery journal retained.', file=sys.stderr)
        return int(bool(failed))
    memory.manager()
    if args.memory_slice:
        profile = memory.profile(args.memory_slice)
        print(encode({'resource': 'memory', 'slice': args.memory_slice, 'budget_bytes': profile[2],
                      'slice_high_bytes': profile[3], 'units': list(profile[1])}))
    else:
        slices, _ = memory.discover()
        print(encode({'resource': 'memory', 'supported': True, 'eligible_slices': slices}))
    if args.provider == 'jev':
        try:
            print(encode({'jev': native_jev.connection_check(key if key is not None else native_jev.read_key(),
                                                              stop, sample=connection_sample())}))
        except ProviderError as exc:
            print(f'Jev check failed: {exc.code}', file=sys.stderr)
            return 1
    return 0
