#!/usr/bin/env python3
"""Verify an installed Linux preview under repeatable, slice-local reclaim pressure."""

import argparse
from contextlib import ExitStack, contextmanager
from getpass import getpass
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
import json
import math
import os
import random
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from adaptive_os import native_jev, native_linux, native_memory, native_ui
from adaptive_os.cli import stopping
from adaptive_os.native_linux import systemctl

MiB = native_memory.MiB
PAGE, REQUESTS_PER_SECOND = 64 * 1024, 24
READS_PER_REQUEST = 96
FOREGROUND, BACKGROUND = 144 * MiB, 256 * MiB
EXPECTED_SPLIT = [160 * MiB, 32 * MiB]
SCRIPT = Path(__file__).resolve()
PYTHON = sys.executable


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')


def dataset(path, size):
    with path.open('wb') as output:
        block = b'\xab' * MiB
        for _ in range(size // MiB):
            output.write(block)
        output.flush()
        os.fsync(output.fileno())
        os.posix_fadvise(output.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def foreground(path, port_file):
    with path.open('rb', buffering=0) as data:
        size = path.stat().st_size
        while data.read(MiB):
            pass
        os.posix_fadvise(data.fileno(), 0, 0, os.POSIX_FADV_RANDOM)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                rng = random.Random(int(self.path[1:]))
                for _ in range(READS_PER_REQUEST):
                    os.pread(data.fileno(), PAGE, rng.randrange(size // PAGE) * PAGE)
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'ok')

        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            port_file.write_text(str(server.server_port))
            server.serve_forever()


def background(path, progress, buffer_mib):
    total, size = 0, path.stat().st_size
    buffer = bytearray(buffer_mib * MiB)
    with path.open('rb', buffering=0) as data:
        while True:
            started = time.monotonic()
            for _ in range(8):
                block = os.pread(data.fileno(), 2 * MiB, total % size)
                if buffer:
                    start = total % len(buffer)
                    buffer[start:start + len(block)] = block
                total += 2 * MiB
            progress.with_suffix('.new').write_text(str(total))
            progress.with_suffix('.new').replace(progress)
            time.sleep(max(0, started + .125 - time.monotonic()))


def controller():
    settings = json.loads(sys.stdin.readline())
    key = settings.pop('key', None)
    with stopping() as stop:
        return native_linux.run(native_linux.RunOptions(**settings), stop, key=key)


def wait_for(description, condition, deadline, stop):
    while time.monotonic() < deadline and not stop.wait(.15):
        value = condition()
        if value:
            return value
    raise RuntimeError(f'Timed out or stopped while waiting for {description}.')


def mem_available():
    with open('/proc/meminfo') as info:
        return next(int(line.split()[1]) // 1024 for line in info if line.startswith('MemAvailable:'))


def percentile(values, rate):
    return round(sorted(values)[math.ceil(rate * len(values)) - 1], 3)


class Fixture:
    def __init__(self, directory, stop, runtime, buffer_mib=0):
        self.directory, self.stop, self.runtime = directory, stop, runtime
        self.buffer_mib = buffer_mib
        stem = 'adaptiveosmem' + secrets.token_hex(5)
        self.slice = stem + '.slice'
        self.units = [stem + '-' + name + '.service' for name in ('http', 'reader')]
        self.host = native_memory.MemoryHost(native_linux.Host())
        self.running = threading.Event()
        self.latencies, self.low_samples = [], 0
        self.client = None
        self.progress = directory / 'reader.bytes'

    def start_worker(self, unit, *args):
        env = {key: value for key, value in os.environ.items() if key not in ('JEV_API_KEY', 'TYPESAFE_API_KEY')}
        subprocess.run(['systemd-run', '--user', '--quiet', '--collect', f'--unit={unit}', f'--slice={self.slice}',
                        f'--property=RuntimeMaxSec={self.runtime}', '--', PYTHON, str(SCRIPT), *map(str, args)],
                       env=env, check=True, timeout=15)

    def __enter__(self):
        if mem_available() < 448:
            raise RuntimeError('The EC2 fixture needs at least 448 MiB MemAvailable before starting.')
        if shutil.disk_usage(self.directory).free < 1000 * MiB:
            raise RuntimeError('The fixture needs 1 GiB free disk space.')
        front_file, background_file = (self.directory / f'{name}.bin' for name in ('front', 'back'))
        dataset(front_file, FOREGROUND)
        dataset(background_file, BACKGROUND)
        try:
            systemctl(['start', self.slice])
            systemctl(['set-property', '--runtime', self.slice, f'MemoryLow={192 * MiB}',
                       f'MemoryHigh={256 * MiB}', f'MemoryMax={384 * MiB}'])
            port = self.directory / 'http.port'
            self.start_worker(self.units[0], 'http', front_file, port)
            def ready_port():
                return int(port.read_text() or '0') if port.exists() else None

            self.port = wait_for('the warmed HTTP service', ready_port, time.monotonic() + 25, self.stop)
            front = self.host.show([self.units[0]])[self.units[0]]
            resident = native_memory.numbers(self.host.group(front['ControlGroup']) / 'memory.stat')['file']
            if resident < 100 * MiB:
                raise RuntimeError(f'Only {resident // MiB} MiB of the warmed file was charged to the foreground.')
            self.start_worker(self.units[1], 'reader', background_file, self.progress, self.buffer_mib)
            wait_for('background reads', self.progress.exists, time.monotonic() + 15, self.stop)
            self.profile = self.host.profile(self.slice)
            self.rows = [self.profile[1][unit] for unit in self.units]
            self.oom = self.host.sample(self.profile[0])['oom']
            if self.oom:
                raise RuntimeError('OOM event during workload setup.')
            self.client = threading.Thread(target=self.requests)
            self.client.start()
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def __exit__(self, *exc):
        self.running.set()
        if self.client is not None:
            self.client.join(3)
        systemctl(['stop', self.slice])
        systemctl(['revert', self.slice, *self.units])
        live = self.host.show([self.slice, *self.units])
        if live:
            raise RuntimeError(f'Fixture units are still active: {list(live)}.')

    def requests(self):
        scheduled, index = time.monotonic(), 0
        while not self.running.wait(max(0, scheduled - time.monotonic())):
            started = time.monotonic()
            connection = HTTPConnection('127.0.0.1', self.port, timeout=2)
            try:
                connection.request('GET', f'/{index}')
                response = connection.getresponse()
                okay = response.status == 200 and response.read() == b'ok'
            except OSError:
                okay = False
            finally:
                connection.close()
            self.latencies.append((started, (time.monotonic() - started) * 1000, okay))
            index += 1
            scheduled = max(scheduled + 1 / REQUESTS_PER_SECOND, time.monotonic())

    def healthy(self):
        self.low_samples = self.low_samples + 1 if mem_available() < 160 else 0
        if self.low_samples >= 2 or self.host.sample(self.profile[0])['oom'] != self.oom:
            raise RuntimeError('EC2 memory safety threshold reached.')
        if set(self.host.show(self.units)) != set(self.units):
            raise RuntimeError('A workload exited before the end of its trial.')

    def shares(self):
        current = self.host.show(self.units)
        result = [self.host.pair(current[name]) for name in self.units]
        if any(systemd != kernel for systemd, kernel in result):
            raise RuntimeError('Systemd and kernel report different protection values.')
        return [kernel for _, kernel in result]

    def static(self, share):
        for unit in self.units:
            systemctl(['set-property', '--runtime', unit, f'MemoryLow={share}'])
        if self.shares() != [share, share]:
            raise RuntimeError('Static protection was not confirmed in the kernel.')

    def observe(self, seconds, watch=lambda: None):
        end = time.monotonic() + seconds
        while not self.stop.is_set() and time.monotonic() < end:
            self.healthy()
            if result := watch():
                return result
            self.stop.wait(min(1., max(0, end - time.monotonic())))
        if self.stop.is_set():
            raise InterruptedError('Verification stopped.')
        return None

    def snapshot(self):
        return [self.host.sample(row) for row in [self.profile[0], *self.rows]]


class Controller:
    def __init__(self, fixture, log, mode, key=None):
        self.log = log
        options = dict(protect=fixture.units[0], background=[fixture.units[1] + ':Low'],
                       resource='memory', memory_slice=fixture.slice, provider='rule' if mode == 'rule' else 'jev',
                       shadow=mode == 'shadow', qualify=mode == 'shadow', key=key)
        environment = {name: value for name, value in os.environ.items()
                       if name not in ('JEV_API_KEY', 'TYPESAFE_API_KEY')}
        with log.open('w') as output:
            self.process = subprocess.Popen([PYTHON, str(SCRIPT), 'controller'], stdin=subprocess.PIPE,
                                            stdout=output, stderr=subprocess.STDOUT, text=True, env=environment)
        with self.process.stdin as pipe:
            pipe.write(json.dumps(options) + '\n')

    def events(self):
        events = []
        for line in self.log.read_text().splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        return events

    def check(self):
        code = self.process.poll()
        if code is not None:
            if code:
                raise RuntimeError(f'Controller exited with {code}. See {self.log}.')
            return True
        return False

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            raise RuntimeError(f'Controller could not stop cleanly. See {self.log}.')


@contextmanager
def running(fixture, log, mode, key=None):
    controller = Controller(fixture, log, mode, key)
    try:
        yield controller
    finally:
        try:
            controller.close()
        finally:
            with fixture.host.host.lock():
                if fixture.host.restore():
                    raise RuntimeError('Fixture controller could not recover its MemoryLow settings.')


def exercise(fixture, output, key=None, reuse_qualification=False):
    original = fixture.shares()
    if original != [0, 0]:
        raise RuntimeError('Fixture expected default child protection at startup.')
    if key and reuse_qualification:
        identity = fixture.host.fingerprint(fixture.profile)
        if not native_jev.qualified(identity, 'memory'):
            raise RuntimeError('The current fixture does not match a passing Memory qualification.')
        shutil.copyfile(native_jev.readiness_path('memory'), output / 'qualification.json')
        print('Reusing the passing Memory qualification for this slice profile.', flush=True)
    elif key:
        print('Auditing 100 live Memory Shadow windows.', flush=True)
        with running(fixture, output / 'shadow.jsonl', 'shadow', key) as shadow:
            def qualified():
                if fixture.shares() != original:
                    raise RuntimeError('Protection changed in Shadow.')
                if shadow.check():
                    return next((item for item in shadow.events() if item.get('qualification') == 'passed'), None)
                return None

            receipt = fixture.observe(540, qualified)
            if not receipt:
                raise RuntimeError('Memory Shadow did not qualify.')
            shutil.copyfile(native_jev.readiness_path('memory'), output / 'qualification.json')

    mode = 'jev' if key else 'rule'
    evidence = {'source': mode, 'original_bytes': original, 'reader_buffer_mib': fixture.buffer_mib,
                'graceful': None, 'forced': None}
    for forced in (False, True):
        label = 'forced' if forced else 'graceful'
        print(f'Waiting for a confirmed {mode} transfer before {label} recovery.', flush=True)
        with running(fixture, output / f'{label}.jsonl', mode, key) as live:
            def accepted():
                if live.check():
                    raise RuntimeError('Controller ended before a confirmed transfer.')
                return next((item for item in live.events() if item.get('source') == mode
                             and item.get('action') == 'favor' and
                             item.get('verified_protection_bytes') == dict(zip(fixture.units, EXPECTED_SPLIT))), None)

            event = fixture.observe(110, accepted)
            if not event:
                evidence[label] = {'error': f'No confirmed {mode} favor action in {label}.',
                                   'decision_windows': sum('window' in item for item in live.events())}
                write_json(output / 'recovery.json', evidence)
                return False
            observed = fixture.shares()
            if observed != EXPECTED_SPLIT:
                raise RuntimeError(f'Expected {EXPECTED_SPLIT}, read {observed}.')
            if forced:
                live.process.kill()
                live.process.wait(8)
                if fixture.shares() != EXPECTED_SPLIT:
                    raise RuntimeError('The changed settings should remain after SIGKILL until explicit recovery.')
                subprocess.run([str(Path(PYTHON).with_name('adaptive-os')), 'native', 'restore', '--resource', 'memory'],
                               check=True, timeout=15)
            else:
                live.close()
                if not any(item.get('restoration') == 'confirmed' for item in live.events()):
                    raise RuntimeError('Graceful shutdown did not confirm restoration.')
            fixture.healthy()
            restored = fixture.shares()
            if restored != original or fixture.host.recorded():
                raise RuntimeError(f'Recovery left protection at {restored} or retained a journal.')
            evidence[label] = {'window': event, 'kernel_bytes': observed, 'restored_bytes': restored,
                               'workloads_still_active': True}
    write_json(output / 'recovery.json', evidence)
    return True


def benchmark(fixture, output, mode, key):
    fixture.static(96 * MiB)
    fixture.observe(15)
    if mode != 'static':
        fixture.static(0)
    with ExitStack() as stack:
        controller = (None if mode == 'static' else stack.enter_context(running(
            fixture, output.with_suffix('.jsonl'), mode, key if mode == 'jev' else None)))
        if controller:
            def seeded():
                if controller.check():
                    raise RuntimeError('Controller ended before seeding the starting split.')
                return any('initial' in item for item in controller.events())

            wait_for('the confirmed starting split', seeded, time.monotonic() + 10, fixture.stop)
            if fixture.shares() != [96 * MiB] * 2:
                raise RuntimeError('Benchmark did not start at equal protection.')
        baseline = fixture.snapshot()
        before_bytes = int(fixture.progress.read_text())
        started = time.monotonic()
        def watch():
            if controller and controller.check():
                raise RuntimeError('Controller ended before the trial finished.')
            return False

        fixture.observe(60, watch)
        ended = time.monotonic()
        elapsed = ended - started
        memory = [native_memory.window_metrics(a, b, elapsed) for a, b in zip(baseline, fixture.snapshot())]
        throughput = (int(fixture.progress.read_text()) - before_bytes) / (elapsed * MiB)
        samples = [(latency, okay) for stamp, latency, okay in fixture.latencies if started <= stamp < ended]
        successful = [latency for latency, okay in samples if okay]
        if not successful:
            raise RuntimeError('Trial had no successful foreground HTTP requests.')
        events = controller.events() if controller else []
        applied = [{'source': item['source'], 'action': item['action'], 'bytes': item['verified_protection_bytes']}
                   for item in events if item.get('verified_protection_bytes')]
        result = {'mode': mode, 'seconds': elapsed, 'requests': len(samples), 'reader_buffer_mib': fixture.buffer_mib,
                  'failed_requests': len(samples) - len(successful), 'p50_ms': percentile(successful, .50),
                  'p95_ms': percentile(successful, .95), 'slice': memory[0], 'foreground': memory[1],
                  'background': memory[2], 'reader_mib_s': throughput, 'applied': applied}
        write_json(output, result)
        return result


class VerificationKeyHandler(native_ui.Handler):
    page = b"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AdaptiveOS Memory verification</title>
  <link rel="stylesheet" href="/style.css">
  <script src="/verification.js" defer></script>
</head>
<body>
<main>
  <h1>Memory verification</h1>
  <form>
    <label for="key">Jev API key</label>
    <input id="key" type="password" autocomplete="off" maxlength="4096" required>
    <button class="primary">Test key and start verification</button>
  </form>
  <p id="status" role="status"></p>
</main>
</body>
</html>"""
    script = b"""const form = document.querySelector('form');
const key = document.querySelector('#key');
const button = form.querySelector('button');
const message = document.querySelector('#status');
const token = location.hash.slice(1);

if (!token) {
  message.textContent = 'Open the complete verification link from the terminal.';
  button.disabled = true;
}
form.addEventListener('submit', async event => {
  event.preventDefault();
  button.disabled = true;
  message.textContent = 'Checking the key...';
  const body = JSON.stringify({key: key.value, resource: 'memory'});
  key.value = '';
  try {
    const response = await fetch('/api/jev', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-AdaptiveOS-Token': token},
      body
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    form.remove();
    message.textContent = 'Jev key accepted. The EC2 verification has started. You can close this tab.';
  } catch (error) {
    message.textContent = error.message;
    button.disabled = false;
    key.focus();
  }
});
"""

    def do_GET(self):
        if not self.allowed():
            self.respond(403, {'error': 'Open the current verification link.'})
        elif self.path == '/':
            self.send(200, self.page, 'text/html; charset=utf-8')
        elif self.path == '/verification.js':
            self.send(200, self.script, 'application/javascript; charset=utf-8')
        elif self.path == '/style.css':
            super().do_GET()
        else:
            self.respond(404, {'error': 'Not found.'})

    def do_POST(self):
        if self.path == '/api/jev':
            super().do_POST()
        else:
            self.respond(404, {'error': 'Not found.'})

    def send(self, status, body, content_type='application/json'):
        super().send(status, body, content_type)
        if self.path == '/api/jev' and status == 200:
            self.server.key_sent.set()


def read_jev_key(port, stop):
    if port is None:
        return native_jev.validate_key(getpass('Jev API key: ').strip())
    with ThreadingHTTPServer(('127.0.0.1', port), VerificationKeyHandler) as server:
        server.state = native_ui.State(native_linux.Host())
        server.key_sent = threading.Event()
        server.timeout = .25
        print(f'Open http://127.0.0.1:{server.server_port}/#{server.state.token}', flush=True)
        print('Use Test key and start verification in the browser.', flush=True)
        try:
            deadline = time.monotonic() + 25 * 60
            while time.monotonic() < deadline and not stop.is_set():
                server.handle_request()
                if server.key_sent.is_set():
                    with server.state.lock:
                        return server.state.key
        finally:
            server.state.close()
    raise RuntimeError('Waiting for a Jev key ended without a successful connection check.')


def verify(args, stop):
    output = args.artifacts.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    executable = Path(PYTHON).with_name('adaptive-os')
    subprocess.run([str(executable), 'native', 'check'], check=True, timeout=15)
    package = {'version': version('adaptive-os'), 'kernel': os.uname().release,
               'package': str(Path(native_memory.__file__).resolve())}
    if args.wheel_sha256:
        package['wheel_sha256'] = args.wheel_sha256
    if not Path(native_memory.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError('Run this script with the verification venv and the installed wheel.')
    write_json(output / 'package.json', package)
    key = None if args.smoke else read_jev_key(args.key_port, stop)
    profiles = (64, 0) if args.reuse_qualification and key else (0,)
    for buffer_mib in profiles:
        attempt = output / f'reader-{buffer_mib}-mib'
        attempt.mkdir()
        print(f'Testing recovery with a {buffer_mib} MiB background reader buffer.', flush=True)
        with tempfile.TemporaryDirectory(dir=output) as directory:
            with Fixture(Path(directory), stop, 900 if key else 280, buffer_mib) as fixture:
                recovery_passed = exercise(fixture, attempt, key, args.reuse_qualification)
        if recovery_passed:
            break
    for filename in ('qualification.json', 'recovery.json'):
        if (attempt / filename).is_file():
            shutil.copyfile(attempt / filename, output / filename)
    if args.smoke:
        return int(not recovery_passed)
    if not recovery_passed:
        print('The Jev transfer gate did not pass. Continuing to the comparative trials.', flush=True)
    trials = []
    for round_number, sequence in enumerate((('static', 'rule', 'jev'), ('rule', 'jev', 'static'),
                                            ('jev', 'static', 'rule')), 1):
        for mode in sequence:
            print(f'Trial {round_number}/3 · {mode}', flush=True)
            with tempfile.TemporaryDirectory(dir=output) as directory:
                with Fixture(Path(directory), stop, 110, buffer_mib) as fixture:
                    trials.append(benchmark(fixture, output / f'trial-{round_number}-{mode}.json', mode, key))
            write_json(output / 'trials.json', trials)
    print(f'Verification complete. Evidence saved in {output}.', flush=True)
    return int(not recovery_passed)


def main():
    if sys.argv[1:2] == ['http']:
        foreground(Path(sys.argv[2]), Path(sys.argv[3]))
    elif sys.argv[1:2] == ['reader']:
        background(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]))
    elif sys.argv[1:] == ['controller']:
        return controller()
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--artifacts', required=True, type=Path)
        parser.add_argument('--smoke', action='store_true', help='Verify Rule and both recovery paths without Jev.')
        parser.add_argument('--key-port', type=int, help='Receive a private key through the installed loopback UI.')
        parser.add_argument('--wheel-sha256')
        parser.add_argument('--reuse-qualification', action='store_true',
                            help='Reuse the existing Memory receipt if it matches this fixture exactly.')
        args = parser.parse_args()
        with stopping() as stop:
            return verify(args, stop)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
