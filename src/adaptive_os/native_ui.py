"""Serve the native controller to a browser on the same machine or an SSH tunnel."""
from collections import deque
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import os
import secrets
import threading

from . import native_jev, native_linux, native_memory
from .model_providers import ProviderError

ASSETS = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8')}
MAX_BODY = 8192
IMPORTANCES = ('High', 'Normal', 'Low')


class Conflict(Exception):
    pass


def selection(value):
    if not isinstance(value, dict):
        raise ValueError('Choose active systemd units.')
    unit, identity = value.get('unit'), value.get('identity')
    if (not isinstance(unit, str) or not 1 <= len(unit) <= 255
            or not isinstance(identity, str) or not 1 <= len(identity) <= 128):
        raise ValueError('Select an active systemd unit and its current invocation.')
    return unit, identity


class State:
    def __init__(self, host):
        self.host = host
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.events = deque(maxlen=120)
        self.worker = self.stop = None
        self.checking = self.shutting_down = False
        self.problems = host.check()
        self.identity = None if self.problems else host.jev_fingerprint((.05, .01))
        key = os.environ.get('JEV_API_KEY', '')
        try:
            self.key = native_jev.validate_key(key)
        except ValueError:
            self.key = ''

    def status(self):
        with self.lock:
            return {'problems': self.problems, 'running': self.worker is not None, 'key_set': bool(self.key),
                    'checking': self.checking, 'stopping': bool(self.stop and self.stop.is_set()),
                    'qualified': bool(self.identity and native_jev.qualified(self.identity)),
                    'events': list(self.events)}

    def units(self):
        rows = self.host.active_units() if not self.problems else []
        return {'units': [{key: row[key] for key in ('unit', 'identity', 'cgroup')} for row in rows]}

    def memory_slices(self):
        slices, problems = native_memory.MemoryHost(self.host).discover()
        return {'slices': slices, 'problems': problems}

    def check_key(self, data):
        resource = data.get('resource', 'cpu')
        if resource not in ('cpu', 'memory'):
            raise ValueError('Choose CPU or Memory.')
        with self.lock:
            if self.worker is not None or self.checking or self.shutting_down:
                raise Conflict('Stop the active run and wait for any key check to finish.')
            key = native_jev.validate_key(data.get('key') or self.key)
            self.checking = True
        try:
            result = (native_jev.connection_check(key, sample=native_memory.connection_sample())
                      if resource == 'memory' else native_jev.connection_check(key))
            with self.lock:
                if not self.shutting_down:
                    self.key = key
            return result
        finally:
            with self.lock:
                self.checking = False

    def start(self, data):
        provider, shadow, qualify = data.get('provider'), data.get('shadow'), data.get('qualify')
        resource, slice_name = data.get('resource', 'cpu'), data.get('memory_slice')
        if resource not in ('cpu', 'memory'):
            raise ValueError('Choose CPU or Memory.')
        if provider not in ('rule', 'jev') or type(shadow) is not bool or type(qualify) is not bool:
            raise ValueError('Choose a policy and mode.')
        if qualify and (provider != 'jev' or not shadow):
            raise ValueError('Qualification requires Jev Shadow.')
        foreground, identity = selection(data.get('foreground'))
        expected = {foreground: identity}
        backgrounds = data.get('backgrounds')
        if not isinstance(backgrounds, list) or not 1 <= len(backgrounds) <= 7:
            raise ValueError('Choose one to seven background units.')
        names = []
        for item in backgrounds:
            unit, identity = selection(item)
            importance = item.get('importance')
            if unit in expected or importance not in IMPORTANCES:
                raise ValueError('Choose distinct units and set their importance.')
            names.append(f'{unit}:{importance}')
            expected[unit] = identity
        options = native_linux.RunOptions(foreground, names, shadow, provider, qualify=qualify, expected=expected,
                                          resource=resource, memory_slice=slice_name)
        with self.lock:
            if self.worker is not None or self.checking or self.shutting_down:
                raise Conflict('A run or key check is already active.')
            if resource == 'cpu' and self.problems:
                raise Conflict('Resolve the Linux session requirements first.')
            if provider == 'jev' and not self.key:
                raise Conflict('Test a Jev API key first.')
            try:
                if resource == 'memory':
                    memory = native_memory.MemoryHost(self.host)
                    profile = memory.profile(slice_name)
                    memory.selection(profile, foreground, names, expected)
                    qualified = provider == 'jev' and not shadow and native_jev.qualified(
                        memory.fingerprint(profile), 'memory')
                else:
                    self.host.resolve(foreground, names, expected=expected)
                    qualified = provider == 'jev' and not shadow and native_jev.qualified(self.identity)
            except (OSError, ValueError, RuntimeError) as exc:
                raise Conflict(str(exc)) from exc
            if provider == 'jev' and not shadow and not qualified:
                raise Conflict('Run Jev Shadow qualification for the selected resource before starting Live.')
            self.events.clear()
            self.stop = threading.Event()
            self.worker = threading.Thread(target=self.run, args=(options, self.stop, self.key))
            self.worker.start()

    def run(self, options, stop, key):
        def emit(message):
            with self.lock:
                self.events.append(json.loads(message))

        code = 1
        try:
            code = native_linux.run(options, stop, self.host, emit=emit, key=key)
        except (ValueError, OSError, RuntimeError) as exc:
            emit(json.dumps({'error': str(exc)}))
        finally:
            with self.lock:
                self.events.append({'finished': code})
                self.worker = self.stop = None

    def request_stop(self):
        with self.lock:
            if self.stop:
                self.stop.set()

    def wait(self):
        with self.lock:
            worker = self.worker
        if worker:
            worker.join()

    def close(self):
        with self.lock:
            self.shutting_down = True
            self.key = ''
        self.request_stop()
        self.wait()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(7)
        super().setup()

    def log_message(self, *args):
        pass

    def send(self, status, body, content_type='application/json'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(body)

    def respond(self, status, data):
        self.send(status, json.dumps(data, allow_nan=False).encode())

    def allowed(self, *, write=False):
        host = self.headers.get('Host', '')
        port = self.server.server_address[1]
        if host not in (f'localhost:{port}', f'127.0.0.1:{port}'):
            return False
        origin = self.headers.get('Origin')
        if (origin or write) and origin != f'http://{host}':
            return False
        if self.path.startswith('/api/'):
            token = self.headers.get('X-AdaptiveOS-Token', '')
            return compare_digest(token.encode(), self.server.state.token.encode())
        return True

    def do_GET(self):
        if not self.allowed():
            self.respond(403, {'error': 'Open the current launch link from the terminal.'})
            return
        try:
            if self.path in ASSETS:
                filename, content_type = ASSETS[self.path]
                data = files('adaptive_os').joinpath('native_web', filename).read_bytes()
                self.send(200, data, content_type)
            elif self.path == '/api/status':
                self.respond(200, self.server.state.status())
            elif self.path == '/api/units':
                self.respond(200, self.server.state.units())
            elif self.path == '/api/memory-slices':
                self.respond(200, self.server.state.memory_slices())
            else:
                self.respond(404, {'error': 'Not found.'})
        except (OSError, RuntimeError):
            self.respond(503, {'error': 'Could not read the Linux session or UI assets.'})

    def do_POST(self):
        if not self.allowed(write=True):
            self.respond(403, {'error': 'Open the current launch link from the terminal.'})
            return
        if self.headers.get('Transfer-Encoding') or self.headers.get_content_type() != 'application/json':
            self.respond(415, {'error': 'Use a JSON request body.'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_BODY:
                self.respond(413, {'error': 'Request body is missing or too large.'})
                return
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('Expected a JSON object.')
        except (ValueError, OSError):
            self.respond(400, {'error': 'Invalid request body.'})
            return
        state = self.server.state
        try:
            if self.path == '/api/jev':
                self.respond(200, state.check_key(data))
            elif self.path == '/api/start':
                state.start(data)
                self.respond(202, {'running': True})
            elif self.path == '/api/stop':
                state.request_stop()
                self.respond(202, {'stopping': True})
            else:
                self.respond(404, {'error': 'Not found.'})
        except ProviderError as exc:
            self.respond(422, {'error': f'Jev check failed ({exc.code}).'})
        except Conflict as exc:
            self.respond(409, {'error': str(exc)})
        except ValueError as exc:
            self.respond(400, {'error': str(exc)})


def make_server(port, host):
    if not 0 <= port <= 65535:
        raise ValueError('Port must be between 0 and 65535.')
    state = State(host)
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.state = state
    return server


def serve(port, stop, host):
    with make_server(port, host) as server:
        server.timeout = .25
        print(f'Open http://127.0.0.1:{server.server_address[1]}/#{server.state.token}', flush=True)
        try:
            while not stop.is_set():
                server.handle_request()
        finally:
            server.state.close()
    return 0
