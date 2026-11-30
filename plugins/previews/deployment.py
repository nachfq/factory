"""Deploy only Factory-owned preview files; migrate and retire the previous backend."""
import json
from pathlib import Path
import shlex
import transport as t

# Sent as a fixed Python program over SSH, with the files as bounded JSON on stdin.
RECEIVER = r'''
import contextlib, json, os, pathlib, select, shutil, signal, sys, tempfile, time
root = pathlib.Path(sys.argv[1]).resolve()
manifest = root / 'herdr-plugin.toml'
if 'id = "factory.previews"' not in manifest.read_text():
    raise SystemExit('Refusing to replace an unrelated plugin')
payload = sys.stdin.buffer.read(65537)
if len(payload) > 65536:
    raise SystemExit('Deployment exceeds size limit')
files = json.loads(payload)
if set(files) != {'preview.py', 'transport.py', 'deployment.py', 'herdr-plugin.toml'}:
    raise SystemExit('Unexpected deployment files')
for name, content in files.items():
    fd, temporary = tempfile.mkstemp(prefix='.preview-', dir=root)
    with os.fdopen(fd, 'w') as stream:
        stream.write(content)
    os.chmod(temporary, 0o755 if name == 'preview.py' else 0o644)
    os.replace(temporary, root / name)
# Import the just-deployed module for the same migration on local and remote hosts.
sys.path.insert(0, str(root))
from deployment import retire_legacy
retire_legacy()
from transport import state_dir, PROTOCOL
print(json.dumps({'root': str(root), 'state': str(state_dir()), 'protocol': PROTOCOL}))
'''


def deploy_remote(target, root):
    if not isinstance(target, str) or target.startswith('-') or any(c.isspace() or ord(c)<32 for c in target):
        raise ValueError('Invalid SSH target')
    directory = Path(__file__).resolve().parent
    files = {name: (directory/name).read_text() for name in
             ('preview.py', 'transport.py', 'deployment.py', 'herdr-plugin.toml')}
    remote = shlex.join(['python3', '-c', RECEIVER, root])
    code, data = t.command(['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                            '--', target, remote], input_data=json.dumps(files).encode())
    if code:
        raise RuntimeError(f'Preview deployment failed on {target} (exit {code})')
    return json.loads(data)


def retire_legacy():
    """Only the previous Factory backend/cache and its own SSH masters are removed."""
    import contextlib
    import os
    import select
    import shutil
    import signal
    import time
    home = Path.home()
    backend = home / '.local/share/factory/preview-backend'
    legacy_control = str(t.state_dir() / 'ssh-ctl') + '/b-'
    handles = []
    for item in Path('/proc').iterdir():
        if not item.name.isdigit():
            continue
        try:
            if item.stat().st_uid != os.getuid():
                continue
            executable = str((item/'exe').readlink())
            args = (item/'cmdline').read_bytes().split(b'\0')
            old_backend = executable.startswith(str(backend) + '/')
            old_ssh = executable == '/usr/bin/ssh' and any(
                arg.decode(errors='replace').startswith('ControlPath=' + legacy_control) for arg in args)
            if old_backend or old_ssh:
                handle = os.pidfd_open(int(item.name))
                handles.append(handle)
                signal.pidfd_send_signal(handle, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            continue
    deadline = time.monotonic()+5
    for handle in handles:
        try:
            if not select.select([handle], [], [], max(0, deadline-time.monotonic()))[0]:
                signal.pidfd_send_signal(handle, signal.SIGKILL)
        finally:
            os.close(handle)
    # Preserve registered remote ports, including currently running previews.
    old = t.read_json(t.state_dir()/'forwards.json', {})
    destination = t.native_dir()/'ports.json'
    if not destination.exists():
        legacy_ports = [r['remote_port'] for r in old.get('forwards', [])
                        if r.get('mode') == 'client' and type(r.get('remote_port')) is int
                        and 1024 <= r['remote_port'] <= 65535]
        t.write_json(destination, t.ports(sorted(set(legacy_ports))[:t.MAX_PORTS]))
    if backend.exists():
        shutil.rmtree(backend)
    root = Path(__file__).resolve().parent
    for path in (root/'backend.json', root/'bin/forward'):
        path.unlink(missing_ok=True)
    for name in ('bridge', 'ssh-ctl'):
        path = t.state_dir()/name
        if path.exists():
            shutil.rmtree(path)
    (t.state_dir()/'forwards.json').unlink(missing_ok=True)
