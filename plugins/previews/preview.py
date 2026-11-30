#!/usr/bin/env python3
"""Register container previews and connect them to the laptop through OpenSSH."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import transport as t
import deployment

ROOT = Path(__file__).resolve().parent
PLUGIN = 'factory.previews'


def run(argv):
    code, output = t.command(argv)
    if code:
        raise RuntimeError(f'Preview command failed: {Path(str(argv[0])).name} (exit {code})')
    return output.decode().strip()


def herdr(*args):
    data = json.loads(run([os.environ.get('HERDR_BIN_PATH') or 'herdr', *args]))
    return data.get('result', data) if isinstance(data, dict) else data


def activations():
    return t.read_json(t.state_dir() / 'activated-machines.json', {'version': 1, 'machines': {}})


def activation(machine):
    return activations()['machines'][t.machine_id(machine)]


def update_activation(machine, record):
    t.machine_id(machine)
    with t.locked('activation'):
        doc = activations()
        if record is None:
            doc['machines'].pop(machine, None)
        else:
            doc['machines'][machine] = record
        t.write_json(t.state_dir() / 'activated-machines.json', doc)


def attach(machine):
    t.machine_id(machine)
    profile = next((p for p in herdr('machine', 'list', '--json')
                    if p['id'] == machine and p['enabled']), None)
    if not profile:
        raise RuntimeError('Preview machine is not an enabled Herdr connection')
    plugins = herdr('--machine', machine, 'plugin', 'list', '--json')['plugins']
    plugin = next((p for p in plugins if p['plugin_id'] == PLUGIN and p['enabled']), None)
    if not plugin:
        raise RuntimeError('This environment needs Factory install-previews')
    root = plugin['plugin_root']
    location = deployment.deploy_remote(profile['target'], root)
    if location.get('protocol') != t.PROTOCOL:
        raise RuntimeError('Update Factory previews in this environment before connecting')
    for key in ('root', 'state'):
        if not isinstance(location[key], str) or not location[key].startswith('/') or any(ord(c)<32 for c in location[key]):
            raise ValueError('Invalid remote preview location')
    update_activation(machine, {'label': profile['label'], 'ssh_target': profile['target'],
                               'server_root': location['root'], 'state_dir': location['state'],
                               'activated_unix': int(time.time())})
    t.start_client(machine, ROOT / 'preview.py')


def restore():
    enabled = {p['id'] for p in herdr('machine', 'list', '--json') if p['enabled']}
    for machine in activations()['machines']:
        if machine in enabled:
            t.start_client(machine, ROOT / 'preview.py')
        else:
            t.stop_client(machine)


def shutdown():
    for path in (t.native_dir() / 'clients').glob('*.json'):
        t.stop_client(path.stem)


def watch():
    stop = t.stopping_flag()
    try:
        while not stop[0]:
            try:
                restore()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                print(f'Preview restore unavailable ({type(error).__name__})', file=sys.stderr)
            for _ in range(50):
                if stop[0]:
                    break
                time.sleep(0.2)
    finally:
        shutdown()


def status():
    clients = []
    for path in (t.native_dir() / 'clients').glob('*.json'):
        record = t.read_json(path, {})
        clients.append(dict(record, machine=path.stem, running=t.alive(record)))
    return {'protocol': t.PROTOCOL, 'transport': 'factory-openssh', 'clients': clients, 'sessions': t.sessions()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--handle-link', action='store_true')
    actions.add_argument('--attach', metavar='MACHINE')
    actions.add_argument('--detach', metavar='MACHINE')
    actions.add_argument('--restore', action='store_true')
    actions.add_argument('--watch', action='store_true')
    actions.add_argument('--shutdown', action='store_true')
    actions.add_argument('--location', action='store_true')
    actions.add_argument('--status', action='store_true')
    actions.add_argument('--stop', metavar='URL')
    actions.add_argument('--serve', action='store_true')
    actions.add_argument('--run', metavar='MACHINE')
    parser.add_argument('url', nargs='?')
    args = parser.parse_args()
    if args.location:
        print(json.dumps({'root': str(ROOT), 'state': str(t.state_dir()), 'protocol': t.PROTOCOL}))
    elif args.attach:
        attach(args.attach)
    elif args.detach:
        update_activation(args.detach, None)
        t.stop_client(args.detach)
    elif args.restore:
        restore()
    elif args.watch:
        watch()
    elif args.shutdown:
        shutdown()
    elif args.status:
        print(json.dumps(status()))
    elif args.stop:
        t.set_port(t.validate_url(args.stop).port, False)
    elif args.serve:
        t.serve()
    elif args.run:
        t.run_client(args.run, activation)
    elif args.handle_link:
        url = os.environ.get('HERDR_PLUGIN_CLICKED_URL') or json.loads(
            os.environ.get('HERDR_PLUGIN_CONTEXT_JSON', '{}')).get('clicked_url')
        t.validate_url(url)
        if t.sessions():
            t.queue_open(url)
        elif os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
            t.open_browser(url)
        else:
            raise RuntimeError('No laptop preview connection; run agent-env open NAME on the laptop')
    elif args.url:
        print(t.register(args.url))
    else:
        parser.error('Pass a running preview URL or --status')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, EOFError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
