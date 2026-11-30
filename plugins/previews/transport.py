"""Factory-owned preview transport: bounded JSON over OpenSSH, Python stdlib only."""

import collections
import contextlib
import fcntl
import http.client
import json
import logging
import logging.handlers
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.parse import urlsplit, urlunsplit

PROTOCOL = 1
MAX_MESSAGE = 16384
MAX_FILE = 65536
MAX_PORTS = 32
MAX_URL = 4096
LIVE_SECONDS = 8
_CHILDREN = {}


def state_dir():
    base = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
    return Path(os.environ.get('HERDR_PLUGIN_STATE_DIR') or base / 'herdr/plugins/factory.previews')


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def native_dir():
    return private_dir(state_dir() / 'native-v1')


def read_json(path, default=None):
    try:
        with path.open('rb') as stream:
            data = stream.read(MAX_FILE + 1)
    except FileNotFoundError:
        return default
    if len(data) > MAX_FILE:
        raise ValueError('Preview state exceeds size limit')
    return json.loads(data)


def write_json(path, value):
    data = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
    if len(data) > MAX_FILE:
        raise ValueError('Preview state exceeds size limit')
    private_dir(path.parent)
    fd, name = tempfile.mkstemp(prefix='.state-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


@contextlib.contextmanager
def locked(name):
    with (native_dir() / (name + '.lock')).open('a') as stream:
        os.chmod(stream.name, 0o600)
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def validate_url(url):
    if not isinstance(url, str) or len(url) > MAX_URL or '\\' in url:
        raise ValueError('Invalid preview URL')
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError('Preview URL contains whitespace or control characters')
    parsed = urlsplit(url)
    port = parsed.port
    if (parsed.scheme not in ('http', 'https') or parsed.hostname not in ('localhost', '127.0.0.1')
            or parsed.username or parsed.password or type(port) is not int
            or not 1024 <= port <= 65535
            or parsed.netloc != f'{parsed.hostname}:{port}'):
        raise ValueError('Preview URL must use http(s), loopback and a port between 1024 and 65535')
    return parsed


def probe(url):
    parsed = validate_url(url)
    cls = http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
    # No proxy environment variables, redirects or remote URL resolution.
    connection = cls('127.0.0.1', parsed.port, timeout=5)
    try:
        connection.request('GET', urlunsplit(('', '', parsed.path or '/', parsed.query, '')))
        response = connection.getresponse()
        if response.status >= 400:
            raise RuntimeError(f'Preview server returned HTTP {response.status}')
    finally:
        connection.close()


def ports(value):
    if not isinstance(value, list) or len(value) > MAX_PORTS:
        raise ValueError('Preview mapping limit exceeded')
    if any(type(port) is not int or not 1024 <= port <= 65535 for port in value):
        raise ValueError('Invalid preview port')
    return sorted(set(value))


def wanted():
    return ports(read_json(native_dir() / 'ports.json', []))


def set_port(port, enabled):
    with locked('ports'):
        current = set(wanted())
        current.add(port) if enabled else current.discard(port)
        write_json(native_dir() / 'ports.json', ports(sorted(current)))


def process_token(pid):
    try:
        # /proc field 22, with the comm field allowed to contain spaces/parentheses.
        fields = Path(f'/proc/{int(pid)}/stat').read_text().rsplit(') ', 1)[1].split()
        return None if fields[0] in ('Z', 'X') else fields[19]
    except (OSError, ValueError, IndexError):
        return None


def alive(record):
    return bool(record and record.get('token') and process_token(record.get('pid')) == record['token'])


def sessions():
    directory = private_dir(native_dir() / 'sessions')
    result = []
    for path in directory.glob('*.json'):
        record = read_json(path, {})
        if alive(record) and 0 <= time.time() - record.get('updated', 0) <= LIVE_SECONDS:
            result.append(record)
    return result


def ready_mapping(port):
    for session in sessions():
        item = session.get('mappings', {}).get(str(port), {})
        if item.get('status') == 'up':
            return item
    return None


def register(url):
    port = validate_url(url).port
    probe(url)
    if not sessions():
        raise RuntimeError('No preview client connected. Run agent-env open NAME on the laptop.')
    set_port(port, True)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if ready_mapping(port):
            return url
        time.sleep(0.15)
    raise RuntimeError('The laptop did not acknowledge a ready preview tunnel')


def queue_open(url):
    port = validate_url(url).port
    if not ready_mapping(port):
        raise RuntimeError('Preview tunnel is not ready; register this URL again first')
    directory = private_dir(native_dir() / 'opens')
    with locked('opens'):
        entries = list(directory.glob('*.json'))
        for path in entries:
            if time.time() - path.stat().st_mtime > 20:
                path.unlink(missing_ok=True)
        if len(list(directory.glob('*.json'))) >= 16:
            raise RuntimeError('Too many pending preview browser requests')
        write_json(directory / (uuid.uuid4().hex + '.json'), {'url': url, 'created': time.time()})


class Channel:
    """Nonblocking, size-limited newline JSON; never read an unbounded line."""
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        os.set_blocking(writer.fileno(), False)
        self.buffer = bytearray()
        self.selector = selectors.DefaultSelector()
        self.selector.register(reader, selectors.EVENT_READ)
        self.window, self.count = time.monotonic(), 0

    def send(self, message):
        data = json.dumps(message, separators=(',', ':'), allow_nan=False).encode() + b'\n'
        if len(data) > MAX_MESSAGE:
            raise ValueError('Preview message exceeds size limit')
        pending = memoryview(data)
        deadline = time.monotonic() + 5
        with selectors.DefaultSelector() as ready:
            ready.register(self.writer, selectors.EVENT_WRITE)
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not ready.select(remaining):
                    raise TimeoutError('Preview protocol write timed out')
                try:
                    pending = pending[os.write(self.writer.fileno(), pending):]
                except BlockingIOError:
                    continue

    def poll(self, timeout=0.5):
        if not self.selector.select(timeout):
            return []
        data = os.read(self.reader.fileno(), MAX_MESSAGE)
        if not data:
            raise EOFError('Preview connection closed')
        self.buffer.extend(data)
        result = []
        while b'\n' in self.buffer:
            raw, _, rest = self.buffer.partition(b'\n')
            self.buffer = bytearray(rest)
            if len(raw) >= MAX_MESSAGE:
                raise ValueError('Preview message exceeds size limit')
            now = time.monotonic()
            if now - self.window >= 1:
                self.window, self.count = now, 0
            self.count += 1
            if self.count > 64:
                raise ValueError('Preview message rate exceeded')
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError('Invalid preview message')
            result.append(value)
        if len(self.buffer) >= MAX_MESSAGE:
            raise ValueError('Preview message exceeds size limit')
        return result

    def close(self):
        self.selector.close()


def stopping_flag():
    flag = [False]
    def stop(_signum, _frame):
        flag[0] = True
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    return flag


def serve():
    stop = stopping_flag()
    channel = Channel(sys.stdin.buffer, sys.stdout.buffer)
    path = private_dir(native_dir() / 'sessions') / (uuid.uuid4().hex + '.json')
    record = {'pid': os.getpid(), 'token': process_token(os.getpid()), 'mappings': {}}
    channel.send({'type': 'hello', 'version': PROTOCOL})
    last_sent, last_seen = 0, time.monotonic()
    try:
        while not stop[0]:
            for msg in channel.poll():
                if msg.get('type') != 'status' or not isinstance(msg.get('mappings'), dict):
                    raise ValueError('Invalid preview status')
                mapping = msg['mappings']
                if len(mapping) > MAX_PORTS:
                    raise ValueError('Preview mapping limit exceeded')
                record['mappings'] = mapping
                last_seen = time.monotonic()
            now = time.monotonic()
            if now - last_seen > 45:
                raise TimeoutError('Preview client heartbeat expired')
            if now - last_sent < 1:
                continue
            channel.send({'type': 'want', 'ports': wanted()})
            for request in list(private_dir(native_dir() / 'opens').glob('*.json'))[:16]:
                item = read_json(request, {})
                request.unlink(missing_ok=True)
                if 0 <= time.time() - item.get('created', 0) < 20:
                    validate_url(item.get('url'))
                    channel.send({'type': 'open', 'url': item['url']})
            record['updated'] = time.time()
            write_json(path, record)
            last_sent = now
    except EOFError:
        pass
    finally:
        channel.close()
        path.unlink(missing_ok=True)


def command(argv, timeout=25, input_data=None):
    if input_data is not None and len(input_data) > MAX_FILE:
        raise ValueError('Preview command input exceeds size limit')
    proc = subprocess.Popen(list(map(str, argv)), stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    output = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            for stream in output:
                selector.register(stream, selectors.EVENT_READ)
            pending = memoryview(input_data or b'')
            if proc.stdin:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Preview command timed out')
                for key, _ in selector.select(remaining):
                    if key.fileobj is proc.stdin:
                        if pending:
                            try:
                                pending = pending[os.write(proc.stdin.fileno(), pending[:4096]):]
                            except BlockingIOError:
                                continue
                        if not pending:
                            selector.unregister(proc.stdin)
                            proc.stdin.close()
                        continue
                    data = os.read(key.fileobj.fileno(), 4096)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    output[key.fileobj].extend(data)
                    if sum(map(len, output.values())) > MAX_FILE:
                        raise ValueError('Preview command response exceeds size limit')
        code = proc.wait(timeout=max(0.01, deadline-time.monotonic()))
        return code, bytes(output[proc.stdout])
    finally:
        terminate(proc)
        proc.stdout.close()
        proc.stderr.close()
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()


def machine_id(value):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{32}', value):
        raise ValueError('Invalid Herdr machine ID')
    return value


def client_path(machine):
    return private_dir(native_dir() / 'clients') / (machine_id(machine) + '.json')


def client_record(machine):
    return read_json(client_path(machine), {})


def stop_client(machine):
    record = client_record(machine)
    if alive(record):
        os.kill(record['pid'], signal.SIGTERM)
        for _ in range(50):
            if not alive(record):
                break
            time.sleep(0.1)
        if alive(record):
            os.kill(record['pid'], signal.SIGKILL)
    child = _CHILDREN.pop(record.get('pid'), None)
    if child is not None:
        child.wait(timeout=2)
    else:
        with contextlib.suppress(ChildProcessError, ProcessLookupError):
            if record.get('pid'):
                os.waitpid(record['pid'], os.WNOHANG)
    client_path(machine).unlink(missing_ok=True)


def start_client(machine, script):
    machine_id(machine)
    with locked('start-' + machine):
        if alive(client_record(machine)):
            return
        proc = subprocess.Popen([sys.executable, str(script), '--run', machine],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        for pid, child in list(_CHILDREN.items()):
            if child.poll() is not None:
                del _CHILDREN[pid]
        _CHILDREN[proc.pid] = proc
        # Record the process before returning, avoiding duplicate startup races.
        write_json(client_path(machine), {'pid': proc.pid, 'token': process_token(proc.pid),
                                         'status': 'starting', 'updated': time.time()})


def ssh_options(control):
    return ['-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
            '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'ForwardAgent=no',
            '-o', 'ForwardX11=no', '-o', 'PermitLocalCommand=no',
            '-o', 'ClearAllForwardings=yes', '-o', 'ControlMaster=yes',
            '-o', 'ControlPersist=no', '-o', 'ControlPath=' + control]


def mux(control, action, local, remote):
    result = subprocess.run(['ssh', '-F', '/dev/null', '-S', control, '-O', action,
                             '-L', f'127.0.0.1:{local}:127.0.0.1:{remote}', '--', 'preview'],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    return result.returncode == 0


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def reconcile(control, mappings, desired):
    desired = ports(desired)
    for remote in list(mappings):
        if remote not in desired:
            mux(control, 'cancel', mappings.pop(remote), remote)
    for remote in desired:
        if remote in mappings:
            continue
        for local in [remote] + [free_port() for _ in range(4)]:
            if mux(control, 'forward', local, remote):
                mappings[remote] = local
                break
    return {str(remote): {'local_port': mappings.get(remote),
                         'status': 'up' if remote in mappings else 'down'} for remote in desired}


def open_browser(url):
    validate_url(url)
    opener = os.environ.get('FACTORY_PREVIEW_OPENER') or shutil.which('xdg-open')
    if not opener:
        raise RuntimeError('No browser opener available on the laptop')
    subprocess.Popen([opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def mapped_url(url, mappings):
    parsed = validate_url(url)
    local = mappings.get(parsed.port)
    if type(local) is not int:
        raise ValueError('Browser request has no active mapping')
    return urlunsplit((parsed.scheme, f'127.0.0.1:{local}', parsed.path, parsed.query, parsed.fragment))


def terminate(proc):
    if proc and proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def run_client(machine, get_activation):
    machine_id(machine)
    stop = stopping_flag()
    logger = logging.getLogger('factory-preview-' + machine)
    logger.setLevel(logging.INFO)
    handler = logging.handlers.RotatingFileHandler(client_path(machine).with_suffix('.log'),
                                                   maxBytes=65536, backupCount=1)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger.addHandler(handler)
    record = {'pid': os.getpid(), 'token': process_token(os.getpid())}
    delay = 1
    try:
        while not stop[0]:
            proc, channel = None, None
            try:
                activation = get_activation(machine)
                target = activation['ssh_target']
                if not isinstance(target, str) or target.startswith('-') or any(c.isspace() or ord(c)<32 for c in target):
                    raise ValueError('Invalid SSH target')
                remote = shlex.join(['env', 'HERDR_PLUGIN_STATE_DIR=' + activation['state_dir'],
                                     'python3', activation['server_root'] + '/preview.py', '--serve'])
                with tempfile.TemporaryDirectory(prefix='factory-preview-') as directory:
                    control = str(Path(directory) / 'ssh')
                    proc = subprocess.Popen(['ssh', *ssh_options(control), '--', target, remote],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, start_new_session=True)
                    channel = Channel(proc.stdout, proc.stdin)
                    mappings, opens = {}, collections.deque()
                    hello, last_seen = False, time.monotonic()
                    record.update(status='connecting', updated=time.time(), mappings={})
                    write_json(client_path(machine), record)
                    while not stop[0] and proc.poll() is None:
                        for msg in channel.poll():
                            kind = msg.get('type')
                            if not hello:
                                if kind != 'hello' or msg.get('version') != PROTOCOL:
                                    raise ValueError('Incompatible preview protocol')
                                hello = True
                            elif kind == 'want':
                                status = reconcile(control, mappings, msg.get('ports'))
                                channel.send({'type': 'status', 'mappings': status})
                                record.update(status='connected', updated=time.time(), mappings=status)
                                write_json(client_path(machine), record)
                                delay = 1
                            elif kind == 'open':
                                now = time.monotonic()
                                while opens and now - opens[0] > 10:
                                    opens.popleft()
                                if len(opens) >= 5:
                                    raise ValueError('Preview browser request rate exceeded')
                                open_browser(mapped_url(msg.get('url'), mappings))
                                opens.append(now)
                            else:
                                raise ValueError('Invalid preview message type')
                            last_seen = time.monotonic()
                        if time.monotonic() - last_seen > 30:
                            raise TimeoutError('Preview server heartbeat expired')
            except (OSError, ValueError, RuntimeError, EOFError, TimeoutError, KeyError, subprocess.SubprocessError) as error:
                # No URLs, shell commands, credentials or untrusted protocol bodies in logs.
                logger.warning('Connection unavailable (%s)', type(error).__name__)
            finally:
                if channel:
                    channel.close()
                terminate(proc)
            record.update(status='retrying', updated=time.time(), mappings={})
            write_json(client_path(machine), record)
            end = time.monotonic() + delay
            while not stop[0] and time.monotonic() < end:
                time.sleep(0.2)
            delay = min(delay * 2, 30)
    finally:
        record.update(status='stopped', updated=time.time(), mappings={})
        write_json(client_path(machine), record)
        handler.close()
